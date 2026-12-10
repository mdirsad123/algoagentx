"""Funded V1 Phase 4: account protection workflow (close all, cancel entries, verify flat).

Started in the SAME transaction that persists the account lock (BREACHED / PASS_READY /
TARGET_REACHED): the lock is durable before any broker request. A worker then drives each open run:

  1. claim a short lease on the run (one worker per account at a time; restart-safe);
  2. take the existing account_execution_lock() for that broker account (no second lock type),
     so no funded entry can be sent between the read and the close/cancel requests;
  3. read positions and orders from the broker (fresh, successful reads only);
  4. short DB transaction: reconcile every earlier action against that read (gone => CONFIRMED),
     decide what to send, and persist each request (attempt counted, status SENDING) BEFORE it is
     sent; ENTRY orders are cancelled, positions closed, SL/TP/closing orders of a live position
     are left alone and cancelled only once their position is gone (dangling);
  5. send the requests with no DB transaction open;
  6. short DB transaction: record SENT / AMBIGUOUS / FAILED. Nothing is resent until a later fresh
     read shows the object still open after the settle window (reconcile before any retry);
  7. VERIFIED_FLAT only after a fresh successful read with no positions and no non-final orders.

Retries are bounded per action; exhaustion (or a disabled execution gate) sets
MANUAL_ACTION_REQUIRED, the account stays locked and the run keeps re-verifying. Providers without
verified close/cancel support get UNSUPPORTED immediately. Nothing here ever unlocks an account.
Every action has origin FUNDED_GUARD and goes straight to the broker adapter: no LiveSignal, no
LiveOrder, no execute_signal, so protection can never reach copy-trading fan-out.
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import or_, select, update

from ...core.config import settings
from ...db.models import BrokerAccount, FundedAccountProtection, FundedProtectionAction
from ...db.models.funded_protection import OPEN_PROTECTION_STATUSES, ORIGIN
from ..brokers.request_context import OrderRequestContext, order_request_context
from .funded_broker_exposure import TL_FINAL, _falsy_flag, _ref
from .funded_exposure_math import dec

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS = frozenset({"TRADELOCKER"})
NOTIFY_ENTITY = "funded_account"


def _cfg(name: str, default):
    return type(default)(getattr(settings, name, default) or default)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _backoff(failures: int) -> timedelta:
    base = _cfg("funded_protection_backoff_base_seconds", 5)
    cap = _cfg("funded_protection_backoff_max_seconds", 300)
    return timedelta(seconds=min(cap, base * (2 ** max(0, min(int(failures) - 1, 10)))))


def idempotency_key(protection_id: Any, action_type: str, broker_ref: str) -> str:
    return f"{protection_id}:{action_type}:{broker_ref}"


# --------------------------------------------------------------------------- notifications


async def notify(db, *, user_id: Any, broker_account_id: Any, ntype: str, severity: str, title: str, message: str,
                 extra: dict | None = None) -> None:
    """In-app notification in the caller's transaction (exactly once per committed transition).

    Uses the existing NotificationService without e-mail (no network I/O inside the locked
    transaction). A failure is contained in a SAVEPOINT: it can never undo the account lock.
    """
    from ..notification_service import NotificationService
    try:
        async with db.begin_nested():
            await NotificationService.create_notification(
                db, str(user_id), title, message, ntype, severity=severity, entity_type=NOTIFY_ENTITY,
                entity_id=str(broker_account_id), metadata={"broker_account_id": str(broker_account_id), **(extra or {})},
                send_email=False)
    except Exception as exc:
        logger.warning("FUNDED_NOTIFICATION_FAILED type=%s error_type=%s", ntype, type(exc).__name__)


# --------------------------------------------------------------------------- opening a run


async def open_protection(db, state, *, trigger: str, reason: str | None, trigger_state_version: int,
                          provider_code: str | None, now: datetime | None = None) -> FundedAccountProtection:
    """Open (or escalate) the account's protection run inside the locked state transaction.

    Never flushes: the caller's single _emit flush writes the state change, this run and the
    outbox event together (one state_version, one event). Call under db.no_autoflush, and send
    the started notification (started_notification) only after _emit.
    """
    now = now or _now()
    run = (await db.execute(select(FundedAccountProtection).where(
        FundedAccountProtection.broker_account_id == state.broker_account_id,
        FundedAccountProtection.status.in_(OPEN_PROTECTION_STATUSES)).with_for_update())).scalar_one_or_none()
    if run is not None:
        if trigger.endswith("_BREACH") and not run.trigger.endswith("_BREACH"):
            run.trigger, run.trigger_reason, run.trigger_state_version = trigger, reason, trigger_state_version
        run.next_attempt_at = now
        return run
    supported = str(provider_code or "").upper() in SUPPORTED_PROVIDERS
    run = FundedAccountProtection(
        id=uuid.uuid4(), account_state_id=state.id, broker_account_id=state.broker_account_id, user_id=state.user_id,
        trigger=trigger, trigger_reason=reason, trigger_state_version=trigger_state_version, origin=ORIGIN,
        status="PENDING" if supported else "UNSUPPORTED", provider_code=provider_code, cycles=0, failures=0,
        next_attempt_at=now if supported else None,
        manual_reason=None if supported else f"Automatic close/cancel is not supported for provider {provider_code or 'UNKNOWN'}; "
                                              "close all positions and cancel pending orders manually.",
        created_at=now, updated_at=now)
    db.add(run)
    state.protection_status = run.status
    run._started_now = True
    return run


async def notify_started(db, run: FundedAccountProtection) -> None:
    if not getattr(run, "_started_now", False):
        return
    supported = run.status != "UNSUPPORTED"
    await notify(db, user_id=run.user_id, broker_account_id=run.broker_account_id,
                 ntype="FUNDED_PROTECTION_STARTED" if supported else "FUNDED_PROTECTION_MANUAL_REQUIRED",
                 severity="warning" if supported else "critical",
                 title="Funded account protection started" if supported else "Funded account: manual action required",
                 message=(f"Trigger: {run.trigger}. All positions on this broker account are being closed and pending "
                          "entry orders cancelled. New funded entries are blocked." if supported else run.manual_reason),
                 extra={"protection_id": str(run.id), "trigger": run.trigger})


# --------------------------------------------------------------------------- classification


class ProtectionReadError(RuntimeError):
    """Broker data cannot be classified safely: never treated as flat, nothing is sent."""


@dataclass
class Classified:
    positions: list[dict] = field(default_factory=list)   # to close
    entry_orders: list[dict] = field(default_factory=list)   # to cancel
    dangling_orders: list[dict] = field(default_factory=list)   # protective/closing orders whose position is gone: cancel
    live_protective: list[dict] = field(default_factory=list)   # SL/TP/close of an open position: leave
    in_flight_close: list[dict] = field(default_factory=list)   # closing market orders: wait

    @property
    def flat(self) -> bool:
        return not (self.positions or self.entry_orders or self.dangling_orders or self.live_protective or self.in_flight_close)

    def counts(self) -> dict[str, int]:
        return {"positions": len(self.positions), "entry_orders": len(self.entry_orders),
                "protective_orders": len(self.live_protective) + len(self.dangling_orders),
                "dangling_orders": len(self.dangling_orders), "closing_orders": len(self.in_flight_close)}


def classify_tradelocker(positions: list[dict], orders: list[dict]) -> Classified:
    """Same SL/TP rules as funded_broker_exposure.normalize_tradelocker / tradelocker_protection:

    * an order is protective if a position references it (stopLossId / takeProfitId), if it is a
      closing order (isOpen false), or if it is an opposite-side order linked (positionId) to a live
      position; protective orders are never cancelled while their position is open;
    * any order linked (positionId) to a position that no longer exists is DANGLING: cancelled;
    * every other non-final order is an ENTRY order (incl. same-side add-ons): cancelled.
    """
    out = Classified()
    live: dict[str, dict] = {}
    protective_ids: set[str] = set()
    for p in positions or []:
        pid = _ref(p.get("broker_position_id") or p.get("id"))
        if not pid or dec(p.get("qty")) is None:
            raise ProtectionReadError("TradeLocker position without id or quantity")
        item = {"ref": pid, "side": str(p.get("side") or "").strip().lower() or None, "qty": dec(p.get("qty")),
                "symbol": p.get("symbol")}
        live[pid] = item
        out.positions.append(item)
        for link in ("stopLossId", "takeProfitId"):
            if _ref(p.get(link)):
                protective_ids.add(_ref(p.get(link)))
    for o in orders or []:
        oid = _ref(o.get("id"))
        status = str(o.get("status") or "").strip().lower()
        if not oid or not status:
            raise ProtectionReadError("TradeLocker order without id or status")
        if status in TL_FINAL:
            continue
        linked = _ref(o.get("positionId"))
        side = str(o.get("side") or "").strip().lower()
        item = {"ref": oid, "side": side or None, "qty": dec(o.get("qty")), "type": str(o.get("type") or "").lower(),
                "position_ref": linked or None, "status": status}
        closing = _falsy_flag(o.get("isOpen"))
        protective_like = oid in protective_ids or closing or bool(
            linked and linked in live and side and live[linked]["side"] and side != live[linked]["side"])
        if linked and linked not in live:
            # Its position is gone (closed): whatever it was (SL/TP, closing or reduce order), it is a
            # leftover of that position, never a new entry. Cancelled only now that the position is closed.
            out.dangling_orders.append(item)
        elif protective_like and (linked in live or oid in protective_ids):
            out.live_protective.append(item)
        elif closing:
            # Closing order with no position link: a market close still executing is waited for,
            # anything else can no longer protect a position and is cancelled.
            (out.in_flight_close if item["type"] == "market" else out.dangling_orders).append(item)
        else:
            out.entry_orders.append(item)
    for item in out.dangling_orders:
        item["order_class"] = "DANGLING_PROTECTIVE"
    for item in out.entry_orders:
        item["order_class"] = "ENTRY"
    return out


CLASSIFIERS: dict[str, Callable[[list, list], Classified]] = {"TRADELOCKER": classify_tradelocker}


# --------------------------------------------------------------------------- worker cycle


async def _lock_run(db, protection_id) -> FundedAccountProtection | None:
    return (await db.execute(select(FundedAccountProtection).where(FundedAccountProtection.id == protection_id)
                             .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()


async def _set_run_status(db, run: FundedAccountProtection, status: str, *, now: datetime, event_detail: dict | None = None):
    """Change the run status and mirror it on the account state (state row locked first)."""
    from .funded_account_state_service import _emit, _lock_state
    if run.status == status:
        return False
    state = await _lock_state(db, run.broker_account_id)
    run.status, run.updated_at = status, now
    if status == "VERIFIED_FLAT":
        run.completed_at = now
    if state is not None:
        state.protection_status = status
        await _emit(db, state, f"PROTECTION_{status}", {"protection_id": str(run.id), **(event_detail or {})})
    return True


async def due_protection_ids(session_factory, *, now: datetime | None = None, limit: int = 50) -> list:
    now = now or _now()
    async with session_factory() as db:
        rows = (await db.execute(
            select(FundedAccountProtection.id).where(
                FundedAccountProtection.status.in_(("PENDING", "IN_PROGRESS", "MANUAL_ACTION_REQUIRED")),
                or_(FundedAccountProtection.next_attempt_at.is_(None), FundedAccountProtection.next_attempt_at <= now),
                or_(FundedAccountProtection.lease_until.is_(None), FundedAccountProtection.lease_until < now))
            .order_by(FundedAccountProtection.next_attempt_at.asc().nulls_first()).limit(limit))).scalars().all()
        await db.rollback()
    return list(rows)


async def _claim(session_factory, protection_id, owner: str, now: datetime) -> bool:
    lease = timedelta(seconds=_cfg("funded_protection_lease_seconds", 180))
    async with session_factory() as db:
        claimed = (await db.execute(
            update(FundedAccountProtection)
            .where(FundedAccountProtection.id == protection_id,
                   FundedAccountProtection.status.in_(("PENDING", "IN_PROGRESS", "MANUAL_ACTION_REQUIRED")),
                   or_(FundedAccountProtection.lease_until.is_(None), FundedAccountProtection.lease_until < now))
            .values(lease_owner=owner, lease_until=now + lease)
            .returning(FundedAccountProtection.id))).scalar_one_or_none()
        await db.commit()
    return claimed is not None


async def _release(session_factory, protection_id, owner: str) -> None:
    try:
        async with session_factory() as db:
            await db.execute(update(FundedAccountProtection)
                             .where(FundedAccountProtection.id == protection_id, FundedAccountProtection.lease_owner == owner)
                             .values(lease_owner=None, lease_until=None))
            await db.commit()
    except Exception as exc:  # lease simply expires
        logger.warning("FUNDED_PROTECTION_RELEASE_FAILED error_type=%s", type(exc).__name__)


async def _record_failure(session_factory, protection_id, error: str, now: datetime) -> None:
    async with session_factory() as db:
        run = await _lock_run(db, protection_id)
        if run is None:
            return
        run.failures = int(run.failures or 0) + 1
        run.cycles = int(run.cycles or 0) + 1
        run.last_error, run.last_cycle_at, run.updated_at = error[:2000], now, now
        run.next_attempt_at = now + _backoff(run.failures)
        await db.commit()


def _default_adapter_factory(broker, db):
    from ..brokers.factory import get_broker_adapter
    return get_broker_adapter(broker, db)


async def run_protection_cycle(session_factory, protection_id, *, owner: str,
                               adapter_factory: Callable | None = None, now_fn: Callable[[], datetime] = _now) -> dict:
    """One bounded pass over one account's protection run. Safe to call concurrently / after restarts."""
    from ..brokers.factory import get_broker_code
    from .deployment_lock import account_execution_lock
    adapter_factory = adapter_factory or _default_adapter_factory
    now = now_fn()
    if not await _claim(session_factory, protection_id, owner, now):
        return {"outcome": "BUSY"}
    try:
        async with session_factory() as db:
            run = await db.get(FundedAccountProtection, protection_id)
            broker = await db.get(BrokerAccount, run.broker_account_id) if run is not None else None
            provider = (get_broker_code(broker) if broker is not None else "").upper()
            adapter = adapter_factory(broker, db) if broker is not None and provider in SUPPORTED_PROVIDERS else None
            account_id = run.broker_account_id if run is not None else None   # read before rollback expires `run`
            await db.rollback()
        if run is None:
            return {"outcome": "MISSING"}
        if adapter is None:
            async with session_factory() as db:
                run = await _lock_run(db, protection_id)
                run.provider_code = provider or run.provider_code
                run.manual_reason = run.manual_reason or f"Automatic close/cancel is not supported for provider {provider or 'UNKNOWN'}"
                run.next_attempt_at = None
                await _set_run_status(db, run, "UNSUPPORTED", now=now)
                await db.commit()
            return {"outcome": "UNSUPPORTED"}
        wait = _cfg("funded_protection_lock_wait_seconds", 10.0)
        async with session_factory() as lock_db:
            async with account_execution_lock(lock_db, account_id, wait_seconds=wait) as held:
                if not held:
                    async with session_factory() as db:
                        r = await _lock_run(db, protection_id)
                        r.next_attempt_at = now + timedelta(seconds=_cfg("funded_protection_interval_seconds", 5))
                        r.last_error = "Account execution lock busy; retrying"
                        await db.commit()
                    return {"outcome": "LOCK_BUSY"}
                return await _work(session_factory, protection_id, adapter, provider, now_fn, str(account_id))
    finally:
        await _release(session_factory, protection_id, owner)


async def _work(session_factory, protection_id, adapter, provider: str, now_fn, account_id: str) -> dict:
    budget = _cfg("funded_protection_account_timeout_seconds", 120)
    started = _time.time()
    context = OrderRequestContext(started + budget, f"funded-protection:{protection_id}", account_id, started)
    context.metrics.update(purpose="funded_protection", origin=ORIGIN, account_lock_held=True)
    token = order_request_context.set(context)
    try:
        try:
            positions = await adapter.get_positions()
            orders = await adapter.get_orders()
            if not isinstance(positions, list) or not isinstance(orders, list):
                raise ProtectionReadError("Broker positions/orders read did not return lists")
            classified = CLASSIFIERS[provider](positions, orders)
        except Exception as exc:
            await _record_failure(session_factory, protection_id, f"Broker read failed: {type(exc).__name__}: {exc}", now_fn())
            return {"outcome": "READ_FAILED", "error_type": type(exc).__name__}
        read_at = now_fn()
        plan = await _plan(session_factory, protection_id, classified, read_at, adapter)
        if plan["outcome"] != "SEND":
            return plan
        results = []
        for action in plan["send"]:
            results.append(await _send(adapter, action))
        return await _record_results(session_factory, protection_id, results, now_fn())
    finally:
        order_request_context.reset(token)


async def _plan(session_factory, protection_id, c: Classified, read_at: datetime, adapter) -> dict:
    settle = timedelta(seconds=_cfg("funded_protection_settle_seconds", 5))
    max_attempts = _cfg("funded_protection_max_action_attempts", 4)
    async with session_factory() as db:
        from .funded_account_state_service import _lock_state
        run0 = await db.get(FundedAccountProtection, protection_id)
        state = await _lock_state(db, run0.broker_account_id)  # lock order: state row, then run
        run = await _lock_run(db, protection_id)
        if run is None or run.status not in OPEN_PROTECTION_STATUSES:
            await db.rollback()
            return {"outcome": "CLOSED"}
        actions = {a.idempotency_key: a for a in (await db.execute(
            select(FundedProtectionAction).where(FundedProtectionAction.protection_id == run.id)
            .with_for_update())).scalars().all()}
        present = {("CLOSE_POSITION", p["ref"]) for p in c.positions}
        present |= {("CANCEL_ORDER", o["ref"]) for o in c.entry_orders + c.dangling_orders + c.live_protective + c.in_flight_close}
        for a in actions.values():
            if a.status != "CONFIRMED" and (a.action_type, a.broker_ref) not in present:
                a.status, a.confirmed_at, a.updated_at = "CONFIRMED", read_at, read_at
        counts = c.counts()
        run.positions_open, run.entry_orders_open = counts["positions"], counts["entry_orders"]
        run.protective_orders_open = counts["protective_orders"]
        run.cycles, run.failures, run.last_cycle_at, run.last_error = int(run.cycles or 0) + 1, 0, read_at, None
        if c.flat:
            run.flat_verified_at = read_at
            run.flat_snapshot = {"read_at": read_at.isoformat(), **counts,
                                 "balance": None if state is None else str(state.last_verified_balance),
                                 "target_value": None if state is None or state.target_value is None else str(state.target_value)}
            run.next_attempt_at = None
            await _set_run_status(db, run, "VERIFIED_FLAT", now=read_at, event_detail={"flat_verified_at": read_at.isoformat()})
            await notify(db, user_id=run.user_id, broker_account_id=run.broker_account_id, ntype="FUNDED_PROTECTION_VERIFIED_FLAT",
                         severity="success", title="Funded account verified flat",
                         message="A fresh broker read shows no open positions and no pending orders on this account. "
                                 "The account stays locked; nothing is re-enabled automatically.",
                         extra={"protection_id": str(run.id), "trigger": run.trigger})
            await db.commit()
            return {"outcome": "VERIFIED_FLAT", **counts}

        gate_open = bool(adapter.protection_execution_enabled())
        targets = ([("CANCEL_ORDER", o) for o in c.entry_orders] + [("CLOSE_POSITION", p) for p in c.positions]
                   + [("CANCEL_ORDER", o) for o in c.dangling_orders])
        to_send, exhausted = [], []
        for action_type, item in targets:
            key = idempotency_key(run.id, action_type, item["ref"])
            a = actions.get(key)
            if a is None:
                a = FundedProtectionAction(id=uuid.uuid4(), protection_id=run.id, broker_account_id=run.broker_account_id,
                                           action_type=action_type, broker_ref=item["ref"], order_class=item.get("order_class"),
                                           symbol=item.get("symbol"), side=item.get("side"), qty=item.get("qty"),
                                           idempotency_key=key, origin=ORIGIN, status="PENDING", attempts=0,
                                           created_at=read_at, updated_at=read_at)
                db.add(a)
                actions[key] = a
            elif a.status == "CONFIRMED":
                a.status, a.confirmed_at = "PENDING", None   # same id visible again: never assume it is gone
            if a.status == "SENDING":
                a.status, a.last_error = "AMBIGUOUS", "Worker stopped after recording the attempt; outcome reconciled by fresh read"
            sent_recently = a.last_sent_at is not None and read_at - a.last_sent_at < settle
            if a.status in ("SENT", "AMBIGUOUS") and sent_recently:
                continue  # wait for the settle window before treating it as still open
            if a.status == "FAILED" and a.next_attempt_at is not None and a.next_attempt_at > read_at:
                continue
            if int(a.attempts or 0) >= max_attempts:
                exhausted.append(a)
                continue
            if not gate_open:
                continue
            a.status, a.attempts, a.last_sent_at, a.updated_at = "SENDING", int(a.attempts or 0) + 1, read_at, read_at
            a.qty = item.get("qty")
            to_send.append({"id": a.id, "type": action_type, "ref": item["ref"], "side": item.get("side"), "qty": item.get("qty")})

        manual_reason = None
        if not gate_open:
            manual_reason = "Broker execution is disabled by the deployment safety gate; close positions and cancel orders manually."
        elif exhausted and not to_send:
            manual_reason = (f"{len(exhausted)} close/cancel request(s) still open after {max_attempts} attempts; "
                             "manual intervention required. The account stays locked.")
        if manual_reason:
            run.manual_reason = manual_reason
            run.next_attempt_at = read_at + timedelta(seconds=_cfg("funded_protection_manual_recheck_seconds", 60))
            if await _set_run_status(db, run, "MANUAL_ACTION_REQUIRED", now=read_at, event_detail={"reason": manual_reason}):
                await notify(db, user_id=run.user_id, broker_account_id=run.broker_account_id,
                             ntype="FUNDED_PROTECTION_MANUAL_REQUIRED", severity="critical",
                             title="Funded account protection incomplete: manual action required", message=manual_reason,
                             extra={"protection_id": str(run.id), **counts})
        else:
            run.next_attempt_at = read_at + settle
            if run.status == "PENDING":
                await _set_run_status(db, run, "IN_PROGRESS", now=read_at)
        await db.commit()
    return {"outcome": "SEND" if to_send else "WAIT", "send": to_send, **counts}


async def _send(adapter, action: dict) -> dict:
    try:
        if action["type"] == "CLOSE_POSITION":
            qty = action["qty"] if action["qty"] is not None else Decimal("0")  # TradeLocker: qty 0 = full close
            res = await adapter.close_position(action["ref"], action["side"], qty)
        else:
            res = await adapter.cancel_order(action["ref"])
    except Exception as exc:
        return {**action, "status": "AMBIGUOUS", "error": f"{type(exc).__name__}: {exc}"[:1000]}
    status = "SENT" if res.success else ("AMBIGUOUS" if str(res.status).upper() == "UNCERTAIN" else "FAILED")
    return {**action, "status": status, "error": None if res.success else str(res.message)[:1000],
            "response": {"status": res.status, "message": str(res.message)[:500], **(res.raw_response or {})}}


async def _record_results(session_factory, protection_id, results: list[dict], now: datetime) -> dict:
    async with session_factory() as db:
        for r in results:
            a = (await db.execute(select(FundedProtectionAction).where(FundedProtectionAction.id == r["id"])
                                  .with_for_update())).scalar_one()
            a.status, a.last_error, a.response, a.updated_at = r["status"], r.get("error"), r.get("response"), now
            a.next_attempt_at = now + _backoff(a.attempts) if r["status"] == "FAILED" else None
        await db.commit()
    return {"outcome": "SENT", "actions": [{"type": r["type"], "ref": r["ref"], "status": r["status"]} for r in results]}


# --------------------------------------------------------------------------- worker loop


async def run_due_once(session_factory, *, owner: str, adapter_factory: Callable | None = None,
                       now: datetime | None = None) -> dict:
    """Process every due run independently: one slow/failed account never blocks another."""
    ids = await due_protection_ids(session_factory, now=now)
    if not ids:
        return {"runs": 0}
    sem = asyncio.Semaphore(max(1, _cfg("funded_protection_concurrency", 4)))
    timeout = _cfg("funded_protection_account_timeout_seconds", 120)

    async def one(pid):
        async with sem:
            return await asyncio.wait_for(run_protection_cycle(session_factory, pid, owner=owner,
                                                               adapter_factory=adapter_factory), timeout=timeout)

    results = await asyncio.gather(*(one(pid) for pid in ids), return_exceptions=True)
    out = {"runs": len(ids), "results": {}}
    for pid, res in zip(ids, results):
        if isinstance(res, BaseException):
            logger.warning("FUNDED_PROTECTION_CYCLE_FAILED protection=%s error_type=%s", pid, type(res).__name__)
            out["results"][str(pid)] = {"outcome": "ERROR", "error_type": type(res).__name__}
        else:
            out["results"][str(pid)] = res
    return out


async def protection_loop(session_factory, stop_event: asyncio.Event, *, owner: str) -> None:
    while not stop_event.is_set():
        if bool(getattr(settings, "funded_protection_enabled", True)):
            try:
                await run_due_once(session_factory, owner=owner)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("FUNDED_PROTECTION_LOOP_FAILED error_type=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_cfg("funded_protection_interval_seconds", 5))
        except asyncio.TimeoutError:
            pass


async def latest_protection(db, broker_account_id) -> FundedAccountProtection | None:
    return (await db.execute(select(FundedAccountProtection)
                             .where(FundedAccountProtection.broker_account_id == broker_account_id)
                             .order_by(FundedAccountProtection.created_at.desc()).limit(1))).scalar_one_or_none()


def protection_view(run: FundedAccountProtection | None, actions: list[FundedProtectionAction] = ()) -> dict | None:
    if run is None:
        return None

    def iso(v):
        return v.isoformat() if v is not None else None

    return {
        "id": str(run.id), "status": run.status, "trigger": run.trigger, "trigger_reason": run.trigger_reason,
        "origin": run.origin, "provider_code": run.provider_code, "cycles": run.cycles, "failures": run.failures,
        "positions_open": run.positions_open, "entry_orders_open": run.entry_orders_open,
        "protective_orders_open": run.protective_orders_open, "last_error": run.last_error,
        "manual_reason": run.manual_reason, "next_attempt_at": iso(run.next_attempt_at),
        "last_cycle_at": iso(run.last_cycle_at), "flat_verified_at": iso(run.flat_verified_at),
        "flat_snapshot": run.flat_snapshot, "created_at": iso(run.created_at), "completed_at": iso(run.completed_at),
        "actions": [{"type": a.action_type, "broker_ref": a.broker_ref, "order_class": a.order_class, "status": a.status,
                     "attempts": a.attempts, "last_error": a.last_error, "last_sent_at": iso(a.last_sent_at),
                     "confirmed_at": iso(a.confirmed_at)} for a in actions],
    }

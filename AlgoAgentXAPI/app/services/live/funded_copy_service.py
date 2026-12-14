"""Funded copy trading: one FUNDED primary deployment, many follower broker accounts.

A follower is a funded_copy_followers row (broker account + its own funded profile/phase/risk), never a
deployment. For every fresh, real strategy signal of the primary (ENGINE BUY/SELL/EXIT, not
catch-up/monitor, never a copy and never a FUNDED_GUARD action) one durable funded_copy_dispatches row
per follower account is written in the primary's transaction and committed BEFORE the primary
executes. Each row is then executed through the same account worker as Standard copy trading
(execution_engine._dispatch_copy_account), in its own session, with:

  * the primary's strategy routing and the follower's own account, funded profile and risk,
  * its own broker sync, account state, drawdown floors, risk tier/fixed %, safety buffer and lot,
  * the existing account_execution_lock and its own atomic risk reservation,
  * its own client order id (primary deployment + follower account + candle + side are in the hash).

The primary's lot size, risk % and account size are never used. The primary's own fill, failure or
rejection does not gate followers, and one follower's failure never affects another. A primary that is
stopped or has Auto Trade off sends no entries to followers.

Dispatch outcomes: SUBMITTED | REJECTED | SKIPPED | UNKNOWN (ambiguous broker request: the reservation
stays held, never resent) | RETRY (provably before any broker submission; bounded, until the signal
deadline) | EXPIRED | FAILED. The live reconcile worker resumes PENDING/RETRY rows and RUNNING rows
whose lease expired (worker restart), reconciling against the persisted order before any retry.
"""
from __future__ import annotations

from decimal import Decimal

import asyncio
import logging
import time as _time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ...core.config import settings
from ...db.models import (BrokerAccount, FundedBrokerAccountState, FundedCopyDispatch, FundedCopyFollower, LiveOrder,
                          LivePosition, LiveSignal, StrategyDeployment)
from ...db.models.funded_live import ENTRY_ALLOWED_STATUSES
from ...db.models.live_trading import FUNDED_COPY_OPEN_DISPATCH
from ..funded_backtest.v1_rules import snapshot_version

logger = logging.getLogger(__name__)

SUPPORTED_FOLLOWER_PROVIDERS = frozenset({"TRADELOCKER"})
SUPPORTED_FOLLOWER_MODES = frozenset({"DEMO"})
COPY_SIGNAL_TYPES = ("BUY", "SELL", "EXIT")
COPY_SOURCES = ("ENGINE",)
GUARD_ORIGIN = "FUNDED_GUARD"
SUBMITTED_ORDER_STATUSES = {"PLACED", "FILLED", "ACCEPTED", "SUBMITTED", "PENDING_DEMO", "PARTIALLY_FILLED",
                            "RECONCILED", "CLOSED", "OPEN"}
REJECTED_ORDER_STATUSES = {"REJECTED", "FAILED", "CANCELLED", "CANCELED", "ERROR", "SKIPPED", "EXPIRED"}
# Provably BEFORE any broker submission (execution_engine pre-trade paths), so a bounded retry until the
# dispatch deadline can never duplicate an order. Broker-side rejections are never retried.
RETRYABLE_REJECTIONS = ("Another execution is in progress on this broker account",
                        "Broker state refresh failed safely before execution",
                        "Funded guard failed safely",
                        "Funded risk budget check failed safely",
                        "Contract specification check failed safely",
                        # Temporary: the new funded day is being reconciled.
                        "Funded daily baseline for")
WORKING_ORDER_STATUSES = ("PENDING", "SUBMITTED", "PLACED", "ACCEPTED", "PENDING_DEMO")

_SCHEMA = {"ready": False, "checked": 0.0}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _cfg(name: str, default):
    return type(default)(getattr(settings, name, default) or default)


def _policy(row) -> str:
    raw = row.get("account_policy_type") if isinstance(row, dict) else getattr(row, "account_policy_type", None)
    return str(raw or "STANDARD").upper()


async def copy_schema_ready(db, *, ttl_seconds: float = 300.0) -> bool:
    if _SCHEMA["ready"]:
        return True
    if _SCHEMA["checked"] and _time.monotonic() - float(_SCHEMA["checked"]) < ttl_seconds:
        return False
    ready = bool((await db.execute(text(
        "SELECT to_regclass('funded_copy_followers') IS NOT NULL AND to_regclass('funded_copy_dispatches') IS NOT NULL "
        "AND to_regclass('funded_broker_account_states') IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'funded_copy_followers' AND column_name = 'broker_account_id')"))).scalar())
    _SCHEMA.update(ready=ready, checked=_time.monotonic())
    return ready


# --------------------------------------------------------------------------- eligibility


def signal_copy_block_reason(signal_state: dict) -> str | None:
    """Only real, fresh strategy signals are copied (never catch-up, copies or guard actions)."""
    stype = str(signal_state.get("signal_type") or "").upper()
    if stype not in COPY_SIGNAL_TYPES:
        return f"signal type {stype or 'UNKNOWN'} is not copied"
    if str(signal_state.get("source") or "").upper() not in COPY_SOURCES:
        return f"signal source {signal_state.get('source')} is not a strategy engine signal"
    payload = signal_state.get("raw_payload") or {}
    if isinstance(payload, dict):
        if payload.get("broker_orders_suppressed") is True:
            return "historical/catch-up signal (broker orders suppressed)"
        if payload.get("funded_copy"):
            return "follower execution is never copied again"
        if str(payload.get("origin") or "").upper() == GUARD_ORIGIN:
            return "FUNDED_GUARD actions are never copied"
    return None


# A follower may be saved while asynchronous broker-history initialization is pending.
# Order dispatch stays blocked until its account state is verified.
PENDING_START_REASON = "Follower broker history is synchronizing; it cannot trade until funded state is verified"


def follower_risk_reasons(target) -> list[str]:
    """The follower's OWN risk configuration (never the source's): FIXED needs its own positive fixed %;
    DYNAMIC needs valid active risk tiers in the follower's own frozen profile snapshot."""
    from .funded_guard_service import validate_risk_tiers
    mode = str(getattr(target, "funded_risk_mode", None) or "").upper()
    if mode == "FIXED":
        fixed = getattr(target, "funded_fixed_risk_pct", None)
        try:
            fixed_value = Decimal(str(fixed)) if fixed is not None else None
        except Exception:
            fixed_value = None
        if fixed_value is None or not fixed_value.is_finite() or fixed_value <= 0 or fixed_value > Decimal("0.02"):
            return ["Follower FIXED risk requires a fixed risk % greater than 0 and at most 2.00%"]
        return []
    if mode == "DYNAMIC":
        raw = getattr(target, "funded_risk_plan_snapshot", None)
        if isinstance(raw, dict):
            raw = raw.get("risk_tiers") or []
        if not isinstance(raw, list):   # same resolution as funded_guard_service._snapshot_tiers
            raw = (getattr(target, "funded_profile_snapshot", None) or {}).get("risk_tiers") or []
        try:
            validate_risk_tiers([dict(x) for x in raw if isinstance(x, dict)])
        except ValueError as exc:
            return [f"Follower DYNAMIC risk needs valid risk tiers in its own funded profile: {exc}"]
        return []
    return ["Follower risk mode must be DYNAMIC or FIXED"]


async def follower_block_reasons(db, source, follower, *, exit_only: bool = False) -> list[str]:
    """Everything that stops this follower from executing now. exit_only: a risk-reducing close needs the
    right, reachable account but is never held back by risk settings or the account's funded status."""
    from ..brokers.factory import get_broker_code
    if follower is None:
        return ["Follower is no longer configured"]
    if source is None:
        return ["Primary deployment not found"]
    reasons: list[str] = []
    if _policy(source) != "FUNDED":
        reasons.append("Funded copy trading requires a FUNDED primary deployment")
    if str(follower.broker_account_id) == str(source.broker_account_id):
        reasons.append("Follower must use its own broker account, not the primary account")
    mode = str(source.mode or "").upper()
    if mode not in SUPPORTED_FOLLOWER_MODES:
        reasons.append(f"Funded followers are supported in {sorted(SUPPORTED_FOLLOWER_MODES)} mode only")
    broker = await db.get(BrokerAccount, follower.broker_account_id)
    if broker is None or str(broker.user_id) != str(source.user_id):
        return reasons + ["Follower broker account not found"]
    if str(broker.status or "").upper() != "CONNECTED":
        reasons.append("Follower broker account is not CONNECTED")
    if str(broker.mode or "").upper() != mode:
        reasons.append("Follower broker account DEMO/LIVE environment differs from the primary")
    provider = get_broker_code(broker)
    if provider not in SUPPORTED_FOLLOWER_PROVIDERS:
        reasons.append(f"Funded follower execution is not supported for provider {provider}")
    if exit_only:
        return reasons
    if not follower.enabled:
        reasons.append("Follower was removed from copy trading")
    reasons.extend(follower_risk_reasons(follower))
    state = (await db.execute(select(FundedBrokerAccountState.status, FundedBrokerAccountState.profile_id,
                                     FundedBrokerAccountState.phase_number, FundedBrokerAccountState.profile_snapshot)
                              .where(FundedBrokerAccountState.broker_account_id == follower.broker_account_id))).one_or_none()
    if state is None:
        reasons.append("Follower broker account has no funded account state")
    elif str(state.profile_id) != str(follower.funded_profile_id) or int(state.phase_number) != int(follower.funded_phase_number or 1):
        reasons.append("The account's funded assignment uses a different profile/phase than this follower")
    elif state.status == "PENDING_VERIFICATION":
        reasons.append(PENDING_START_REASON)
    else:
        if snapshot_version(state.profile_snapshot) != snapshot_version(follower.funded_profile_snapshot):
            reasons.append("The account's funded assignment uses a different profile version than this follower")
        if state.status not in ENTRY_ALLOWED_STATUSES:
            reasons.append(f"Follower funded account is {state.status}")
    return reasons


async def source_block_reason(db, source) -> str | None:
    """Followers trade only while the primary may: it runs and its Auto Trade is on. The one exception is
    the signal already dispatched when the primary's OWN funded account was paused or finished by its guard:
    that must not stop the other accounts from executing the same signal."""
    if source is None:
        return "Primary deployment not found"
    if str(source.status or "").upper() == "RUNNING" and bool(source.auto_trade_enabled):
        return None
    from ...db.models import FundedLiveState
    from .funded_guard_service import TERMINAL_ACCOUNT_STATES
    guard = (await db.execute(select(FundedLiveState.guard_status).where(
        FundedLiveState.deployment_id == source.id))).scalar_one_or_none()
    account = (await db.execute(select(FundedBrokerAccountState.status).where(
        FundedBrokerAccountState.broker_account_id == source.broker_account_id))).scalar_one_or_none()
    if str(source.status or "").upper() == "PAUSED" and (
            str(guard or "").upper() in {"FAILED", "PASS_READY"} or account in TERMINAL_ACCOUNT_STATES):
        return None
    return (f"Primary deployment is {source.status}" if str(source.status or "").upper() != "RUNNING"
            else "Primary deployment Auto Trade is disabled")


# --------------------------------------------------------------------------- dispatch creation


def signal_deadline(signal_state: dict, timeframe: str | None) -> datetime | None:
    """Entries keep the source candle's freshness deadline; EXIT (risk-reducing) has none."""
    if str(signal_state.get("signal_type") or "").upper() == "EXIT":
        return None
    from .runner_scheduler import ensure_utc, parse_timeframe_to_seconds
    candle = ensure_utc(signal_state.get("candle_time"))
    if candle is None:
        return _now()  # no candle identity: never executed late
    seconds = parse_timeframe_to_seconds(timeframe) + max(0, int(getattr(settings, "live_runner_max_order_age_after_close_seconds", 60)))
    return candle + timedelta(seconds=seconds)


async def prepare_dispatches(db, deployment, signal) -> list:
    """Create the durable per-follower dispatch rows in the source transaction (caller commits).

    Only for FUNDED sources (Standard deployments never reach a query here). Never raises: a failure
    is contained in a SAVEPOINT and simply means no funded follower dispatch for this signal.
    """
    dep = object.__getattribute__(deployment, "__dict__")
    sig = object.__getattribute__(signal, "__dict__")
    if _policy(dep) != "FUNDED" or not bool(getattr(settings, "funded_copy_trading_enabled", True)):
        return []
    if signal_copy_block_reason(sig) is not None:
        return []
    try:
        if not await copy_schema_ready(db):
            return []
        async with db.begin_nested():
            wanted = FundedCopyFollower.enabled.is_(True)
            if str(sig["signal_type"]).upper() == "EXIT":
                # A removed follower takes no new entries, but its open position still gets the strategy's exit.
                wanted = or_(wanted, select(LivePosition.id).where(
                    LivePosition.deployment_id == dep["id"], LivePosition.status == "OPEN",
                    LivePosition.broker_account_id == FundedCopyFollower.broker_account_id).exists())
            followers = (await db.execute(select(FundedCopyFollower.broker_account_id).where(
                FundedCopyFollower.source_deployment_id == dep["id"], wanted))).scalars().all()
            if not followers:
                return []
            deadline = signal_deadline(sig, dep.get("timeframe"))
            now = _now()
            rows = [{"user_id": dep["user_id"], "signal_id": sig["id"], "source_deployment_id": dep["id"],
                     "target_broker_account_id": account, "signal_type": str(sig["signal_type"]).upper(), "status": "PENDING",
                     "attempts": 0, "deadline_at": deadline, "next_attempt_at": now, "result_json": {}}
                    for account in followers]
            await db.execute(pg_insert(FundedCopyDispatch).values(rows).on_conflict_do_nothing(
                constraint="uq_funded_copy_dispatches_source_signal_account"))
            ids = (await db.execute(select(FundedCopyDispatch.id).where(
                FundedCopyDispatch.signal_id == sig["id"], FundedCopyDispatch.source_deployment_id == dep["id"],
                FundedCopyDispatch.status.in_(FUNDED_COPY_OPEN_DISPATCH)))).scalars().all()
        return list(ids)
    except Exception as exc:
        logger.warning("FUNDED_COPY_DISPATCH_PREPARE_FAILED error_type=%s", type(exc).__name__)
        return []


# --------------------------------------------------------------------------- follower execution


async def _claim(session_factory, dispatch_id, owner: str, now: datetime) -> FundedCopyDispatch | None:
    lease = timedelta(seconds=_cfg("funded_copy_lease_seconds", 180))
    async with session_factory() as db:
        row = (await db.execute(
            update(FundedCopyDispatch)
            .where(FundedCopyDispatch.id == dispatch_id,
                   FundedCopyDispatch.status.in_(("PENDING", "RETRY")),
                   or_(FundedCopyDispatch.next_attempt_at.is_(None), FundedCopyDispatch.next_attempt_at <= now),
                   or_(FundedCopyDispatch.lease_until.is_(None), FundedCopyDispatch.lease_until < now))
            .values(status="RUNNING", attempts=FundedCopyDispatch.attempts + 1, lease_owner=owner,
                    lease_until=now + lease, updated_at=now)
            .returning(FundedCopyDispatch))).scalar_one_or_none()
        await db.commit()
    return row


async def _finish(session_factory, dispatch_id, status: str, *, reason: str | None = None, order=None,
                  result: dict | None = None, now: datetime | None = None, retry_at: datetime | None = None) -> None:
    now = now or _now()
    values = {"status": status, "reason": (reason or "")[:2000] or None, "lease_owner": None, "lease_until": None,
              "updated_at": now, "result_json": result or {}}
    if status in ("SUBMITTED", "UNKNOWN", "REJECTED", "SKIPPED", "EXPIRED", "FAILED"):
        values["completed_at"] = now
    if retry_at is not None:
        values["next_attempt_at"] = retry_at
    if order is not None:
        state = object.__getattribute__(order, "__dict__")
        values.update(live_order_id=state.get("id"), broker_order_id=state.get("broker_order_id"))
    async with session_factory() as db:
        await db.execute(update(FundedCopyDispatch).where(FundedCopyDispatch.id == dispatch_id).values(**values))
        await db.commit()


def classify_order_outcome(order, signal_state: dict) -> tuple[str, str | None]:
    if order is not None:
        state = object.__getattribute__(order, "__dict__")
        status = str(state.get("status") or "").upper()
        raw = state.get("raw_response")
        if (status == "SKIPPED" and not state.get("broker_order_id") and isinstance(raw, dict)
                and raw.get("safe_pre_submit_retry") is True):
            return "RETRY", state.get("error_message") or "Not sent yet"  # provably never left the platform
        if status in SUBMITTED_ORDER_STATUSES:
            return "SUBMITTED", None
        if status in REJECTED_ORDER_STATUSES:
            return "REJECTED", object.__getattribute__(order, "__dict__").get("error_message") or f"Order {status}"
        return "UNKNOWN", f"Order status {status or 'UNKNOWN'} is not final; reconcile before any resend"
    reason = signal_state.get("rejection_reason") or "No follower order was created"
    if any(str(reason).startswith(prefix) for prefix in RETRYABLE_REJECTIONS):
        return "RETRY", reason
    return "REJECTED", reason


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(30, 2 ** max(1, int(attempts))))


async def run_dispatch(session_factory, dispatch_id, *, owner: str, now_fn: Callable[[], datetime] = _now,
                       executor: Callable | None = None) -> dict:
    """Execute one follower account for one signal. Never raises; never affects any other follower."""
    from .execution_engine import _canonical_copy_symbol, _client_order_id, _dispatch_copy_account
    from .funded_follower_setup import follower_snapshot
    now = now_fn()
    claimed = await _claim(session_factory, dispatch_id, owner, now)
    if claimed is None:
        return {"outcome": "BUSY"}
    if claimed.deadline_at is not None and claimed.deadline_at <= now:
        await _finish(session_factory, dispatch_id, "EXPIRED", reason="Signal deadline passed; never executed late", now=now)
        return {"outcome": "EXPIRED"}
    is_exit = claimed.signal_type == "EXIT"
    audit: dict[str, Any] = {}
    try:
        async with session_factory() as db:
            source = await db.get(StrategyDeployment, claimed.source_deployment_id)
            signal = await db.get(LiveSignal, claimed.signal_id)
            follower = (await db.execute(select(FundedCopyFollower).where(
                FundedCopyFollower.source_deployment_id == claimed.source_deployment_id,
                FundedCopyFollower.broker_account_id == claimed.target_broker_account_id))).scalar_one_or_none()
            reasons = await follower_block_reasons(db, source, follower, exit_only=is_exit)
            if not is_exit and (blocked := await source_block_reason(db, source)):
                reasons.insert(0, blocked)
            if signal is None:
                reasons.append("Source signal not found")
            if reasons:
                await db.rollback()
                await _finish(session_factory, dispatch_id, "SKIPPED", reason="; ".join(reasons), now=now_fn())
                return {"outcome": "SKIPPED", "reasons": reasons}
            target = follower_snapshot(source, follower)
            # The primary may have been paused by its own guard meanwhile (source_block_reason allows it).
            target.update(status="RUNNING", auto_trade_enabled=True)
            copied = {c.key: getattr(signal, c.key) for c in LiveSignal.__mapper__.column_attrs}
            copied.update(status="RECEIVED", rejection_reason=None, raw_payload={
                **(signal.raw_payload or {}),
                "funded_copy": {"dispatch_id": str(dispatch_id), "source_deployment_id": str(source.id),
                                "follower_broker_account_id": str(follower.broker_account_id)}})
            canonical = await _canonical_copy_symbol(db, source, signal)
            client_order_id = _client_order_id(SimpleNamespace(**target), SimpleNamespace(**copied), "EXIT" if is_exit else "ENTRY")
            await db.execute(update(FundedCopyDispatch).where(FundedCopyDispatch.id == dispatch_id).values(
                client_order_id=client_order_id))
            await db.commit()
        order = await _dispatch_copy_account(
            account_id=follower.broker_account_id, deployment_snapshot=target, signal_snapshot=copied,
            canonical_symbol=canonical, primary_signal_symbol=str(signal.symbol or ""),
            primary_mode=str(source.mode or "").upper(), primary_broker_code=None, primary_completed_at=_time.time(),
            deadline=claimed.deadline_at.timestamp() if claimed.deadline_at is not None else float("inf"),
            audit_out=audit, session_factory=session_factory, executor=executor)
    except Exception as exc:
        # Only preparation can raise here: the account worker contains its own failures.
        return await _retry_or_fail(session_factory, claimed, f"{type(exc).__name__}: {exc}"[:500], now_fn())
    result = {"order_status": audit.get("order_status"), "funded_risk": audit.get("funded_risk"),
              "metrics": {k: v for k, v in audit.items() if isinstance(v, (int, float, bool)) or k == "submitted_at"}}
    if audit.get("error_type"):
        error = f"{audit['error_type']}: {audit.get('reason')}"
        if audit.get("submitted_at"):
            await _finish(session_factory, dispatch_id, "UNKNOWN", result=result, now=now_fn(), reason=(
                f"Broker request may have been sent ({error}); reservation stays held until reconciled"))
            return {"outcome": "UNKNOWN"}
        return await _retry_or_fail(session_factory, claimed, error, now_fn())
    outcome, reason = classify_order_outcome(order, {"rejection_reason": audit.get("copy_rejection_reason")})
    if is_exit and outcome == "REJECTED" and order is not None:
        # The close failed. Repeating an exit is safe: it starts from a fresh read of the open positions.
        outcome = "RETRY"
    if outcome == "RETRY":
        return await _retry_or_fail(session_factory, claimed, reason, now_fn())
    await _finish(session_factory, dispatch_id, outcome, reason=reason, order=order, result=result, now=now_fn())
    return {"outcome": outcome, "reason": reason}


async def _retry_or_fail(session_factory, claimed: FundedCopyDispatch, error: str, now: datetime) -> dict:
    max_attempts = _cfg("funded_copy_max_attempts", 3)
    retry_at = now + _backoff(claimed.attempts)
    if claimed.attempts >= max_attempts or (claimed.deadline_at is not None and retry_at >= claimed.deadline_at):
        status = "EXPIRED" if claimed.deadline_at is not None and retry_at >= claimed.deadline_at else "FAILED"
        await _finish(session_factory, claimed.id, status, reason=f"Not submitted: {error}", now=now)
        return {"outcome": status}
    await _finish(session_factory, claimed.id, "RETRY", reason=f"Retrying (no broker submission happened): {error}",
                  now=now, retry_at=retry_at)
    return {"outcome": "RETRY"}


# --------------------------------------------------------------------------- recovery (reconcile worker)


async def recover_stale_running(session_factory, *, now: datetime | None = None) -> int:
    """RUNNING rows whose lease expired (worker died). Reconcile with the persisted order first."""
    now = now or _now()
    recovered = 0
    async with session_factory() as db:
        rows = (await db.execute(select(FundedCopyDispatch).where(
            FundedCopyDispatch.status == "RUNNING", FundedCopyDispatch.lease_until < now)
            .with_for_update(skip_locked=True).limit(100))).scalars().all()
        for row in rows:
            order = None
            if row.client_order_id:
                order = (await db.execute(select(LiveOrder).where(LiveOrder.client_order_id == row.client_order_id)))\
                    .scalar_one_or_none()
            if order is not None:
                outcome, reason = classify_order_outcome(order, {})
                row.status = outcome
                row.live_order_id, row.broker_order_id = order.id, order.broker_order_id
                row.reason = reason or "Recovered after worker restart from the persisted follower order"
                if outcome == "RETRY":  # provably never sent; the signal deadline still applies
                    row.next_attempt_at = now
                else:
                    row.completed_at = now
            else:
                # No order row => the reservation/order intent was never persisted => nothing was sent.
                row.status, row.next_attempt_at = "RETRY", now
                row.reason = "Recovered after worker restart; no follower order was persisted, safe to retry"
            row.lease_owner = row.lease_until = None
            row.updated_at = now
            recovered += 1
        await db.commit()
    return recovered


async def run_due_dispatches(session_factory, *, owner: str, now: datetime | None = None,
                             executor: Callable | None = None) -> dict:
    now = now or _now()
    await recover_stale_running(session_factory, now=now)
    async with session_factory() as db:
        if not await copy_schema_ready(db):
            return {"runs": 0}
        await db.execute(update(FundedCopyDispatch).where(
            FundedCopyDispatch.status.in_(("PENDING", "RETRY")), FundedCopyDispatch.deadline_at.is_not(None),
            FundedCopyDispatch.deadline_at <= now).values(
            status="EXPIRED", reason="Signal deadline passed before execution; never executed late",
            completed_at=now, updated_at=now))
        ids = (await db.execute(select(FundedCopyDispatch.id).where(
            FundedCopyDispatch.status.in_(("PENDING", "RETRY")),
            or_(FundedCopyDispatch.next_attempt_at.is_(None), FundedCopyDispatch.next_attempt_at <= now))
            .order_by(FundedCopyDispatch.created_at).limit(100))).scalars().all()
        await db.commit()
    timeout = _cfg("funded_copy_dispatch_timeout_seconds", 120)

    async def one(i):
        return await asyncio.wait_for(run_dispatch(session_factory, i, owner=owner, executor=executor), timeout=timeout)

    results = await asyncio.gather(*(one(i) for i in ids), return_exceptions=True)
    return {"runs": len(ids), "results": {str(i): (r if not isinstance(r, BaseException) else {"outcome": "ERROR",
                                                    "error_type": type(r).__name__}) for i, r in zip(ids, results)}}


async def dispatch_loop(session_factory, stop_event: asyncio.Event, *, owner: str) -> None:
    while not stop_event.is_set():
        if bool(getattr(settings, "funded_copy_trading_enabled", True)):
            try:
                await run_due_dispatches(session_factory, owner=owner)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("FUNDED_COPY_DISPATCH_LOOP_FAILED error_type=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_cfg("funded_copy_interval_seconds", 5))
        except asyncio.TimeoutError:
            pass


# --------------------------------------------------------------------------- views


def _num(value) -> str | None:
    return None if value is None else format(value, "f") if hasattr(value, "as_tuple") else str(value)


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


async def follower_views(db, source: StrategyDeployment, *, include_removed_open: bool = False) -> list[dict]:
    """The primary's followers with their own funded state, readiness and P&L.

    include_removed_open also returns removed followers that still hold an open position.
    """
    from ..brokers.factory import get_broker_code
    from .account_snapshot_service import account_financial_view
    from .funded_account_state_service import daily_floor_of
    rows = (await db.execute(select(FundedCopyFollower).where(FundedCopyFollower.source_deployment_id == source.id)
                             .order_by(FundedCopyFollower.created_at))).scalars().all()
    open_pnl = {str(a): (int(n), pnl) for a, n, pnl in (await db.execute(select(
        LivePosition.broker_account_id, func.count(LivePosition.id), func.sum(LivePosition.unrealized_pnl)).where(
        LivePosition.deployment_id == source.id, LivePosition.status == "OPEN",
        LivePosition.broker_account_id != source.broker_account_id).group_by(LivePosition.broker_account_id))).all()}
    out = []
    for row in rows:
        positions, floating = open_pnl.get(str(row.broker_account_id), (0, None))
        if not row.enabled and not (include_removed_open and positions):
            continue
        broker = await db.get(BrokerAccount, row.broker_account_id)
        state = (await db.execute(select(FundedBrokerAccountState).where(
            FundedBrokerAccountState.broker_account_id == row.broker_account_id))).unique().scalar_one_or_none()
        reasons = await follower_block_reasons(db, source, row)
        profile = (row.funded_profile_snapshot or {}).get("profile") or {}
        meta = broker.metadata_json if broker is not None and isinstance(broker.metadata_json, dict) else {}
        fin = account_financial_view(get_broker_code(broker), meta, meta.get("last_test") or {}) if broker is not None else {}
        # Both values are broker-verified and belong to the same account rule day.
        day_pnl = (state.last_verified_balance - state.daily_baseline_balance
                   if state is not None and state.last_verified_balance is not None and state.daily_baseline_balance is not None else None)
        out.append({
            "id": str(row.id), "broker_account_id": str(row.broker_account_id), "enabled": bool(row.enabled),
            "broker_label": getattr(broker, "account_label", None), "provider": get_broker_code(broker) if broker is not None else None,
            "mode": getattr(broker, "mode", None), "broker_status": getattr(broker, "status", None),
            "funded_profile_id": str(row.funded_profile_id), "profile_name": profile.get("name"),
            "phase_number": row.funded_phase_number, "profile_version": snapshot_version(row.funded_profile_snapshot),
            "risk_mode": row.funded_risk_mode, "fixed_risk_pct": _num(row.funded_fixed_risk_pct),
            "safety_buffer_pct": _num(row.funded_safety_buffer_pct), "configured_max_risk_pct": _num(row.funded_configured_max_risk_pct),
            "account_status": getattr(state, "status", None), "eligible": not [r for r in reasons if r != PENDING_START_REASON],
            "verification_pending": PENDING_START_REASON in reasons, "reasons": reasons,
            "initialization_status": (row.funded_initialization_json or {}).get("status"),
            "initialization_reason": (row.funded_initialization_json or {}).get("reason"),
            "balance": fin.get("balance"), "equity": fin.get("equity"),
            "currency": fin.get("currency") or profile.get("account_currency"), "snapshot_at": fin.get("snapshot_at"),
            "daily_floor": _num(daily_floor_of(state)) if state is not None else None,
            "max_loss_floor": _num(state.max_loss_floor) if state is not None else None,
            "open_positions": positions, "open_pnl": _num(floating), "day_realized_pnl": _num(day_pnl)})
    return out


async def dispatch_history(db, deployment_id, *, limit: int = 50) -> list[dict]:
    """Per-follower outcomes of this primary deployment's signals (newest first)."""
    from ...db.models import FundedRiskReservation
    from ..brokers.factory import get_broker_code
    from .funded_broker_exposure import _position_ref
    rows = (await db.execute(select(FundedCopyDispatch, LiveOrder, BrokerAccount)
                             .outerjoin(LiveOrder, LiveOrder.id == FundedCopyDispatch.live_order_id)
                             .outerjoin(BrokerAccount, BrokerAccount.id == FundedCopyDispatch.target_broker_account_id)
                             .where(FundedCopyDispatch.source_deployment_id == deployment_id)
                             .order_by(FundedCopyDispatch.created_at.desc()).limit(limit))).all()
    if not rows:
        return []
    reservations = {r.idempotency_key: r for r in (await db.execute(select(FundedRiskReservation).where(
        FundedRiskReservation.idempotency_key.in_([d.client_order_id for d, _o, _b in rows if d.client_order_id])))).scalars().all()}
    refs = {}
    for dispatch, order, _broker in rows:
        reservation = reservations.get(dispatch.client_order_id)
        refs[dispatch.id] = getattr(reservation, "broker_position_id", None) or (_position_ref(order) if order is not None else None)
    positions = {(str(p.broker_account_id), p.broker_position_id): p for p in (await db.execute(select(LivePosition).where(
        LivePosition.deployment_id == deployment_id,
        LivePosition.broker_position_id.in_([r for r in refs.values() if r])))).scalars().all()}
    out = []
    for r, order, broker in rows:
        reservation, risk = reservations.get(r.client_order_id), (r.result_json or {}).get("funded_risk") or {}
        position = positions.get((str(r.target_broker_account_id), refs[r.id]))
        approved = getattr(reservation, "approved_risk", None)
        balance = Decimal(str(risk["balance"])) if risk.get("balance") else None
        out.append({
            "id": str(r.id), "signal_id": str(r.signal_id), "source_deployment_id": str(r.source_deployment_id),
            "broker_account_id": str(r.target_broker_account_id) if r.target_broker_account_id else None,
            "broker_label": getattr(broker, "account_label", None),
            "provider": get_broker_code(broker) if broker is not None else None, "mode": getattr(broker, "mode", None),
            "signal_type": r.signal_type, "status": r.status, "attempts": r.attempts, "reason": r.reason,
            "risk_mode": risk.get("risk_mode"), "risk_tier": risk.get("risk_tier"),
            # Risk of the lot actually ordered (after rounding/caps), on the follower's own balance.
            "risk_amount": _num(approved) if approved else None,
            "risk_pct": _num((approved / balance).quantize(Decimal("0.00000001"))) if approved and balance else None,
            "quantity": _num(getattr(order, "qty", None)) or _num(getattr(reservation, "requested_qty", None)),
            "symbol": getattr(order, "symbol", None), "live_order_id": str(r.live_order_id) if r.live_order_id else None,
            "order_status": getattr(order, "status", None),
            "broker_order_id": r.broker_order_id or getattr(order, "broker_order_id", None), "broker_position_id": refs[r.id],
            "position_status": getattr(position, "status", None),
            # A closed TradeLocker position carries no realized P&L locally: unknown, never shown as zero.
            "pnl": None if position is None else _num(position.unrealized_pnl) if position.status == "OPEN"
            else _num(position.realized_pnl) if position.realized_pnl else None,
            "created_at": _iso(r.created_at), "completed_at": _iso(r.completed_at)})
    return out

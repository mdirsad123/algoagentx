"""Funded V1 Phase 5: independent funded copy trading.

A FUNDED source deployment may have explicit FUNDED follower deployments (funded_copy_followers).
For every fresh, real strategy signal of the source (ENGINE BUY/SELL/EXIT, not catch-up/monitor,
never a copy and never a FUNDED_GUARD action), one durable funded_copy_dispatches row per follower is
written in the source's transaction and committed BEFORE the source executes. Each follower then
runs independently, in its own session, with:

  * its OWN StrategyDeployment row (never a clone of the leader with a swapped broker account),
  * its own broker account, account state/lock, frozen profile+phase, symbol and instrument spec,
  * its own balance/equity/exposure (pre-trade sync), fixed base risk, DD floors and safety buffer,
  * the existing account_execution_lock and its own atomic reservation,
  * a target-specific client order id (follower deployment + follower account in the hash).

The leader's lot size, risk %, account size and order payload are never used: the follower executes
the strategy signal (side, entry/SL/TP prices, candle) through the normal FUNDED execution path.
The source's own fill, failure, lock or rejection does not gate followers. Follower execution calls
_execute_signal_for_account directly, so it can never fan out again (no recursion), and protection
actions never create signals, so FUNDED_GUARD can never reach this path.

Dispatch outcomes: SUBMITTED | REJECTED | SKIPPED | UNKNOWN (ambiguous broker request: the reservation
stays held, never resent) | RETRY (provably before any broker submission; bounded, until the signal
deadline) | EXPIRED | FAILED. The live reconcile worker resumes PENDING/RETRY rows and RUNNING rows
whose lease expired (worker restart), reconciling against the persisted order before any retry.
"""
from __future__ import annotations

import asyncio
import logging
import time as _time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable, Iterable

from sqlalchemy import or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ...core.config import settings
from ...db.models import (BrokerAccount, FundedBrokerAccountState, FundedCopyDispatch, FundedCopyFollower, LiveOrder,
                          LiveSignal, StrategyDeployment)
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
                        "Broker state refresh failed safely before execution")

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
        "AND to_regclass('funded_broker_account_states') IS NOT NULL"))).scalar())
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


# A follower saved with deferred EXISTING_IN_PROGRESS verification: it may be mapped (it is stopped and
# never receives a dispatch until RUNNING, and Start verifies its history before any state exists).
PENDING_START_REASON = "Follower in-progress state is verified from broker history when the follower is started"


def mapping_block_reasons(reasons: list[str]) -> list[str]:
    """Reasons that prevent mapping a follower (the pending-at-start verification does not)."""
    return [r for r in reasons if r != PENDING_START_REASON]


def follower_risk_reasons(target) -> list[str]:
    """The follower's OWN risk configuration (never the source's): FIXED needs its own positive fixed %;
    DYNAMIC needs valid active risk tiers in the follower's own frozen profile snapshot."""
    from .funded_guard_service import validate_risk_tiers
    mode = str(getattr(target, "funded_risk_mode", None) or "").upper()
    if mode == "FIXED":
        fixed = getattr(target, "funded_fixed_risk_pct", None)
        if not fixed or float(fixed) <= 0 or float(fixed) > 0.10:
            return ["Follower FIXED risk requires a fixed risk % greater than 0 and at most 10%"]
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


async def follower_block_reasons(db, source, target, *, at_dispatch: bool = False) -> list[str]:
    """Everything that makes `target` an invalid/ineligible funded follower of `source`."""
    from ..brokers.factory import get_broker_code
    reasons: list[str] = []
    if target is None:
        return ["Follower deployment not found"]
    if source is None:
        return ["Source deployment not found"]
    if str(target.id) == str(source.id):
        return ["A deployment cannot follow itself"]
    if str(target.user_id) != str(source.user_id):
        return ["Follower deployment not found"]   # no existence leak across users
    if _policy(source) != "FUNDED":
        reasons.append("Funded copy trading requires a FUNDED source deployment")
    if _policy(target) != "FUNDED":
        reasons.append("Follower must be a FUNDED deployment")
    if not target.broker_account_id:
        reasons.append("Follower has no broker account")
    elif str(target.broker_account_id) == str(source.broker_account_id):
        reasons.append("Follower must use its own broker account, not the source account")
    if str(target.mode or "").upper() != str(source.mode or "").upper():
        reasons.append("Follower DEMO/LIVE mode differs from the source")
    if str(target.mode or "").upper() not in SUPPORTED_FOLLOWER_MODES:
        reasons.append(f"Funded followers are supported in {sorted(SUPPORTED_FOLLOWER_MODES)} mode only")
    if str(target.instrument or "").upper() != str(source.instrument or "").upper():
        reasons.append("Follower instrument differs from the source instrument")
    if str(target.timeframe or "") != str(source.timeframe or ""):
        reasons.append("Follower timeframe differs from the source timeframe")
    reasons.extend(follower_risk_reasons(target))
    if bool(getattr(target, "auto_runner_enabled", False)):
        reasons.append("Follower must be execution-only (Auto Runner off) so it never also trades its own signals")
    if at_dispatch:
        if str(target.status or "").upper() != "RUNNING":
            reasons.append(f"Follower deployment is {target.status}")
        if not bool(target.auto_trade_enabled):
            reasons.append("Follower Auto Trade is disabled")
    if target.broker_account_id:
        broker = await db.get(BrokerAccount, target.broker_account_id)
        if broker is None or str(broker.user_id) != str(target.user_id):
            reasons.append("Follower broker account not found")
        else:
            if str(broker.status or "").upper() != "CONNECTED":
                reasons.append("Follower broker account is not CONNECTED")
            if str(broker.mode or "").upper() != str(source.mode or "").upper():
                reasons.append("Follower broker account DEMO/LIVE environment differs from the source")
            provider = get_broker_code(broker)
            if provider not in SUPPORTED_FOLLOWER_PROVIDERS:
                reasons.append(f"Funded follower execution is not supported for provider {provider}")
        pending = (str(getattr(target, "funded_attach_mode", "") or "").upper() == "EXISTING_IN_PROGRESS"
                   and (getattr(target, "funded_initialization_json", None) or {}).get("verification") == "PENDING_AT_START")
        state = (await db.execute(select(FundedBrokerAccountState.status, FundedBrokerAccountState.profile_id,
                                         FundedBrokerAccountState.phase_number, FundedBrokerAccountState.profile_snapshot)
                                  .where(FundedBrokerAccountState.broker_account_id == target.broker_account_id))).one_or_none()
        if state is None and pending:
            reasons.append(PENDING_START_REASON)
        elif state is None:
            reasons.append("Follower broker account has no funded account state")
        else:
            if str(state.profile_id) != str(target.funded_profile_id) or int(state.phase_number) != int(target.funded_phase_number or 1):
                reasons.append("Follower account state profile/phase does not match the follower deployment")
            elif snapshot_version(getattr(state, "profile_snapshot", None)) != snapshot_version(getattr(target, "funded_profile_snapshot", None)):
                reasons.append("Follower account state profile version does not match the follower deployment (apply the new version first)")
            if state.status not in ENTRY_ALLOWED_STATUSES:
                reasons.append(f"Follower funded account is {state.status}")
    # No chains: a follower is never a source, and a source is never a follower.
    chained = (await db.execute(select(FundedCopyFollower.id).where(or_(
        FundedCopyFollower.source_deployment_id == target.id,
        FundedCopyFollower.target_deployment_id == source.id)).limit(1))).scalar_one_or_none()
    if chained is not None:
        reasons.append("Funded copy chains are not allowed (follower is a source, or source is a follower)")
    return reasons


class FundedCopyConfigError(ValueError):
    pass


async def set_followers(db, source: StrategyDeployment, target_ids: Iterable[Any], *,
                        keep_mapped: Iterable[Any] = ()) -> list[FundedCopyFollower]:
    """Replace the source's follower mapping. Validates every target; rejects duplicates. Caller commits.

    keep_mapped: already-mapped followers the user kept that may be temporarily ineligible (locked,
    paused, stale snapshot). They stay mapped without re-validation here, because every dispatch
    re-validates its follower (at_dispatch) and a blocked follower is skipped on its own.
    """
    ids = [str(x) for x in target_ids or []]
    if len(ids) != len(set(ids)):
        raise FundedCopyConfigError("Duplicate follower deployments selected")
    if ids and _policy(source) != "FUNDED":
        raise FundedCopyConfigError("Funded copy trading requires a FUNDED source deployment")
    already = {str(r) for r in (await db.execute(select(FundedCopyFollower.target_deployment_id).where(
        FundedCopyFollower.source_deployment_id == source.id))).scalars().all()}
    keep = {str(x) for x in keep_mapped or ()} & already
    targets = []
    accounts: dict[str, str] = {}
    for tid in ids:
        target = await db.get(StrategyDeployment, tid)
        other_source = (await db.execute(select(FundedCopyFollower.source_deployment_id).where(
            FundedCopyFollower.target_deployment_id == target.id,
            FundedCopyFollower.source_deployment_id != source.id))).scalar_one_or_none() if target is not None else None
        if other_source is not None:
            raise FundedCopyConfigError(f"Deployment {tid} already follows another source (ambiguous)")
        reasons = mapping_block_reasons(await follower_block_reasons(db, source, target))
        if reasons and tid in keep and target is not None:
            # identity/ownership/chain problems are never kept, only transient readiness ones
            hard = [r for r in reasons if r in ("Follower deployment not found", "A deployment cannot follow itself")
                    or r.startswith("Funded copy chains") or "own broker account" in r]
            reasons = hard
        if reasons:
            raise FundedCopyConfigError(f"Follower {tid} rejected: " + "; ".join(reasons))
        account = str(target.broker_account_id)
        if account in accounts:
            raise FundedCopyConfigError(f"Followers {accounts[account]} and {tid} use the same broker account; "
                                        "one signal would be traded twice on one account")
        accounts[account] = tid
        targets.append(target)
    existing = {str(r.target_deployment_id): r for r in (await db.execute(select(FundedCopyFollower).where(
        FundedCopyFollower.source_deployment_id == source.id))).scalars().all()}
    for tid, row in existing.items():
        if tid not in ids:
            await db.delete(row)
    out = []
    for target in targets:
        row = existing.get(str(target.id))
        if row is None:
            row = FundedCopyFollower(user_id=source.user_id, source_deployment_id=source.id,
                                     target_deployment_id=target.id, enabled=True)
            db.add(row)
        row.enabled = True
        out.append(row)
    await db.flush()
    return out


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
            followers = (await db.execute(select(FundedCopyFollower.target_deployment_id).where(
                FundedCopyFollower.source_deployment_id == dep["id"], FundedCopyFollower.enabled.is_(True)))).scalars().all()
            if not followers:
                return []
            deadline = signal_deadline(sig, dep.get("timeframe"))
            now = _now()
            rows = [{"user_id": dep["user_id"], "signal_id": sig["id"], "source_deployment_id": dep["id"],
                     "target_deployment_id": t, "signal_type": str(sig["signal_type"]).upper(), "status": "PENDING",
                     "attempts": 0, "deadline_at": deadline, "next_attempt_at": now, "result_json": {}}
                    for t in followers]
            await db.execute(pg_insert(FundedCopyDispatch).values(rows).on_conflict_do_nothing(
                constraint="uq_funded_copy_dispatches_signal_target"))
            ids = (await db.execute(select(FundedCopyDispatch.id).where(
                FundedCopyDispatch.signal_id == sig["id"],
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
        status = str(object.__getattribute__(order, "__dict__").get("status") or "").upper()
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


def _copy_signal(signal: LiveSignal, target: StrategyDeployment, dispatch: FundedCopyDispatch) -> SimpleNamespace:
    data = {c.key: getattr(signal, c.key) for c in LiveSignal.__mapper__.column_attrs}
    data["symbol"] = target.instrument
    data["status"] = "RECEIVED"
    data["rejection_reason"] = None
    data["raw_payload"] = {**(signal.raw_payload or {}),
                           "funded_copy": {"dispatch_id": str(dispatch.id), "source_signal_id": str(signal.id),
                                           "source_deployment_id": str(dispatch.source_deployment_id),
                                           "target_deployment_id": str(target.id)}}
    return SimpleNamespace(**data)


async def run_dispatch(session_factory, dispatch_id, *, owner: str, now_fn: Callable[[], datetime] = _now,
                       executor: Callable | None = None) -> dict:
    """Execute one follower for one signal. Never raises; never affects any other follower."""
    from ..brokers.request_context import OrderRequestContext, order_request_context
    now = now_fn()
    claimed = await _claim(session_factory, dispatch_id, owner, now)
    if claimed is None:
        return {"outcome": "BUSY"}
    if claimed.deadline_at is not None and claimed.deadline_at <= now:
        await _finish(session_factory, dispatch_id, "EXPIRED", reason="Signal deadline passed; never executed late", now=now)
        return {"outcome": "EXPIRED"}
    if executor is None:
        from .execution_engine import _execute_signal_for_account as executor  # noqa: N806
    from .execution_engine import _client_order_id
    context = token = None
    copy_signal = None
    async with session_factory() as db:
        try:
            target = await db.get(StrategyDeployment, claimed.target_deployment_id)
            source = await db.get(StrategyDeployment, claimed.source_deployment_id)
            signal = await db.get(LiveSignal, claimed.signal_id)
            reasons = await follower_block_reasons(db, source, target, at_dispatch=True)
            if signal is None:
                reasons.append("Source signal not found")
            if reasons:
                await db.rollback()
                await _finish(session_factory, dispatch_id, "SKIPPED", reason="; ".join(reasons), now=now_fn())
                return {"outcome": "SKIPPED", "reasons": reasons}
            copy_signal = _copy_signal(signal, target, claimed)
            client_order_id = _client_order_id(target, copy_signal, "ENTRY" if copy_signal.signal_type in ("BUY", "SELL") else "EXIT")
            await db.execute(update(FundedCopyDispatch).where(FundedCopyDispatch.id == dispatch_id).values(
                client_order_id=client_order_id, target_broker_account_id=target.broker_account_id))
            await db.commit()
            deadline = claimed.deadline_at.timestamp() if claimed.deadline_at is not None else float("inf")
            context = OrderRequestContext(deadline, str(signal.id), str(target.broker_account_id), _time.time())
            context.metrics.update(deployment_id=str(target.id), funded_copy_dispatch_id=str(dispatch_id))
            token = order_request_context.set(context)
            order = await executor(db, target, copy_signal)
            await db.commit()
        except Exception as exc:
            await db.rollback()
            submitted = bool(context is not None and context.metrics.get("submitted_at"))
            error = f"{type(exc).__name__}: {exc}"[:500]
            if submitted:
                await _finish(session_factory, dispatch_id, "UNKNOWN", reason=f"Broker request may have been sent ({error}); "
                              "reservation stays held until reconciled", now=now_fn())
                return {"outcome": "UNKNOWN"}
            return await _retry_or_fail(session_factory, claimed, error, now_fn())
        finally:
            if token is not None:
                order_request_context.reset(token)
    outcome, reason = classify_order_outcome(order, copy_signal.__dict__)
    result = {"order_status": None if order is None else object.__getattribute__(order, "__dict__").get("status"),
              "metrics": {k: v for k, v in (context.metrics if context else {}).items() if isinstance(v, (str, int, float, bool))}}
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
                row.status = "UNKNOWN" if outcome in ("RETRY",) else outcome
                row.live_order_id, row.broker_order_id = order.id, order.broker_order_id
                row.reason = reason or "Recovered after worker restart from the persisted follower order"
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


async def follower_options(db, source: StrategyDeployment) -> list[dict]:
    """The user's FUNDED deployments with readiness, for the settings selector."""
    from ..brokers.factory import get_broker_code
    selected = {str(r.target_deployment_id) for r in (await db.execute(select(FundedCopyFollower).where(
        FundedCopyFollower.source_deployment_id == source.id))).scalars().all()}
    rows = (await db.execute(select(StrategyDeployment).where(
        StrategyDeployment.user_id == source.user_id, StrategyDeployment.id != source.id,
        StrategyDeployment.account_policy_type == "FUNDED",
        StrategyDeployment.status.notin_(("ARCHIVED", "DELETED"))))).scalars().all()
    out = []
    for row in rows:
        broker = await db.get(BrokerAccount, row.broker_account_id) if row.broker_account_id else None
        state = (await db.execute(select(FundedBrokerAccountState.status).where(
            FundedBrokerAccountState.broker_account_id == row.broker_account_id))).scalar_one_or_none() if row.broker_account_id else None
        reasons = await follower_block_reasons(db, source, row)
        profile = ((row.funded_profile_snapshot or {}).get("profile") or {})
        fin: dict = {}
        if broker is not None:
            from .account_snapshot_service import account_financial_view
            meta = broker.metadata_json if isinstance(broker.metadata_json, dict) else {}
            fin = account_financial_view(get_broker_code(broker), meta, meta.get("last_test") or {})
        out.append({"deployment_id": str(row.id), "name": row.name, "instrument": row.instrument, "timeframe": row.timeframe,
                    "broker_account_id": str(row.broker_account_id) if row.broker_account_id else None,
                    "broker_label": getattr(broker, "account_label", None), "provider": get_broker_code(broker) if broker else None,
                    "mode": row.mode, "profile_name": profile.get("name"), "phase_number": row.funded_phase_number,
                    "profile_version": snapshot_version(row.funded_profile_snapshot),
                    "account_status": state, "eligible": not mapping_block_reasons(reasons), "reasons": reasons,
                    "verification_pending": PENDING_START_REASON in reasons,
                    "selected": str(row.id) in selected,
                    "deployment_status": row.status, "auto_trade_enabled": bool(row.auto_trade_enabled),
                    "risk_mode": row.funded_risk_mode, "fixed_risk_pct": _num(row.funded_fixed_risk_pct),
                    "safety_buffer_pct": _num(row.funded_safety_buffer_pct),
                    "configured_max_risk_pct": _num(row.funded_configured_max_risk_pct),
                    "balance": fin.get("balance"), "equity": fin.get("equity"),
                    "currency": fin.get("currency") or profile.get("account_currency"),
                    "snapshot_at": fin.get("snapshot_at")})
    return out


async def dispatch_history(db, deployment_id, *, limit: int = 50) -> list[dict]:
    """Per-follower outcomes where this deployment is the source or the follower (newest first)."""
    from ..brokers.factory import get_broker_code
    rows = (await db.execute(select(FundedCopyDispatch).where(or_(
        FundedCopyDispatch.source_deployment_id == deployment_id, FundedCopyDispatch.target_deployment_id == deployment_id))
        .order_by(FundedCopyDispatch.created_at.desc()).limit(limit))).scalars().all()
    deployments = {str(d.id): d for d in (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id.in_(
        {r.target_deployment_id for r in rows} | {r.source_deployment_id for r in rows})))).scalars().all()} if rows else {}
    brokers = {str(b.id): b for b in (await db.execute(select(BrokerAccount).where(BrokerAccount.id.in_(
        {d.broker_account_id for d in deployments.values() if d.broker_account_id})))).scalars().all()} if deployments else {}

    def iso(v):
        return v.isoformat() if v is not None else None

    out = []
    for r in rows:
        target = deployments.get(str(r.target_deployment_id))
        broker = brokers.get(str(target.broker_account_id)) if target is not None and target.broker_account_id else None
        out.append({"id": str(r.id), "signal_id": str(r.signal_id), "source_deployment_id": str(r.source_deployment_id),
                    "source_deployment_name": getattr(deployments.get(str(r.source_deployment_id)), "name", None),
                    "target_deployment_id": str(r.target_deployment_id), "target_deployment_name": getattr(target, "name", None),
                    "target_broker_label": getattr(broker, "account_label", None),
                    "target_provider": get_broker_code(broker) if broker is not None else None,
                    "target_mode": getattr(target, "mode", None), "signal_type": r.signal_type, "status": r.status,
                    "attempts": r.attempts, "reason": r.reason, "live_order_id": str(r.live_order_id) if r.live_order_id else None,
                    "broker_order_id": r.broker_order_id, "created_at": iso(r.created_at), "completed_at": iso(r.completed_at)})
    return out

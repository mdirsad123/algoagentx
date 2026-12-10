"""Account-level Funded V1 state (Phase 1B): assignment, verified broker snapshots, outbox.

PostgreSQL is authoritative. Every state change in this module:
  1. locks the account's state row (SELECT ... FOR UPDATE),
  2. changes it (SQLAlchemy bumps state_version through version_id_col),
  3. adds exactly one FundedAccountStateEvent for the new version,
in the caller's transaction. Nothing here commits: the caller's commit makes the state change
and its event durable together, or neither.

Phase 4: every verified snapshot is also evaluated by funded_account_lifecycle (breach, day pause,
target and qualification, all from the frozen rules); a locking transition opens the protection
run (funded_protection_service) in the same transaction. Copy trading is not handled here.
"""
from __future__ import annotations

import logging
import time as _time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from ...core.config import settings
from ...db.models import BrokerAccount, FundedAccountStateEvent, FundedBrokerAccountState
from ..funded_backtest.rule_engine import calculate_daily_floor, calculate_max_loss_floor
from ..funded_backtest.snapshots import build_profile_snapshot
from .funded_guard_service import validate_funded_profile_for_user

logger = logging.getLogger(__name__)

# Fixed namespace: event id = uuid5(namespace, "<state id>:<version>") is stable across retries.
EVENT_NAMESPACE = uuid.UUID("5d0f7a43-58a1-4d7e-9b1e-3c3f0b1e6a10")
SNAPSHOT_SCHEMA = 1
MAX_FUTURE_SKEW = timedelta(minutes=2)
DAILY_MODES = {"STATIC_INITIAL_BALANCE", "START_OF_DAY_BALANCE", "START_OF_DAY_EQUITY"}
MAX_MODES = {"STATIC_INITIAL_BALANCE", "TRAILING_BALANCE", "TRAILING_EQUITY", "HIGH_WATER_MARK"}


class FundedAccountStateError(ValueError):
    """Request rejected (ownership, profile, phase or lifecycle); nothing was changed."""


@dataclass(frozen=True)
class SnapshotResult:
    outcome: str  # NO_FUNDED_STATE | CLOSED | STALE | INVALID | UPDATED | ACTIVATED | ERROR
    state_version: int | None = None
    status: str | None = None
    reason: str | None = None


# --------------------------------------------------------------------------- helpers


def _uuid(value: Any) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def event_id_for(account_state_id: Any, state_version: int) -> uuid.UUID:
    return uuid.uuid5(EVENT_NAMESPACE, f"{account_state_id}:{int(state_version)}")


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def _utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


_MONEY_Q = Decimal("0.00000001")


def _money(value: Any) -> str | None:
    """Canonical money text (8 dp, the column scale) so event payloads and rebuilds match exactly."""
    dec = _dec(value)
    return None if dec is None else format(dec.quantize(_MONEY_Q), "f")


def rule_date_for(moment: datetime, tz_name: str, reset_text: str) -> date:
    """Funded trading day containing `moment` (same convention as the deployment guard)."""
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except ZoneInfoNotFoundError as exc:
        raise FundedAccountStateError(f"Invalid funded rule timezone: {tz_name}") from exc
    try:
        hh, mm = [int(x) for x in str(reset_text or "00:00")[:5].split(":", 1)]
        reset = time(hour=hh, minute=mm)
    except Exception as exc:
        raise FundedAccountStateError(f"Invalid funded daily_reset_time: {reset_text}") from exc
    local = moment.astimezone(tz)
    day = local.date()
    return day - timedelta(days=1) if local.time() < reset else day


def _phase_rules(snapshot: dict[str, Any], phase_number: int) -> dict[str, Any]:
    phases = snapshot.get("phases") or []
    match = next((dict(p) for p in phases if int(p.get("phase_number") or 0) == int(phase_number)), None)
    if match is not None:
        return match
    if phases:
        raise FundedAccountStateError(f"Funded profile has no phase {phase_number}")
    if int(phase_number) != 1:
        raise FundedAccountStateError("A profile without phases supports phase 1 only")
    # Instant profiles keep thresholds in rules_json/payout_config (same as the deployment guard).
    profile = snapshot.get("profile") or {}
    return {"phase_number": 1, **(profile.get("rules_json") or {}), **(profile.get("payout_config") or {})}


def _validate_drawdown_rules(rules: dict[str, Any]) -> None:
    for pct_key, mode_key, modes in (("daily_drawdown_pct", "daily_drawdown_mode", DAILY_MODES),
                                     ("max_drawdown_pct", "max_drawdown_mode", MAX_MODES)):
        pct = _dec(rules.get(pct_key))
        if pct is None or not (Decimal("0") < pct < Decimal("1")):
            raise FundedAccountStateError(f"Funded phase {pct_key} must be a fraction between 0 and 1")
        if str(rules.get(mode_key) or "").upper() not in modes:
            raise FundedAccountStateError(f"Funded phase {mode_key} is missing or unsupported")


def daily_floor_of(state: FundedBrokerAccountState) -> Decimal | None:
    rules = state.phase_rules_snapshot or {}
    if state.daily_rule_date is None:
        return None
    return calculate_daily_floor(
        rules.get("daily_drawdown_mode"), initial_balance=state.initial_account_size,
        start_balance=state.daily_baseline_balance, start_equity=state.daily_baseline_equity,
        drawdown_pct=rules.get("daily_drawdown_pct"))


def build_state_snapshot(state: FundedBrokerAccountState) -> dict[str, Any]:
    """The derived fast-access representation (Redis value and event payload)."""
    rules = state.phase_rules_snapshot or {}
    return {
        "schema": SNAPSHOT_SCHEMA,
        "account_state_id": str(state.id),
        "broker_account_id": str(state.broker_account_id),
        "user_id": str(state.user_id),
        "profile_id": str(state.profile_id),
        "phase_number": int(state.phase_number),
        "phase_id": rules.get("id"),
        "status": state.status,
        "lock_reason": state.lock_reason,
        "locked_at": _iso(state.locked_at),
        "account_currency": state.account_currency,
        "initial_account_size": _money(state.initial_account_size),
        "daily": {
            "rule_date": _iso(state.daily_rule_date),
            "rule_timezone": state.rule_timezone,
            "reset_time": state.daily_reset_time,
            "baseline_balance": _money(state.daily_baseline_balance),
            "baseline_equity": _money(state.daily_baseline_equity),
            "baseline_at": _iso(state.daily_baseline_at),
            "drawdown_mode": rules.get("daily_drawdown_mode"),
            "drawdown_pct": _iso(rules.get("daily_drawdown_pct")),
            "floor": _money(daily_floor_of(state)),
        },
        "max_drawdown": {
            "mode": state.max_drawdown_mode,
            "drawdown_pct": _iso(rules.get("max_drawdown_pct")),
            "reference": _money(state.max_drawdown_reference),
            "high_water_balance": _money(state.high_water_balance),
            "high_water_equity": _money(state.high_water_equity),
            "floor": _money(state.max_loss_floor),
            "reference_at": _iso(state.max_drawdown_reference_at),
        },
        "verified": {
            "balance": _money(state.last_verified_balance),
            "equity": _money(state.last_verified_equity),
            "broker_snapshot_at": _iso(state.broker_snapshot_at),
        },
        "exposure": {
            "synced_at": _iso(getattr(state, "exposure_synced_at", None)),
            "complete": bool(getattr(state, "exposure_complete", False)),
            "incomplete_reason": getattr(state, "exposure_incomplete_reason", None),
            "reserved_risk": _money(getattr(state, "reserved_risk", None)),
            "open_exposure_risk": _money(getattr(state, "open_exposure_risk", None)),
            "unknown_count": int(getattr(state, "unknown_exposure_count", 0) or 0),
        },
        "lifecycle": {
            "breach_rule": getattr(state, "breach_rule", None),
            "breach_threshold": _money(getattr(state, "breach_threshold", None)),
            "breach_measured_value": _money(getattr(state, "breach_measured_value", None)),
            "breached_at": _iso(getattr(state, "breached_at", None)),
            "day_paused_rule_date": _iso(getattr(state, "day_paused_rule_date", None)),
            "target_metric": getattr(state, "target_metric", None),
            "target_value": _money(getattr(state, "target_value", None)),
            "target_progress_pct": _iso(getattr(state, "target_progress_pct", None)),
            "target_reached_at": _iso(getattr(state, "target_reached_at", None)),
            "trading_days": int(getattr(state, "trading_days", 0) or 0),
            "qualifying_days": int(getattr(state, "qualifying_days", 0) or 0),
            "pass_ready_at": _iso(getattr(state, "pass_ready_at", None)),
            "official_pass_confirmed_at": _iso(getattr(state, "official_pass_confirmed_at", None)),
            "phase_transition_pending_at": _iso(getattr(state, "phase_transition_pending_at", None)),
            "protection_status": getattr(state, "protection_status", None),
        },
        "state_version": int(state.state_version),
        "state_updated_at": _iso(state.updated_at or datetime.now(timezone.utc)),
    }


async def _emit(db: AsyncSession, state: FundedBrokerAccountState, event_type: str, extra: dict | None = None) -> FundedAccountStateEvent:
    """Flush the state (bumping state_version) and add the outbox event for that exact version."""
    state.updated_at = datetime.now(timezone.utc)
    await db.flush()
    payload = build_state_snapshot(state)
    payload["event_type"] = event_type
    if extra:
        payload["detail"] = extra
    event = FundedAccountStateEvent(
        id=event_id_for(state.id, state.state_version), account_state_id=state.id,
        broker_account_id=state.broker_account_id, user_id=state.user_id, event_type=event_type,
        state_version=int(state.state_version), payload=payload)
    db.add(event)
    await db.flush()
    return event


async def _lock_state(db: AsyncSession, broker_account_id: Any) -> FundedBrokerAccountState | None:
    return (await db.execute(
        select(FundedBrokerAccountState)
        .where(FundedBrokerAccountState.broker_account_id == broker_account_id)
        .options(noload(FundedBrokerAccountState.broker_account), noload(FundedBrokerAccountState.profile))
        .with_for_update(of=FundedBrokerAccountState)
        .execution_options(populate_existing=True)
    )).unique().scalar_one_or_none()


# --------------------------------------------------------------------------- assignment


async def assign_funded_profile(
    db: AsyncSession, *, broker_account_id: Any, user_id: Any, profile_id: Any, phase_number: int = 1,
    profile_snapshot: dict | None = None,
) -> FundedBrokerAccountState:
    """Assign a profile/phase to the caller's own broker account and freeze its rules.

    The broker account must belong to `user_id`; the profile must be the user's own active
    profile or an active admin shared template (validate_funded_profile_for_user). A new or
    re-assigned account starts PENDING_VERIFICATION; re-assignment is allowed only before it is
    verified (status PENDING_VERIFICATION). Caller commits.
    """
    if int(phase_number) < 1:
        raise FundedAccountStateError("phase_number must be >= 1")
    try:
        broker_account_id, user_id, profile_id = (_uuid(broker_account_id), _uuid(user_id), _uuid(profile_id))
    except (TypeError, ValueError) as exc:
        raise FundedAccountStateError("Invalid broker account, user or profile id") from exc
    account = (await db.execute(select(BrokerAccount.id).where(
        BrokerAccount.id == broker_account_id, BrokerAccount.user_id == user_id))).scalar_one_or_none()
    if account is None:  # same message for missing and foreign accounts: no existence leak
        raise FundedAccountStateError("Broker account not found")
    try:
        profile, phases, tiers = await validate_funded_profile_for_user(db, profile_id, user_id)
    except ValueError as exc:
        raise FundedAccountStateError(str(exc)) from exc

    snapshot = build_profile_snapshot(profile, phases, tiers)
    if profile_snapshot:
        # The deployment's own validated snapshot of this same (ownership-checked) profile:
        # the account is frozen to exactly the rules the deployment was approved with.
        if str(((profile_snapshot.get("profile") or {}).get("id")) or profile.id) != str(profile.id):
            raise FundedAccountStateError("Deployment profile snapshot does not belong to the selected profile")
        snapshot = profile_snapshot
    rules = _phase_rules(snapshot, phase_number)
    _validate_drawdown_rules(rules)
    rules_cfg = (snapshot.get("profile") or {}).get("rules_json") or {}
    tz_name = str(rules_cfg.get("rule_timezone") or "UTC")
    reset_text = str(rules_cfg.get("daily_reset_time") or "00:00")[:5]
    rule_date_for(datetime.now(timezone.utc), tz_name, reset_text)  # validates both

    frozen = dict(
        profile_id=profile.id, phase_number=int(phase_number), profile_snapshot=snapshot,
        phase_rules_snapshot=rules, risk_plan_snapshot=list(snapshot.get("risk_tiers") or []),
        rule_engine_version=str(snapshot.get("rule_engine_version")),
        snapshot_taken_at=datetime.now(timezone.utc),
        initial_account_size=Decimal(str(profile.account_size)),
        account_currency=str(profile.account_currency or "USD"),
        rule_timezone=tz_name, daily_reset_time=reset_text,
        max_drawdown_mode=str(rules["max_drawdown_mode"]).upper(),
    )
    state = await _lock_state(db, broker_account_id)
    if state is not None:
        if state.user_id != user_id:
            raise FundedAccountStateError("Broker account not found")
        if state.status == "CLOSED":
            # A released account starts a brand-new, unverified assignment. The previous
            # assignment's full history stays in funded_account_state_events.
            blockers = await assignment_release_blockers(db, state, deployments_except=(profile_id, int(phase_number)))
            if blockers:
                raise FundedAccountStateError("Released funded account cannot be re-assigned yet: " + "; ".join(blockers))
            previous = {"previous_profile_id": str(state.profile_id), "previous_phase_number": int(state.phase_number),
                        "previous_profile_version": _snapshot_version(state.profile_snapshot)}
            _reset_runtime_progress(state)
            state.status = "PENDING_VERIFICATION"
            for key, value in frozen.items():
                setattr(state, key, value)
            await _emit(db, state, "ACCOUNT_REASSIGNED", {"reopened_from": "CLOSED", **previous})
            return state
        if state.status != "PENDING_VERIFICATION":
            raise FundedAccountStateError(f"Funded account is {state.status}; its rules can no longer be re-assigned")
        for key, value in frozen.items():
            setattr(state, key, value)
        await _emit(db, state, "ACCOUNT_REASSIGNED")
        return state

    state = FundedBrokerAccountState(id=uuid.uuid4(), broker_account_id=broker_account_id, user_id=user_id,
                                     status="PENDING_VERIFICATION",
                                     updated_at=datetime.now(timezone.utc), exposure_complete=False,
                                     reserved_risk=Decimal("0"), open_exposure_risk=Decimal("0"),
                                     unknown_exposure_count=0, **frozen)
    try:
        async with db.begin_nested():
            db.add(state)
            await db.flush()
    except IntegrityError as exc:  # concurrent first assignment for the same account
        raise FundedAccountStateError("Funded account state already exists for this broker account") from exc
    db.add(FundedAccountStateEvent(
        id=event_id_for(state.id, state.state_version), account_state_id=state.id,
        broker_account_id=state.broker_account_id, user_id=state.user_id, event_type="ACCOUNT_ASSIGNED",
        state_version=int(state.state_version), payload={**build_state_snapshot(state), "event_type": "ACCOUNT_ASSIGNED"}))
    await db.flush()
    return state


# --------------------------------------------------------------------------- verified snapshots


def _apply_drawdown_reference(state: FundedBrokerAccountState, balance: Decimal, equity: Decimal, at: datetime) -> None:
    rules = state.phase_rules_snapshot or {}
    initial = Decimal(str(state.initial_account_size))
    # Trailing references never start below the initial account size.
    hw_b = max(_dec(state.high_water_balance) or initial, balance)
    hw_e = max(_dec(state.high_water_equity) or initial, equity)
    mode = str(state.max_drawdown_mode or rules.get("max_drawdown_mode") or "").upper()
    reference = {"STATIC_INITIAL_BALANCE": initial, "TRAILING_BALANCE": hw_b}.get(mode, hw_e)
    floor = calculate_max_loss_floor(mode, initial_balance=initial, high_water_balance=hw_b,
                                     high_water_equity=hw_e, drawdown_pct=rules.get("max_drawdown_pct"))
    if (state.high_water_balance, state.high_water_equity, state.max_loss_floor) != (hw_b, hw_e, floor) \
            or state.max_drawdown_reference is None:
        state.max_drawdown_mode = mode
        state.high_water_balance, state.high_water_equity = hw_b, hw_e
        state.max_drawdown_reference, state.max_loss_floor = reference, floor
        state.max_drawdown_reference_at = at


def drawdown_threshold_breach(state: FundedBrokerAccountState, equity: Decimal) -> str | None:
    """Verified equity at/below the daily or max-loss floor (equity already includes floating P&L)."""
    daily_floor, max_floor = daily_floor_of(state), _dec(state.max_loss_floor)
    if max_floor is not None and equity <= max_floor:
        return f"DRAWDOWN_THRESHOLD: verified equity {equity} at or below max-loss floor {max_floor}"
    if daily_floor is not None and equity <= daily_floor:
        return f"DRAWDOWN_THRESHOLD: verified equity {equity} at or below daily-loss floor {daily_floor}"
    return None


def _activation_block(state: FundedBrokerAccountState, equity: Decimal, at: datetime, currency: str | None,
                      now: datetime) -> str | None:
    stale_after = int(getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300)
    if (now - at).total_seconds() > stale_after:
        return "Broker snapshot is stale; a fresh verified snapshot is required"
    if currency and str(currency).upper() != str(state.account_currency or "").upper():
        return f"Broker currency {currency} does not match the funded profile currency {state.account_currency}"
    if state.max_loss_floor is None or state.daily_rule_date is None:
        return "Initial drawdown state is incomplete"
    daily_floor = daily_floor_of(state)
    if equity <= Decimal(str(state.max_loss_floor)):
        return "Verified equity is at or below the maximum-loss floor"
    if daily_floor is not None and equity <= daily_floor:
        return "Verified equity is at or below the daily-loss floor"
    return None


async def record_verified_broker_snapshot(
    db: AsyncSession, *, broker_account_id: Any, balance: Any, equity: Any, snapshot_at: Any,
    currency: str | None = None, source: str = "BROKER_SYNC", now: datetime | None = None,
) -> SnapshotResult:
    """Apply one verified broker balance/equity snapshot to that account's funded state.

    Only the state row of `broker_account_id` is read or written (unique index lookup); accounts
    without funded state return NO_FUNDED_STATE without any write. Snapshots not newer than the
    stored broker_snapshot_at (duplicates from several deployments on one account, or late
    arrivals) are ignored, so they can never move state backwards. Caller commits.
    """
    now = now or datetime.now(timezone.utc)
    state = await _lock_state(db, _uuid(broker_account_id))
    if state is None:
        return SnapshotResult("NO_FUNDED_STATE")
    if state.status == "CLOSED":
        return SnapshotResult("CLOSED", int(state.state_version), state.status)
    bal, eq, at = _dec(balance), _dec(equity), _utc(snapshot_at)
    if bal is None or eq is None or at is None or bal <= 0 or eq < 0 or at > now + MAX_FUTURE_SKEW:
        return SnapshotResult("INVALID", int(state.state_version), state.status,
                              "Broker snapshot lacks a verified balance, equity or valid timestamp")
    if state.broker_snapshot_at is not None and at <= state.broker_snapshot_at:
        return SnapshotResult("STALE", int(state.state_version), state.status)

    from . import funded_account_lifecycle as lifecycle
    previous_day, previous_balance = state.daily_rule_date, _dec(state.last_verified_balance)
    state.last_verified_balance, state.last_verified_equity, state.broker_snapshot_at = bal, eq, at
    if state.phase_started_at is None:
        state.phase_started_at, state.phase_start_balance, state.phase_start_equity = at, bal, eq
    day = rule_date_for(at, state.rule_timezone, state.daily_reset_time)
    rolled = state.daily_rule_date != day
    closed_day = None
    if rolled:  # first verified snapshot of a funded trading day becomes its baseline
        if previous_day is not None and previous_day < day:
            closed_day = lifecycle.close_funded_day(state, previous_day, previous_balance)
        state.daily_rule_date, state.daily_baseline_balance = day, bal
        state.daily_baseline_equity, state.daily_baseline_at = eq, at
    _apply_drawdown_reference(state, bal, eq, at)

    event_type, detail, outcome = "BROKER_SNAPSHOT_VERIFIED", {"source": source, "daily_rollover": rolled}, "UPDATED"
    if state.status == "PENDING_VERIFICATION":
        blocked = _activation_block(state, eq, at, currency, now)
        if blocked is None:
            state.status, event_type, outcome = "ACTIVE", "ACCOUNT_ACTIVATED", "ACTIVATED"
        else:
            detail["activation_blocked_reason"] = blocked
    if closed_day is not None:
        detail["closed_day"] = closed_day
    transition = lifecycle.evaluate_snapshot(state, balance=bal, equity=eq, at=at, rolled=rolled,
                                             daily_floor=daily_floor_of(state))
    if transition.event_type is not None:
        if outcome == "ACTIVATED":
            detail["activated"] = True
        event_type, outcome = transition.event_type, transition.outcome
        detail.update(transition.detail)
        if state.lock_reason and state.status not in ("ACTIVE", "TARGET_PENDING_QUALIFICATION"):
            detail["lock_reason"] = state.lock_reason
    run = None
    if transition.protection_trigger is not None:
        # The lock and the protection run commit together, before any broker request is made.
        # No flush may happen before _emit: exactly one new state_version, with exactly one event.
        from .funded_protection_service import open_protection
        with db.no_autoflush:
            provider = await _provider_code(db, state.broker_account_id)
            state.lock_state_version = int(state.state_version) + 1  # the version _emit creates (row is locked)
            run = await open_protection(db, state, trigger=transition.protection_trigger,
                                        reason=transition.protection_reason,
                                        trigger_state_version=state.lock_state_version, provider_code=provider, now=now)
        detail["protection_id"], detail["protection_status"] = str(run.id), run.status
    await _emit(db, state, event_type, detail)
    if transition.notifications or run is not None:
        from .funded_protection_service import notify, notify_started
        for ntype, severity, title, message in transition.notifications:
            await notify(db, user_id=state.user_id, broker_account_id=state.broker_account_id, ntype=ntype,
                         severity=severity, title=title, message=message,
                         extra={"status": state.status, "event_type": event_type})
        if run is not None:
            await notify_started(db, run)
    return SnapshotResult(outcome, int(state.state_version), state.status, detail.get("activation_blocked_reason"))


async def _provider_code(db: AsyncSession, broker_account_id: Any) -> str | None:
    from ..brokers.factory import get_broker_code
    broker = await db.get(BrokerAccount, broker_account_id)
    try:
        return get_broker_code(broker).upper() if broker is not None else None
    except Exception:
        return None


async def mark_trading_day(db: AsyncSession, state: FundedBrokerAccountState, opened_at: datetime) -> bool:
    """A new broker position was observed (caller holds the state row lock and emits the event)."""
    from .funded_account_lifecycle import note_trading_day
    return note_trading_day(state, rule_date_for(opened_at, state.rule_timezone, state.daily_reset_time))


# --------------------------------------------------------------------------- broker-sync integration

_SCHEMA_CACHE: dict[str, float | bool] = {"ready": False, "checked": 0.0}


async def account_state_schema_ready(db: AsyncSession, *, ttl_seconds: float = 300.0) -> bool:
    """True once the Phase 1A/1B/4 tables exist (they are migrated together); cached so unmigrated databases cost one query per TTL."""
    if _SCHEMA_CACHE["ready"]:
        return True
    if _time.monotonic() - float(_SCHEMA_CACHE["checked"]) < ttl_seconds and _SCHEMA_CACHE["checked"]:
        return False
    row = (await db.execute(text(
        "SELECT to_regclass('funded_broker_account_states') IS NOT NULL "
        "AND to_regclass('funded_account_state_events') IS NOT NULL "
        "AND to_regclass('funded_account_protections') IS NOT NULL"))).scalar()
    _SCHEMA_CACHE.update(ready=bool(row), checked=_time.monotonic())
    return bool(row)


async def record_broker_snapshot_safely(
    db: AsyncSession, *, broker_account_id: Any, info: dict[str, Any] | None, observed_at: datetime,
    source: str,
) -> SnapshotResult:
    """Broker-sync hook. Never raises and never breaks the caller's transaction.

    Runs in a SAVEPOINT of the caller's transaction, so the state change + outbox event commit
    atomically with the caller's own broker-account update, and any failure here rolls back
    only this savepoint.
    """
    info = info if isinstance(info, dict) else {}
    if not info.get("connected"):
        return SnapshotResult("INVALID", reason="Broker account info not connected")
    equity = info.get("equity") if info.get("equity") is not None else info.get("account_equity")
    try:
        if not await account_state_schema_ready(db):
            return SnapshotResult("NO_FUNDED_STATE", reason="Funded account state schema not migrated")
        async with db.begin_nested():
            return await record_verified_broker_snapshot(
                db, broker_account_id=broker_account_id, balance=info.get("balance"), equity=equity,
                snapshot_at=info.get("snapshot_at") or observed_at, currency=info.get("currency"), source=source)
    except Exception as exc:
        logger.warning("FUNDED_ACCOUNT_STATE_SNAPSHOT_FAILED account_suffix=%s error_type=%s",
                       str(broker_account_id)[-4:], type(exc).__name__)
        return SnapshotResult("ERROR", reason=type(exc).__name__)


# --------------------------------------------------------------------------- Phase 4 manual actions / view


async def _owned_locked_state(db: AsyncSession, broker_account_id: Any, user_id: Any) -> FundedBrokerAccountState:
    state = await _lock_state(db, _uuid(broker_account_id))
    if state is None or str(state.user_id) != str(user_id):
        raise FundedAccountStateError("Funded account state not found")
    return state


async def confirm_official_pass_for_account(db: AsyncSession, *, broker_account_id: Any, user_id: Any,
                                            note: str | None = None) -> FundedBrokerAccountState:
    """The user explicitly confirms the FIRM's official pass. Caller commits. Changes nothing else."""
    from .funded_account_lifecycle import LifecycleActionError, confirm_official_pass
    from .funded_protection_service import latest_protection, notify
    state = await _owned_locked_state(db, broker_account_id, user_id)
    run = await latest_protection(db, state.broker_account_id)
    try:
        confirm_official_pass(state, user_id=_uuid(user_id), protection_status=getattr(run, "status", None), note=note)
    except LifecycleActionError as exc:
        raise FundedAccountStateError(str(exc)) from exc
    await _emit(db, state, "OFFICIAL_PASS_CONFIRMED", {"confirmed_by": str(user_id)})
    await notify(db, user_id=state.user_id, broker_account_id=state.broker_account_id, ntype="FUNDED_OFFICIAL_PASS_CONFIRMED",
                 severity="success", title="Official pass confirmed",
                 message="You confirmed the firm's official pass. No phase, profile or broker account was changed. "
                         "Add the next-phase broker account and select its profile and phase manually.")
    return state


async def start_phase_transition_for_account(db: AsyncSession, *, broker_account_id: Any, user_id: Any) -> FundedBrokerAccountState:
    """Record that the user is setting up the next phase. Creates, assigns and enables nothing."""
    from .funded_account_lifecycle import LifecycleActionError, start_phase_transition
    state = await _owned_locked_state(db, broker_account_id, user_id)
    try:
        start_phase_transition(state)
    except LifecycleActionError as exc:
        raise FundedAccountStateError(str(exc)) from exc
    await _emit(db, state, "PHASE_TRANSITION_PENDING", {"requested_by": str(user_id)})
    return state


async def funded_account_status(db: AsyncSession, broker_account_id: Any) -> dict[str, Any] | None:
    """Read-only account lifecycle + protection view for the Funded Live UI (None if not assigned/migrated)."""
    from sqlalchemy import select as _select
    from ...db.models import FundedProtectionAction
    from .funded_account_lifecycle import entries_allowed, qualification_progress, target_rules
    from .funded_protection_service import latest_protection, protection_view
    if broker_account_id is None or not await account_state_schema_ready(db):
        return None
    state = (await db.execute(select(FundedBrokerAccountState)
                              .options(noload(FundedBrokerAccountState.broker_account), noload(FundedBrokerAccountState.profile))
                              .where(FundedBrokerAccountState.broker_account_id == _uuid(broker_account_id)))).unique().scalar_one_or_none()
    if state is None:
        return None
    run = await latest_protection(db, state.broker_account_id)
    actions = [] if run is None else list((await db.execute(
        _select(FundedProtectionAction).where(FundedProtectionAction.protection_id == run.id)
        .order_by(FundedProtectionAction.created_at))).scalars().all())
    snap = build_state_snapshot(state)
    t = target_rules(state)
    profile_snap = dict((state.profile_snapshot or {}).get("profile") or {})
    return {
        "assignment": {"profile_id": str(state.profile_id), "profile_name": profile_snap.get("name"),
                       "profile_version": _snapshot_version(state.profile_snapshot), "phase_number": int(state.phase_number),
                       "source_template_id": profile_snap.get("source_template_id"),
                       "source_template_version": profile_snap.get("source_template_version"),
                       "frozen_at": _iso(state.snapshot_taken_at)},
        "status": state.status, "entries_allowed": entries_allowed(state.status), "lock_reason": state.lock_reason,
        "locked_at": _iso(state.locked_at), "state_version": int(state.state_version),
        "initial_account_size": _money(state.initial_account_size),
        "daily": snap["daily"], "max_drawdown": snap["max_drawdown"], "verified": snap["verified"],
        "lifecycle": snap["lifecycle"],
        "breach": None if state.status != "BREACHED" else {
            "rule": state.breach_rule, "reason": state.breach_reason, "threshold": _money(state.breach_threshold),
            "measured_value": _money(state.breach_measured_value), "metric": state.breach_metric,
            "at": _iso(state.breached_at)},
        "target": {"required": t["required"], "evaluable": t["evaluable"], "metric": t["metric"],
                   "value": _money(t["value"]), "issue": t["issue"],
                   "progress_pct": _iso(state.target_progress_pct), "reached_at": _iso(state.target_reached_at)},
        "qualification": qualification_progress(state),
        "official_pass": {"confirmed_at": _iso(state.official_pass_confirmed_at), "note": state.official_pass_note,
                          "phase_transition_pending_at": _iso(state.phase_transition_pending_at)},
        "can_confirm_official_pass": state.status in ("PASS_READY", "TARGET_REACHED") and getattr(run, "status", None) == "VERIFIED_FLAT",
        "can_start_phase_transition": state.status == "OFFICIALLY_CONFIRMED_PASS",
        "protection": protection_view(run, actions),
    }



# --------------------------------------------------------------------------- Phase 5: deployment wiring


INACTIVE_DEPLOYMENT_STATUSES = ("ARCHIVED", "DELETED")


async def standard_users_of_account(db: AsyncSession, broker_account_id: Any, *, exclude_deployment_id: Any = None) -> list[str]:
    """STANDARD deployments trading this account directly or as a Standard copy target."""
    from sqlalchemy import and_, or_
    from ...db.models import StrategyDeployment as SD
    account = _uuid(broker_account_id)
    cond = [SD.status.notin_(INACTIVE_DEPLOYMENT_STATUSES),
            func_upper(SD.account_policy_type) != "FUNDED",
            or_(SD.broker_account_id == account,
                and_(SD.copy_trading_enabled.is_(True), SD.copy_broker_account_ids.contains([str(account)])))]
    if exclude_deployment_id is not None:
        cond.append(SD.id != _uuid(exclude_deployment_id))
    rows = (await db.execute(select(SD.id).where(*cond))).scalars().all()
    return [str(r) for r in rows]


def func_upper(column):
    from sqlalchemy import func
    return func.upper(func.coalesce(column, "STANDARD"))


async def funded_policy_blocks_account(db: AsyncSession, broker_account_id: Any) -> str | None:
    """Narrow cross-policy check: a broker account assigned to a funded policy is FUNDED-only."""
    if broker_account_id is None or not await account_state_schema_ready(db):
        return None
    status = (await db.execute(select(FundedBrokerAccountState.status).where(
        FundedBrokerAccountState.broker_account_id == _uuid(broker_account_id)))).scalar_one_or_none()
    if status is None:
        return None
    return (f"Broker account is assigned to a funded account policy (status {status}); "
            "STANDARD deployments and Standard copy trading cannot trade it")


def _seed_existing_in_progress(state: FundedBrokerAccountState, init_cfg: dict, now: datetime) -> dict:
    """Provider-supplied in-progress values only; nothing is reconstructed or guessed."""
    seeded: dict[str, Any] = {}
    start_b, start_e = _dec(init_cfg.get("today_start_balance")), _dec(init_cfg.get("today_start_equity"))
    if start_b is None or start_e is None or start_b <= 0 or start_e <= 0:
        raise FundedAccountStateError("EXISTING_IN_PROGRESS requires today_start_balance and today_start_equity")
    state.daily_rule_date = rule_date_for(now, state.rule_timezone, state.daily_reset_time)
    derived_day = ((init_cfg.get("auto_derivation") or {}).get("rule_date"))
    if derived_day and derived_day != state.daily_rule_date.isoformat():
        raise FundedAccountStateError(f"In-progress state was derived for funded day {derived_day}, but the current funded day "
                                      f"is {state.daily_rule_date.isoformat()}; sync the broker and validate again")
    state.daily_baseline_balance, state.daily_baseline_equity, state.daily_baseline_at = start_b, start_e, now
    seeded["daily_baseline"] = {"rule_date": state.daily_rule_date.isoformat(), "balance": _money(start_b), "equity": _money(start_e)}
    mode = str(state.max_drawdown_mode or "").upper()
    for key, column, needed in (("existing_high_water_balance", "high_water_balance", mode in ("TRAILING_BALANCE", "HIGH_WATER_MARK")),
                                ("existing_high_water_equity", "high_water_equity", mode in ("TRAILING_EQUITY", "HIGH_WATER_MARK"))):
        value = _dec(init_cfg.get(key))
        if value is None:
            if needed:
                raise FundedAccountStateError(f"{key} is required for the {mode} maximum-drawdown rule")
            continue
        setattr(state, column, value)
        seeded[column] = _money(value)
    for key, column in (("completed_trading_days", "trading_days"), ("completed_qualifying_days", "qualifying_days")):
        if init_cfg.get(key) not in (None, ""):
            setattr(state, column, max(0, int(init_cfg.get(key))))
            seeded[column] = getattr(state, column)
    if init_cfg.get("today_traded") is True:
        # Broker history shows a position already opened on the current funded day: count that day
        # once, exactly as note_trading_day would; its qualification is decided at the day rollover.
        from .funded_account_lifecycle import qualification_rules
        state.last_trading_day = state.daily_rule_date
        state.trading_days = int(state.trading_days or 0) + 1
        if qualification_rules(state)["mode"] != "MIN_PROFIT_DAY":
            state.qualifying_days = state.trading_days
        seeded.update(last_trading_day=state.daily_rule_date.isoformat(), trading_days=state.trading_days,
                      qualifying_days=state.qualifying_days)
    if init_cfg.get("auto_derivation"):
        seeded["source"] = (init_cfg["auto_derivation"] or {}).get("source")
    return seeded


async def ensure_account_state_for_deployment(db: AsyncSession, deployment, *, now: datetime | None = None) -> FundedBrokerAccountState | None:
    """One account state per funded broker account, frozen to the deployment's validated profile/phase.

    * no state yet: assign (and, for EXISTING_IN_PROGRESS, seed only the provider-supplied baselines);
    * same profile/phase: reuse as-is (an ACTIVE account's frozen rules are never touched);
    * different profile/phase: rejected, unless the state is still PENDING_VERIFICATION and no other
      funded deployment uses the account (re-assignment before verification).
    Also rejects accounts that STANDARD deployments trade. Caller commits. None if not migrated.
    """
    if str(getattr(deployment, "account_policy_type", "") or "").upper() != "FUNDED" or not deployment.broker_account_id:
        return None
    if not await account_state_schema_ready(db):
        return None
    now = now or datetime.now(timezone.utc)
    account, phase = _uuid(deployment.broker_account_id), int(getattr(deployment, "funded_phase_number", None) or 1)
    standard = await standard_users_of_account(db, account, exclude_deployment_id=deployment.id)
    if standard:
        raise FundedAccountStateError("This broker account is used by STANDARD deployments or Standard copy trading; "
                                      "a funded account must be dedicated to funded deployments")
    state = await _lock_state(db, account)
    if state is not None:
        if state.user_id != _uuid(deployment.user_id):
            raise FundedAccountStateError("Broker account not found")
        same_version = _snapshot_version(state.profile_snapshot) == _snapshot_version(getattr(deployment, "funded_profile_snapshot", None))
        if (state.status != "CLOSED" and str(state.profile_id) == str(deployment.funded_profile_id)
                and int(state.phase_number) == phase and same_version):
            return state   # shared: every funded deployment on the account uses this one state and budget
        from ...db.models import StrategyDeployment as SD
        wanted = (str(deployment.funded_profile_id), phase, _snapshot_version(getattr(deployment, "funded_profile_snapshot", None)))
        rows = (await db.execute(select(SD.funded_profile_id, SD.funded_phase_number, SD.funded_profile_snapshot).where(
            SD.broker_account_id == account, SD.id != deployment.id, func_upper(SD.account_policy_type) == "FUNDED",
            SD.status.notin_(INACTIVE_DEPLOYMENT_STATUSES)))).all()
        # Only deployments bound to a DIFFERENT profile/phase/version conflict; ones already on the
        # wanted assignment will share the re-assigned state.
        others = [r for r in rows if (str(r[0]), int(r[1] or 1), _snapshot_version(r[2])) != wanted]
        if state.status not in ("PENDING_VERIFICATION", "CLOSED") or others:
            raise FundedAccountStateError(
                f"Conflicting funded assignment: this broker account is already assigned to profile {state.profile_id} "
                f"version {_snapshot_version(state.profile_snapshot)} phase {state.phase_number} (status {state.status}); "
                "every funded deployment on one account must use the same profile, version and phase. "
                "To use a different profile, release the assignment once the account is flat and unused.")
    state = await assign_funded_profile(db, broker_account_id=account, user_id=deployment.user_id,
                                        profile_id=deployment.funded_profile_id, phase_number=phase,
                                        profile_snapshot=getattr(deployment, "funded_profile_snapshot", None) or None)
    if str(getattr(deployment, "funded_attach_mode", "") or "").upper() == "EXISTING_IN_PROGRESS" \
            and state.status == "PENDING_VERIFICATION" and state.broker_snapshot_at is None:
        seeded = _seed_existing_in_progress(state, dict(getattr(deployment, "funded_initialization_json", None) or {}), now)
        await _emit(db, state, "ACCOUNT_IN_PROGRESS_SEEDED", seeded)
    return state


# --------------------------------------------------------------------------- assignment release

# Runtime/progress columns a reopened (previously released) assignment starts without. The values
# of the released assignment are preserved in its ACCOUNT_RELEASED event payload.
_RUNTIME_RESET: dict[str, Any] = {
    "lock_reason": None, "locked_at": None, "last_verified_balance": None, "last_verified_equity": None,
    "broker_snapshot_at": None, "phase_started_at": None, "phase_start_balance": None, "phase_start_equity": None,
    "daily_rule_date": None, "daily_baseline_balance": None, "daily_baseline_equity": None, "daily_baseline_at": None,
    "max_drawdown_reference": None, "high_water_balance": None, "high_water_equity": None, "max_loss_floor": None,
    "max_drawdown_reference_at": None, "target_reached_at": None, "passed_at": None, "breached_at": None,
    "breach_rule": None, "breach_reason": None, "payout_eligible_at": None, "closed_at": None,
    "breach_threshold": None, "breach_measured_value": None, "breach_metric": None, "lock_state_version": None,
    "day_paused_at": None, "day_paused_rule_date": None, "target_metric": None, "target_value": None,
    "target_progress_pct": None, "trading_days": 0, "qualifying_days": 0, "last_trading_day": None,
    "pass_ready_at": None, "official_pass_confirmed_at": None, "official_pass_confirmed_by": None,
    "official_pass_note": None, "phase_transition_pending_at": None, "protection_status": None,
    "exposure_synced_at": None, "exposure_complete": False, "exposure_incomplete_reason": None,
    "reserved_risk": Decimal("0"), "open_exposure_risk": Decimal("0"), "unknown_exposure_count": 0,
}
_TERMINAL_LOCAL_ORDER_STATUSES = ("FILLED", "CANCELLED", "CANCELED", "REJECTED", "EXPIRED", "CLOSED", "FAILED", "ERROR")


def _reset_runtime_progress(state: FundedBrokerAccountState) -> None:
    for key, value in _RUNTIME_RESET.items():
        setattr(state, key, value)
    state.qualification_json = {}


async def assignment_release_blockers(db: AsyncSession, state: FundedBrokerAccountState, *,
                                     deployments_except: tuple[Any, int] | None = None) -> list[str]:
    """Why this account's funded assignment cannot be released/re-assigned now ([] = it can).

    Requires a flat, unused account: no non-archived deployment trading it or copying to it,
    no active reservation, no open exposure, no open protection, no open local position or
    working order, zero held/open/unknown risk and no open position in the latest broker snapshot.
    deployments_except=(profile_id, phase): for re-assignment, FUNDED deployments already bound to
    exactly that new profile/phase do not block (they are the ones being assigned).
    """
    from sqlalchemy import and_, func, or_
    from ...db.models import FundedAccountExposure, FundedRiskReservation, LiveOrder, LivePosition
    from ...db.models import StrategyDeployment as SD
    from ...db.models.funded_protection import OPEN_PROTECTION_STATUSES, FundedAccountProtection
    from ...db.models.funded_risk import ACTIVE_RESERVATION_STATUSES
    account = state.broker_account_id
    blockers: list[str] = []

    async def count(stmt) -> int:
        return int((await db.execute(stmt)).scalar() or 0)

    dep_cond = [SD.status.notin_(INACTIVE_DEPLOYMENT_STATUSES),
                or_(SD.broker_account_id == account,
                    and_(SD.copy_trading_enabled.is_(True), SD.copy_broker_account_ids.contains([str(account)])))]
    if deployments_except is not None:
        profile_id, phase = deployments_except
        dep_cond.append(~and_(SD.broker_account_id == account, func_upper(SD.account_policy_type) == "FUNDED",
                              SD.funded_profile_id == _uuid(profile_id),
                              func.coalesce(SD.funded_phase_number, 1) == int(phase)))
    deployments = await count(select(func.count(SD.id)).where(*dep_cond))
    if deployments:
        blockers.append(f"{deployments} deployment(s) still use this account")
    reservations = await count(select(func.count(FundedRiskReservation.id)).where(
        FundedRiskReservation.account_state_id == state.id, FundedRiskReservation.status.in_(ACTIVE_RESERVATION_STATUSES)))
    if reservations:
        blockers.append(f"{reservations} active risk reservation(s)")
    exposures = await count(select(func.count(FundedAccountExposure.id)).where(
        FundedAccountExposure.account_state_id == state.id, FundedAccountExposure.status == "OPEN"))
    if exposures:
        blockers.append(f"{exposures} open exposure(s)")
    protections = await count(select(func.count(FundedAccountProtection.id)).where(
        FundedAccountProtection.broker_account_id == account, FundedAccountProtection.status.in_(OPEN_PROTECTION_STATUSES)))
    if protections:
        blockers.append(f"{protections} open protection run(s)")
    positions = await count(select(func.count(LivePosition.id)).where(
        LivePosition.broker_account_id == account, func.upper(LivePosition.status) == "OPEN"))
    if positions:
        blockers.append(f"{positions} open position(s)")
    orders = await count(select(func.count(LiveOrder.id)).where(
        LiveOrder.broker_account_id == account, func.upper(LiveOrder.status).notin_(_TERMINAL_LOCAL_ORDER_STATUSES)))
    if orders:
        blockers.append(f"{orders} working order(s)")
    if _dec(state.reserved_risk) or _dec(state.open_exposure_risk) or int(state.unknown_exposure_count or 0):
        blockers.append("account still holds reserved, open or unknown risk")
    meta = (await db.execute(select(BrokerAccount.metadata_json).where(BrokerAccount.id == account))).scalar_one_or_none() or {}
    snap = meta.get("account_snapshot") if isinstance(meta, dict) else None
    try:
        broker_positions = int((snap or {}).get("positions_count") or 0)
    except (TypeError, ValueError):
        broker_positions = 1   # unreadable snapshot: do not assume flat
    if broker_positions:
        blockers.append(f"broker snapshot reports {broker_positions} open position(s)")
    return blockers


async def release_funded_assignment(db: AsyncSession, *, broker_account_id: Any, user_id: Any, reason: str,
                                    released_by: Any = None, now: datetime | None = None) -> FundedBrokerAccountState:
    """Explicitly release a flat, unused account's funded assignment (status CLOSED).

    Nothing is deleted: the state row and every funded_account_state_events row stay, and the
    ACCOUNT_RELEASED event records the full prior state (profile, phase, progress). A released
    account blocks entries (CLOSED is not entry-allowed) until a new funded deployment re-assigns
    it, which starts a fresh PENDING_VERIFICATION assignment that must be broker-verified again.
    Caller commits.
    """
    now = now or datetime.now(timezone.utc)
    reason = str(reason or "").strip()[:500]
    if not reason:
        raise FundedAccountStateError("A release reason is required")
    try:
        account, user = _uuid(broker_account_id), _uuid(user_id)
    except (TypeError, ValueError) as exc:
        raise FundedAccountStateError("Broker account not found") from exc
    state = await _lock_state(db, account)
    if state is None or state.user_id != user:
        raise FundedAccountStateError("Broker account not found")
    if state.status == "CLOSED":
        raise FundedAccountStateError("Funded assignment is already released")
    blockers = await assignment_release_blockers(db, state)
    if blockers:
        raise FundedAccountStateError("Funded assignment cannot be released: " + "; ".join(blockers))
    previous_status = state.status
    state.status, state.closed_at = "CLOSED", now
    await _emit(db, state, "ACCOUNT_RELEASED", {
        "reason": reason, "released_by": str(released_by) if released_by else None,
        "previous_status": previous_status, "profile_id": str(state.profile_id),
        "profile_version": _snapshot_version(state.profile_snapshot), "phase_number": int(state.phase_number)})
    return state



# --------------------------------------------------------------------------- Phase 6: explicit profile-version apply


def _snapshot_version(snapshot: dict | None) -> int:
    from ..funded_backtest.v1_rules import snapshot_version
    return snapshot_version(snapshot)


# Only an account that has not been verified yet may adopt a new version: once verified, the assigned
# rules are immutable (FundedBrokerAccountState._reject_frozen_rule_changes, Phase 1 invariant).
APPLY_VERSION_STATUSES = ("PENDING_VERIFICATION",)


async def apply_profile_version(db: AsyncSession, deployment, *, user_id: Any, now: datetime | None = None) -> dict[str, Any]:
    """Explicit user action: move every funded deployment on this account (and the account state)
    to the profile's CURRENT version. Never automatic; caller commits.

    Requires: same profile and phase, current version complete for that phase, no funded deployment on
    the account RUNNING, no reserved/open/unknown exposure, and an account that is still
    PENDING_VERIFICATION: verified rules are immutable (Phase 1 invariant), so an ACTIVE/locked account
    keeps its frozen version. The account stays PENDING_VERIFICATION, so entries stay blocked until a
    fresh verified broker snapshot validates it against the new rules (Start / Refresh).
    """
    from ...db.models import StrategyDeployment as SD
    from ..funded_backtest.snapshots import build_profile_snapshot
    from ..funded_backtest.v1_rules import profile_dict_from_snapshot, profile_rule_validation
    now = now or datetime.now(timezone.utc)
    if str(getattr(deployment, "account_policy_type", "") or "").upper() != "FUNDED" or not deployment.broker_account_id:
        raise FundedAccountStateError("Only FUNDED deployments with a broker account have a profile assignment")
    if _uuid(deployment.user_id) != _uuid(user_id):
        raise FundedAccountStateError("Deployment not found")
    try:
        profile, phases, tiers = await validate_funded_profile_for_user(db, deployment.funded_profile_id, deployment.user_id)
    except ValueError as exc:
        raise FundedAccountStateError(str(exc)) from exc
    snapshot = build_profile_snapshot(profile, phases, tiers)
    old_version, new_version = _snapshot_version(deployment.funded_profile_snapshot), _snapshot_version(snapshot)
    if new_version == old_version:
        raise FundedAccountStateError(f"Deployment already uses profile version {new_version}")
    phase = int(deployment.funded_phase_number or 1)
    prof, phase_rows = profile_dict_from_snapshot(snapshot)
    is_instant = str(prof.get("challenge_type") or "").upper() == "INSTANT"
    validation = profile_rule_validation(prof, phase_rows, None if is_instant else phase)
    if validation["status"] != "COMPLETE":
        raise FundedAccountStateError("RULES_INCOMPLETE: " + "; ".join(f"{i['field']}: {i['message']}" for i in validation["issues"]))
    account = _uuid(deployment.broker_account_id)
    deployments = (await db.execute(select(SD).where(
        SD.broker_account_id == account, func_upper(SD.account_policy_type) == "FUNDED",
        SD.status.notin_(INACTIVE_DEPLOYMENT_STATUSES)
    ).with_for_update(of=SD))).scalars().all()   # OF: eager LEFT JOINs cannot be row-locked
    for row in deployments:
        if str(row.funded_profile_id) != str(deployment.funded_profile_id) or int(row.funded_phase_number or 1) != phase:
            raise FundedAccountStateError(f"Deployment {row.id} on this account uses a different profile/phase")
        if str(row.status or "").upper() == "RUNNING":
            raise FundedAccountStateError("Stop every funded deployment on this broker account before applying a new profile version")
    state = await _lock_state(db, account)
    if state is None:
        raise FundedAccountStateError("Funded broker-account state is not initialized; refresh or start the deployment before applying a profile version")
    if state is not None:
        if state.status not in APPLY_VERSION_STATUSES:
            raise FundedAccountStateError(
                f"Funded account is {state.status}; its verified rules are immutable. A new profile version can only be "
                "applied before the account is verified - use a new funded account for the new version.")
        if _dec(state.reserved_risk) or _dec(state.open_exposure_risk) or int(state.unknown_exposure_count or 0):
            raise FundedAccountStateError("Close open positions and resolve pending orders before applying a new profile version")
        rules = _phase_rules(snapshot, phase)
        _validate_drawdown_rules(rules)
        rules_cfg = prof.get("rules_json") or {}
        incoming = {"rule_timezone": str(rules_cfg.get("rule_timezone") or "UTC"),
                    "daily_reset_time": str(rules_cfg.get("daily_reset_time") or "00:00")[:5],
                    "initial_account_size": Decimal(str(profile.account_size)),
                    "account_currency": str(profile.account_currency or "USD"),
                    "max_drawdown_mode": str(rules["max_drawdown_mode"]).upper()}
        state.profile_snapshot, state.phase_rules_snapshot = snapshot, rules
        state.risk_plan_snapshot = list(snapshot.get("risk_tiers") or [])
        state.rule_engine_version, state.snapshot_taken_at = str(snapshot.get("rule_engine_version")), now
        for key, value in incoming.items():
            setattr(state, key, value)
        state.max_drawdown_reference = None   # recomputed from the new rules on the next verified snapshot
        previous_status = state.status
        state.status = "PENDING_VERIFICATION"
        await _emit(db, state, "PROFILE_VERSION_APPLIED",
                    {"from_version": old_version, "to_version": new_version, "previous_status": previous_status})
    for row in deployments:
        row.funded_profile_snapshot = snapshot
        row.funded_risk_plan_snapshot = list(snapshot.get("risk_tiers") or [])
    await db.flush()
    return {"from_version": old_version, "to_version": new_version, "deployments": [str(r.id) for r in deployments],
            "account_status": state.status if state is not None else None,
            "revalidation_required": True}

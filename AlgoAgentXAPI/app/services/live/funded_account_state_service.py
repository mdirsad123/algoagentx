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
from ..funded_backtest.rule_engine import calculate_max_loss_floor
from ..funded_backtest.snapshots import build_profile_snapshot
from .funded_daily_rule import HIGHER_OF_BALANCE_EQUITY, daily_clock, daily_mode, daily_reference, live_daily_floor
from .funded_guard_service import validate_funded_profile_for_user
from .funded_open_charges import LEDGER_KEY, TOLERANCE, base_of, explained
from .funded_open_charges import ledger as open_charges_ledger, store as store_open_charges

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
    return live_daily_floor(
        daily_mode_of(state), initial_balance=state.initial_account_size,
        start_balance=state.daily_baseline_balance, start_equity=state.daily_baseline_equity,
        drawdown_pct=rules.get("daily_drawdown_pct"))


def daily_mode_of(state: FundedBrokerAccountState) -> str:
    return daily_mode(getattr(state, "profile_snapshot", None), (state.phase_rules_snapshot or {}).get("daily_drawdown_mode"))


def daily_reference_of(state: FundedBrokerAccountState) -> Decimal | None:
    """The fixed reference of the current funded day, for rules that use one."""
    if state.daily_rule_date is None or daily_mode_of(state) != HIGHER_OF_BALANCE_EQUITY:
        return None
    return daily_reference(state.daily_baseline_balance, state.daily_baseline_equity)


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
            "drawdown_mode": daily_mode_of(state) or None,
            "drawdown_pct": _iso(rules.get("daily_drawdown_pct")),
            "reference": _money(daily_reference_of(state)),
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
    tz_name, reset_text = daily_clock(snapshot)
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
            # Open risk belongs to the account, not to the assignment: it stays counted.
            risk = {k: getattr(state, k) for k in ("reserved_risk", "open_exposure_risk", "unknown_exposure_count")}
            _reset_runtime_progress(state)
            for key, value in risk.items():
                setattr(state, key, value)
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


def _days_derived(initialization: dict[str, Any]) -> bool:
    """The derivation verified both day counts (otherwise they are reported UNVERIFIED)."""
    fields = (initialization.get("auto_derivation") or {}).get("fields") or {}
    return all(str((fields.get(key) or {}).get("status") or "").upper() == "VERIFIED"
               for key in ("completed_trading_days", "completed_qualifying_days"))


def _verified_initialization(initialization: dict[str, Any] | None, state: FundedBrokerAccountState,
                             current_rule_date: date) -> bool:
    """Accept only server-derived, complete broker-history reconciliation for this rule date."""
    if not isinstance(initialization, dict):
        return False
    derivation = initialization.get("auto_derivation")
    if not isinstance(derivation, dict):
        return False
    reconciliation = derivation.get("reconciliation")
    if not isinstance(reconciliation, dict) or not reconciliation.get("reconciled") or not reconciliation.get("history_complete"):
        return False
    if str(derivation.get("rule_date") or "") != current_rule_date.isoformat():
        return False
    fields = derivation.get("fields")
    if not isinstance(fields, dict):
        return False
    daily_mode = str((state.phase_rules_snapshot or {}).get("daily_drawdown_mode") or "").upper()
    # Trading/qualifying days are reporting: unavailable days activate as UNVERIFIED, never as zero-verified.
    required = ["today_start_balance"]
    if daily_mode != "START_OF_DAY_BALANCE":
        required.append("today_start_equity")
    if any(str((fields.get(key) or {}).get("status") or "").upper() != "VERIFIED" for key in required):
        return False
    if daily_mode == "START_OF_DAY_BALANCE" and str((fields.get("today_start_equity") or {}).get("status") or "").upper() not in {"VERIFIED", "NOT_REQUIRED"}:
        return False
    source = str(derivation.get("source") or "")
    if source != "TRADELOCKER_BROKER_HISTORY":
        return False
    for key in ("traded_rule_dates", "qualifying_rule_dates") if _days_derived(initialization) else ():
        raw_dates = initialization.get(key)
        if not isinstance(raw_dates, list):
            return False
        try:
            parsed = [date.fromisoformat(str(item)) for item in raw_dates]
        except (TypeError, ValueError):
            return False
        if parsed != sorted(set(parsed)) or any(item > current_rule_date for item in parsed):
            return False
    if _days_derived(initialization):
        traded_dates = [date.fromisoformat(str(item)) for item in initialization["traded_rule_dates"]]
        qualifying_dates = [date.fromisoformat(str(item)) for item in initialization["qualifying_rule_dates"]]
        if sum(1 for item in traded_dates if item < current_rule_date) != int(initialization.get("completed_trading_days", -1)):
            return False
        if len(qualifying_dates) != int(initialization.get("completed_qualifying_days", -1)):
            return False
        if bool(initialization.get("today_traded")) != (current_rule_date in traded_dates):
            return False
    rules = state.phase_rules_snapshot or {}
    mode = str(state.max_drawdown_mode or rules.get("max_drawdown_mode") or "").upper()
    if mode in {"TRAILING_BALANCE", "HIGH_WATER_MARK"} and str((fields.get("existing_high_water_balance") or {}).get("status") or "").upper() != "VERIFIED":
        return False
    if mode in {"TRAILING_EQUITY", "HIGH_WATER_MARK"} and str((fields.get("existing_high_water_equity") or {}).get("status") or "").upper() != "VERIFIED":
        return False
    return True


async def record_verified_broker_snapshot(
    db: AsyncSession, *, broker_account_id: Any, balance: Any, equity: Any, snapshot_at: Any,
    currency: str | None = None, source: str = "BROKER_SYNC", now: datetime | None = None,
    initialization: dict[str, Any] | None = None, balance_delta_verified: bool = False,
    expected_prior_snapshot_at: Any = None, traded_rule_dates: list[str] | None = None,
    closed_trades: list[dict[str, Any]] | None = None, open_charges: dict[str, Any] | None = None,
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
    if expected_prior_snapshot_at is not None:
        expected_prior = _utc(expected_prior_snapshot_at)
        if expected_prior is None or _utc(state.broker_snapshot_at) != expected_prior:
            return SnapshotResult("STALE", int(state.state_version), state.status,
                                  "Funded account snapshot changed while broker history was being reconciled; retry required")
    bal, eq, at = _dec(balance), _dec(equity), _utc(snapshot_at)
    if bal is None or eq is None or at is None or bal <= 0 or eq < 0 or at > now + MAX_FUTURE_SKEW:
        return SnapshotResult("INVALID", int(state.state_version), state.status,
                              "Broker snapshot lacks a verified balance, equity or valid timestamp")
    if state.broker_snapshot_at is not None and at <= state.broker_snapshot_at:
        return SnapshotResult("STALE", int(state.state_version), state.status)

    from . import funded_account_lifecycle as lifecycle
    day = rule_date_for(now, state.rule_timezone, state.daily_reset_time)

    if currency and str(currency).upper() != str(state.account_currency or "").upper():
        return SnapshotResult("INVALID", int(state.state_version), state.status,
                              f"Broker currency {currency} does not match funded profile currency {state.account_currency}")

    # A live balance/equity snapshot alone does not establish an account's daily
    # baseline, high-water mark, completed days or phase history. Keep new
    # assignments pending until the initialization worker supplies a complete,
    # history-reconciled payload generated by funded_in_progress_state.
    if state.status == "PENDING_VERIFICATION":
        if not _verified_initialization(initialization, state, day):
            return SnapshotResult("PENDING_VERIFICATION", int(state.state_version), state.status,
                                  "Complete broker history reconciliation is required before funded trading can be enabled")
        init_values = dict(initialization or {})
        try:
            start_balance = _dec(init_values.get("today_start_balance"))
            start_equity = _dec(init_values.get("today_start_equity"))
            high_balance = _dec(init_values.get("existing_high_water_balance"))
            high_equity = _dec(init_values.get("existing_high_water_equity"))
            days_derived = _days_derived(init_values)
            trading_days = int(init_values.get("completed_trading_days")) if days_derived else 0
            qualifying_days = int(init_values.get("completed_qualifying_days")) if days_derived else 0
        except (TypeError, ValueError):
            return SnapshotResult("INVALID", int(state.state_version), state.status,
                                  "Verified initialization contains invalid financial or trading-day values")
        daily_mode = str((state.phase_rules_snapshot or {}).get("daily_drawdown_mode") or "").upper()
        needs_start_equity = daily_mode != "START_OF_DAY_BALANCE"
        if start_balance is None or start_balance <= 0 or (needs_start_equity and (start_equity is None or start_equity <= 0)):
            return SnapshotResult("INVALID", int(state.state_version), state.status,
                                  "Verified initialization is missing a required positive daily starting baseline")
        if trading_days < 0 or qualifying_days < 0:
            return SnapshotResult("INVALID", int(state.state_version), state.status,
                                  "Verified initialization has negative completed-day counters")
        rules = state.phase_rules_snapshot or {}
        max_mode = str(state.max_drawdown_mode or rules.get("max_drawdown_mode") or "").upper()
        if max_mode in {"TRAILING_BALANCE", "HIGH_WATER_MARK"} and (high_balance is None or high_balance < bal):
            return SnapshotResult("INVALID", int(state.state_version), state.status,
                                  "Verified initialization lacks a valid historical high-water balance")
        if max_mode in {"TRAILING_EQUITY", "HIGH_WATER_MARK"} and (high_equity is None or high_equity < eq):
            return SnapshotResult("INVALID", int(state.state_version), state.status,
                                  "Verified initialization lacks a valid historical high-water equity")
        state.daily_rule_date = day
        init_window_start = _utc(((init_values.get("auto_derivation") or {}).get("window_start")))
        state.daily_baseline_balance, state.daily_baseline_equity = start_balance, start_equity
        state.daily_baseline_at = init_window_start or at
        state.trading_days, state.qualifying_days = trading_days, qualifying_days
        tracked_trades = sorted(set(str(x) for x in (init_values.get("traded_rule_dates") or []) if x))
        tracked_qualifying = sorted(set(str(x) for x in (init_values.get("qualifying_rule_dates") or []) if x))
        state.qualification_json = {
            **(state.qualification_json or {}),
            "traded_rule_dates": tracked_trades,
            "qualifying_rule_dates": tracked_qualifying,
            "history_verified": days_derived,
            "history_verified_at": at.isoformat() if days_derived else None,
            "history_verification_source": str(source),
            **({"closed_trade_days": init_values["closed_trade_days"]} if init_values.get("closed_trade_days") else {}),
            **({LEDGER_KEY: init_values[LEDGER_KEY]} if init_values.get(LEDGER_KEY) else {}),
        }
        if tracked_trades:
            state.last_trading_day = date.fromisoformat(tracked_trades[-1])
        if bool(init_values.get("today_traded")):
            from .funded_account_lifecycle import qualification_rules
            state.last_trading_day = day
            state.trading_days += 1
            if qualification_rules(state)["mode"] != "MIN_PROFIT_DAY":
                state.qualifying_days = state.trading_days
                qualification = dict(state.qualification_json or {})
                dates = set(str(x) for x in (qualification.get("qualifying_rule_dates") or []) if x)
                dates.add(day.isoformat())
                qualification["qualifying_rule_dates"] = sorted(dates)
                state.qualification_json = qualification
        if state.phase_started_at is None:
            state.phase_started_at, state.phase_start_balance, state.phase_start_equity = at, state.initial_account_size, state.initial_account_size
        if high_balance is not None:
            state.high_water_balance = high_balance
        if high_equity is not None:
            state.high_water_equity = high_equity
        state.last_verified_balance, state.last_verified_equity, state.broker_snapshot_at = bal, eq, at
        _apply_drawdown_reference(state, bal, eq, at)
        blocked = _activation_block(state, eq, at, currency, now)
        if blocked is not None:
            return SnapshotResult("PENDING_VERIFICATION", int(state.state_version), state.status, blocked)
        state.status = "ACTIVE"
        transition = lifecycle.evaluate_snapshot(state, balance=bal, equity=eq, at=at, rolled=False,
                                                 daily_floor=daily_floor_of(state))
        event_type, detail, outcome = "ACCOUNT_ACTIVATED", {
            "source": source, "history_reconciled": True, "rule_date": day.isoformat(),
            "daily_baseline_balance": _money(start_balance), "daily_baseline_equity": _money(start_equity),
        }, "ACTIVATED"
    else:
        # Do not invent a new daily baseline from the first snapshot after worker
        # downtime. A separate historical reconciliation must establish it. Until
        # then the reservation guard sees a rule-date mismatch and blocks entries.
        if state.daily_rule_date != day:
            return SnapshotResult("SYNC_PENDING", int(state.state_version), state.status,
                                  f"Daily baseline for funded rule date {day.isoformat()} requires broker-history reconciliation")
        if currency and str(currency).upper() != str(state.account_currency or "").upper():
            return SnapshotResult("INVALID", int(state.state_version), state.status,
                                  f"Broker currency {currency} does not match funded profile currency {state.account_currency}")
        prior_balance = _dec(state.last_verified_balance)
        balance_changed = prior_balance is not None and bal != prior_balance
        if balance_changed and not balance_delta_verified:
            return SnapshotResult("SYNC_PENDING", int(state.state_version), state.status,
                                  "Broker balance changed; complete delta trade-history reconciliation is required")
        financial_changed = (balance_changed or eq != _dec(state.last_verified_equity))
        if balance_delta_verified:
            qualification = dict(state.qualification_json or {})
            _clear_sync_pending(qualification)
            store_open_charges(qualification, open_charges)
            state.qualification_json = qualification
            from .funded_trading_days import merge_closed_trades
            if closed_trades is not None:
                merge_closed_trades(state, closed_trades, current_day=day, now=now, source=source)
                qualification = dict(state.qualification_json or {})
            known_traded = set(str(x) for x in (qualification.get("traded_rule_dates") or []) if x)
            from .funded_account_lifecycle import note_trading_day
            for raw_day in sorted(set(str(x) for x in (traded_rule_dates or []) if x)):
                trade_day = date.fromisoformat(raw_day)
                if trade_day == day and raw_day not in known_traded:
                    note_trading_day(state, trade_day)
                    known_traded.add(raw_day)
                # An earlier, not yet counted day is left to funded_trading_days: day counting is
                # reporting and must not hold back a reconciled balance.
            qualification = dict(state.qualification_json or {})
            qualification["traded_rule_dates"] = sorted(known_traded)
            state.qualification_json = qualification
        state.last_verified_balance, state.last_verified_equity, state.broker_snapshot_at = bal, eq, at
        if state.phase_started_at is None:
            state.phase_started_at, state.phase_start_balance, state.phase_start_equity = at, bal, eq
        if financial_changed:
            _apply_drawdown_reference(state, bal, eq, at)
            transition = lifecycle.evaluate_snapshot(state, balance=bal, equity=eq, at=at, rolled=False,
                                                     daily_floor=daily_floor_of(state))
            event_type, detail, outcome = "BROKER_SNAPSHOT_VERIFIED", {"source": source, "daily_rollover": False,
                                                                         "risk_recalculated": True}, "UPDATED"
        else:
            # Keep the broker freshness clock current, but do not rerun drawdown,
            # target or lifecycle calculations for an unchanged financial sample.
            transition = lifecycle.Transition()
            event_type, detail, outcome = "BROKER_SNAPSHOT_REFRESHED", {"source": source,
                                                                          "daily_rollover": False,
                                                                          "risk_recalculated": False}, "UPDATED"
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


async def record_daily_broker_reconciliation(
    db: AsyncSession, *, broker_account_id: Any, expected_snapshot_at: Any, balance: Any, equity: Any,
    currency: str | None, snapshot_at: Any, daily_rule_date: date, reset_at: datetime,
    daily_baseline_balance: Any, daily_baseline_equity: Any, high_water_balance: Any,
    high_water_equity: Any, day_closings: list[dict[str, Any]], traded_rule_dates: list[str],
    source: str = "BROKER_HISTORY_DELTA", now: datetime | None = None,
    closed_trades: list[dict[str, Any]] | None = None, open_charges: dict[str, Any] | None = None,
) -> SnapshotResult:
    """Atomically apply a delta-history daily reset reconciliation to the account state.

    `day_closings` contains verified closing balances for each missed funded rule day.
    The caller must have reconciled the balance delta to broker closed-trade net P&L.
    """
    now = now or datetime.now(timezone.utc)
    state = await _lock_state(db, _uuid(broker_account_id))
    if state is None:
        return SnapshotResult("NO_FUNDED_STATE")
    if state.status == "CLOSED":
        return SnapshotResult("CLOSED", int(state.state_version), state.status)
    if state.status not in {"ACTIVE", "DAY_PAUSED", "TARGET_PENDING_QUALIFICATION"}:
        return SnapshotResult("INVALID", int(state.state_version), state.status,
                              f"Account status {state.status} cannot be daily-reconciled")
    expected = _utc(expected_snapshot_at)
    if expected is None or state.broker_snapshot_at is None or expected != state.broker_snapshot_at:
        return SnapshotResult("STALE", int(state.state_version), state.status,
                              "Account snapshot changed while daily history was being reconciled; retry required")
    bal, eq, at = _dec(balance), _dec(equity), _utc(snapshot_at)
    start_b, start_e = _dec(daily_baseline_balance), _dec(daily_baseline_equity)
    high_b, high_e = _dec(high_water_balance), _dec(high_water_equity)
    daily_mode = str((state.phase_rules_snapshot or {}).get("daily_drawdown_mode") or "").upper()
    needs_start_equity = daily_mode != "START_OF_DAY_BALANCE"
    required_values = (bal, eq, at, start_b, high_b, high_e) + ((start_e,) if needs_start_equity else ())
    if any(x is None for x in required_values) or bal <= 0 or eq < 0 or start_b <= 0 or (needs_start_equity and start_e <= 0):
        return SnapshotResult("INVALID", int(state.state_version), state.status,
                              "Daily reconciliation is missing a required broker snapshot, baseline or high-water reference")
    if at > now + MAX_FUTURE_SKEW or (now - at).total_seconds() > int(getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300):
        return SnapshotResult("INVALID", int(state.state_version), state.status, "Broker snapshot is stale or has a future timestamp")
    if at <= state.broker_snapshot_at:
        return SnapshotResult("STALE", int(state.state_version), state.status)
    if currency and str(currency).upper() != str(state.account_currency or "").upper():
        return SnapshotResult("INVALID", int(state.state_version), state.status,
                              f"Broker currency {currency} does not match funded profile currency {state.account_currency}")
    current_day = rule_date_for(now, state.rule_timezone, state.daily_reset_time)
    if daily_rule_date != current_day or daily_rule_date <= (state.daily_rule_date or date.min):
        return SnapshotResult("INVALID", int(state.state_version), state.status,
                              "Daily reconciliation rule date is not newer than the stored funded rule date")
    if state.daily_rule_date is None or state.daily_baseline_balance is None:
        return SnapshotResult("INVALID", int(state.state_version), state.status, "Previous daily baseline is missing")

    from . import funded_account_lifecycle as lifecycle
    prior_day = state.daily_rule_date
    closings = {date.fromisoformat(str(item["rule_date"])): _dec(item.get("balance")) for item in day_closings}
    if any(value is None or value <= 0 for value in closings.values()):
        return SnapshotResult("INVALID", int(state.state_version), state.status, "A verified daily closing balance is invalid")
    from .funded_trading_days import cache_of, mark_unverified, merge_closed_trades
    if closed_trades is None:
        # The balance did not move, so the cached count is still right; only an account without one is re-read.
        if cache_of(state) is None:
            mark_unverified(state, "The broker close history was unavailable at the daily reset; trading days are being re-read.",
                            now=now, retry_seconds=0)
    else:
        merge_closed_trades(state, closed_trades, current_day=daily_rule_date, now=now, source=source)
    known_traded = set(str(x) for x in ((state.qualification_json or {}).get("traded_rule_dates") or []) if x)
    supplied_traded = set(str(x) for x in traded_rule_dates if x)
    # Process each closing day in order so MIN_PROFIT_DAY evaluates each day's own
    # reconciled start/end balance and cannot accidentally qualify a later day.
    cursor = prior_day
    while cursor < daily_rule_date:
        closing_balance = closings.get(cursor)
        if closing_balance is None:
            return SnapshotResult("INVALID", int(state.state_version), state.status,
                                  f"Missing verified closing balance for funded rule date {cursor.isoformat()}")
        if cursor.isoformat() in supplied_traded and cursor.isoformat() not in known_traded:
            # note_trading_day is idempotent for already-counted days; the date cache
            # also makes backfilled missed dates explicit and prevents duplicate events.
            if state.last_trading_day is None or cursor > state.last_trading_day:
                lifecycle.note_trading_day(state, cursor)
            known_traded.add(cursor.isoformat())
            qualification = dict(state.qualification_json or {})
            qualification["traded_rule_dates"] = sorted(known_traded)
            state.qualification_json = qualification
        lifecycle.close_funded_day(state, cursor, closing_balance)
        state.daily_baseline_balance = closing_balance
        cursor += timedelta(days=1)

    # The currently open funded day may already contain manual/externally opened trades.
    if daily_rule_date.isoformat() in supplied_traded and daily_rule_date.isoformat() not in known_traded:
        if state.last_trading_day is None or daily_rule_date > state.last_trading_day:
            lifecycle.note_trading_day(state, daily_rule_date)
        known_traded.add(daily_rule_date.isoformat())
    known_traded.update(supplied_traded)
    q = dict(state.qualification_json or {})
    _clear_sync_pending(q)
    store_open_charges(q, open_charges)
    q.pop(RESET_EQUITY_KEY, None)
    q["traded_rule_dates"] = sorted(known_traded)
    state.qualification_json = q

    state.daily_rule_date = daily_rule_date
    state.daily_baseline_balance, state.daily_baseline_equity = start_b, start_e
    state.daily_baseline_at = reset_at
    state.high_water_balance = max(_dec(state.high_water_balance) or high_b, high_b)
    state.high_water_equity = max(_dec(state.high_water_equity) or high_e, high_e)
    state.last_verified_balance, state.last_verified_equity, state.broker_snapshot_at = bal, eq, at
    _apply_drawdown_reference(state, bal, eq, at)
    transition = lifecycle.evaluate_snapshot(state, balance=bal, equity=eq, at=at, rolled=True,
                                             daily_floor=daily_floor_of(state))
    event_type = transition.event_type or "FUNDED_DAILY_RECONCILED"
    detail = {"source": source, "previous_rule_date": prior_day.isoformat(),
              "rule_date": daily_rule_date.isoformat(), "daily_baseline_balance": _money(start_b),
              "daily_baseline_equity": _money(start_e), "missed_days_reconciled": len(closings),
              "risk_recalculated": True}
    detail.update(transition.detail)
    run = None
    if transition.protection_trigger is not None:
        from .funded_protection_service import open_protection
        with db.no_autoflush:
            provider = await _provider_code(db, state.broker_account_id)
            state.lock_state_version = int(state.state_version) + 1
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
    return SnapshotResult(transition.outcome or "UPDATED", int(state.state_version), state.status)


async def _provider_code(db: AsyncSession, broker_account_id: Any) -> str | None:
    from ..brokers.factory import get_broker_code
    broker = await db.get(BrokerAccount, broker_account_id)
    try:
        return get_broker_code(broker).upper() if broker is not None else None
    except Exception:
        return None


# --------------------------------------------------------------------------- broker-sync integration

RESET_EQUITY_KEY = "reset_equity"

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


def _clear_sync_pending(qualification: dict[str, Any]) -> None:
    for key in ("broker_sync_pending", "broker_sync_pending_at", "broker_sync_attempts",
                "broker_sync_last_attempt_at", "broker_sync_retry_after"):
        qualification.pop(key, None)


async def _remember_equity_near_reset(db: AsyncSession, state: FundedBrokerAccountState | None, *, at: Any, equity: Any) -> None:
    """Keep a refused snapshot's equity when it was read close to the daily reset.

    The daily reference needs the equity at the reset. With a position open it cannot be recomputed later, so a
    reading the account state could not accept at that moment must not be lost. Only the closest reading before
    and after the reset is kept; the daily reconciliation uses it and removes it."""
    from .funded_daily_rule import closest_around_reset, reset_near
    at, equity = _utc(at), _dec(equity)
    if state is None or at is None or equity is None or state.daily_rule_date is None:
        return
    reset_at = reset_near(at, state.rule_timezone, state.daily_reset_time, max_gap_seconds=int(
        getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300))
    if reset_at is None:
        return  # the usual case: no lock and no write
    state = await _lock_state(db, state.broker_account_id)
    if state is None or state.status not in {"ACTIVE", "DAY_PAUSED", "TARGET_PENDING_QUALIFICATION"} or \
            rule_date_for(reset_at, state.rule_timezone, state.daily_reset_time) <= state.daily_rule_date:
        return
    qualification = dict(state.qualification_json or {})
    stored = qualification.get(RESET_EQUITY_KEY) or {}
    seen = (stored.get("seen") or []) if stored.get("reset_at") == reset_at.isoformat() else []
    kept = closest_around_reset(reset_at, [*seen, [at.isoformat(), format(equity, "f")]])
    if kept == seen:
        return
    qualification[RESET_EQUITY_KEY] = {"reset_at": reset_at.isoformat(), "seen": kept}
    state.qualification_json = qualification
    await _emit(db, state, "RESET_EQUITY_OBSERVED", {"reset_at": reset_at.isoformat()})


async def _mark_broker_history_sync_pending(db: AsyncSession, broker_account_id: Any, *,
                                            expected_snapshot_at: Any, reason: str,
                                            now: datetime) -> SnapshotResult:
    """Persist an account-wide entry block when a broker balance change cannot be reconciled."""
    state = await _lock_state(db, _uuid(broker_account_id))
    if state is None:
        return SnapshotResult("NO_FUNDED_STATE")
    expected = _utc(expected_snapshot_at)
    if expected is None or _utc(state.broker_snapshot_at) != expected:
        return SnapshotResult("STALE", int(state.state_version), state.status,
                              "Funded account snapshot changed while sync was being checked; retry required")
    qualification = dict(state.qualification_json or {})
    message = str(reason)[:2000]
    is_new_reason = qualification.get("broker_sync_pending") != message
    try:
        attempts = max(0, int(qualification.get("broker_sync_attempts") or 0)) + 1
    except (TypeError, ValueError):
        attempts = 1
    # A close is usually reported seconds after the balance moved, so the first retries are quick; the
    # delay still grows so an allowance/deadline failure does not hammer the TradeLocker report route.
    # The original prior snapshot is intentionally retained until reconciliation succeeds.
    retry_delay = min(120, 15 * (2 ** min(attempts - 1, 3)))
    qualification.update({
        "broker_sync_pending": message,
        "broker_sync_pending_at": qualification.get("broker_sync_pending_at") or now.isoformat(),
        "broker_sync_attempts": attempts,
        "broker_sync_last_attempt_at": now.isoformat(),
        "broker_sync_retry_after": (now + timedelta(seconds=retry_delay)).isoformat(),
    })
    state.qualification_json = qualification
    await _emit(db, state,
                "BROKER_HISTORY_SYNC_PENDING" if is_new_reason else "BROKER_HISTORY_SYNC_RETRY_SCHEDULED",
                {"reason": message, "attempt": attempts, "retry_after": qualification["broker_sync_retry_after"]})
    return SnapshotResult("SYNC_PENDING", int(state.state_version), state.status, message)


def _mark_qualification_history_unverified(state: FundedBrokerAccountState, *, reason: str,
                                            now: datetime) -> None:
    """Mark optional funded-day reporting unavailable without poisoning financial sync state."""
    qualification = dict(state.qualification_json or {})
    qualification["history_verified"] = False
    qualification["history_verification_issue"] = str(reason)[:1000]
    qualification["history_verification_checked_at"] = now.isoformat()
    state.qualification_json = qualification


async def _verify_tradelocker_balance_delta(db: AsyncSession, state: FundedBrokerAccountState,
                                            info: dict[str, Any], *, now: datetime,
                                            closed_sink: list[dict[str, Any]] | None = None,
                                            ledger_sink: dict[str, Any] | None = None
                                            ) -> tuple[bool, list[str], str | None]:
    """Verify a balance movement against broker closed trades; return (verified, traded days, issue).

    Closed-trade history is mandatory when the broker balance changed because it is needed
    to reconcile the financial delta. The same rows (`closed_sink`) update the trading-day cache,
    so counting days needs no further request. Open positions are not trading-day evidence; they are
    read only when closed trades leave a difference, which commission and swap already booked on an open
    position can explain (funded_open_charges). `ledger_sink` receives that outstanding amount.
    """
    previous_at = _utc(state.broker_snapshot_at)
    previous_balance = _dec(state.last_verified_balance)
    current_balance = _dec(info.get("balance"))
    if previous_at is None or previous_balance is None or current_balance is None:
        return False, [], "A verified prior snapshot is required to reconcile the broker balance change"
    from ...db.models import BrokerAccount
    from ..brokers.factory import get_broker_adapter, get_broker_code
    import asyncio
    broker = await db.get(BrokerAccount, state.broker_account_id)
    if broker is None or str(broker.status or "").upper() != "CONNECTED":
        return False, [], "Broker account is disconnected; balance reconciliation cannot be completed"
    provider = get_broker_code(broker).upper()
    if provider != "TRADELOCKER":
        return False, [], f"{provider} does not expose a verified delta-history capability; changed balance is not authorized"
    stage = "adapter_initialization"
    try:
        adapter = get_broker_adapter(broker, db)
        base = base_of(state, balance=previous_balance, at=previous_at)
        since_ms = base.since_ms
        stage = "delta_closed_trade_history"
        from .funded_trading_days import history_since_ms
        history = await asyncio.wait_for(
            adapter.get_closed_trades_history(since_ms=history_since_ms(state, since_ms)), timeout=180)
        if not isinstance(history, dict) or not history.get("complete"):
            return False, [], "TradeLocker delta close-history is incomplete; changed balance cannot be reconciled"
        stage = "delta_history_normalization"
        from .funded_in_progress_state import _parse_closed, _rule_day, _utc_ms
        rows = _parse_closed(history.get("rows") or [])
        closed = [row for row in rows if row["close_ms"] > since_ms]
        net = sum((row["net"] for row in closed), Decimal("0"))
        difference = current_balance - (base.balance + net)
        open_rows: list[Any] = []
        if abs(difference) > TOLERANCE:
            stage = "open_position_charges"
            open_rows = await asyncio.wait_for(adapter.get_open_positions_raw(), timeout=30)
        if not explained(difference, open_rows, now):
            return False, [], (
                f"Broker balance change does not reconcile: previous balance {base.balance} + closed-trade net P&L "
                f"{net} != current balance {current_balance} (difference {difference}). A deposit, withdrawal, "
                "adjustment or missing history cannot be excluded; funded entries remain blocked."
            )

        if ledger_sink is not None:
            ledger_sink.update(open_charges_ledger(base, difference) or {})
        if closed_sink is not None:
            closed_sink.extend(rows)
        trade_days = {_rule_day(_utc_ms(row["close_ms"]), state.rule_timezone, state.daily_reset_time) for row in closed}
        logger.info("FUNDED_DELTA_HISTORY_PARSED account_suffix=%s closed_rows=%s pages=%s since_ms=%s",
                    str(state.broker_account_id)[-4:], len(closed), history.get("pages"), since_ms)
        return True, sorted(day.isoformat() for day in trade_days), None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Do not discard the actual financial-history/parser failure: the prior version
        # reduced all exceptions to RuntimeError. Never log raw broker payloads/credentials.
        error_text = " ".join(str(exc).split())[:400] or "no exception message"
        logger.exception(
            "FUNDED_DELTA_RECONCILIATION_FAILED account_suffix=%s stage=%s error_type=%s error=%s",
            str(state.broker_account_id)[-4:], stage, type(exc).__name__, error_text,
        )
        return False, [], (
            f"Broker delta-history reconciliation failed at {stage} ({type(exc).__name__}: {error_text}); "
            "funded entries remain blocked. See FUNDED_DELTA_RECONCILIATION_FAILED for the traceback."
        )


async def record_broker_snapshot_safely(
    db: AsyncSession, *, broker_account_id: Any, info: dict[str, Any] | None = None, observed_at: datetime | None = None,
    source: str = "BROKER_SYNC", balance: Any = None, equity: Any = None, snapshot_at: Any = None,
    currency: str | None = None, initialization: dict[str, Any] | None = None,
) -> SnapshotResult:
    """Apply a snapshot only after required intraday balance deltas have reconciled.

    An unchanged balance needs no history read. A changed balance is checked against TradeLocker's
    paginated *delta* history since the last verified snapshot; unsupported, partial or mismatched
    data persists an account-wide entry block. The full close-history walk is used only once at
    initialization.
    """
    info = info if isinstance(info, dict) else {}
    if not info.get("connected"):
        return SnapshotResult("INVALID", reason="Broker account info not connected")
    balance = info.get("balance") if balance is None else balance
    equity = (info.get("equity") if info.get("equity") is not None else info.get("account_equity")) if equity is None else equity
    # Only a timestamp supplied by the broker adapter (or an explicit trusted
    # caller argument) may advance the verified funded snapshot. Request time is
    # not evidence of when the broker sampled these financial values.
    snapshot_at = info.get("snapshot_at") or snapshot_at
    currency = info.get("currency") if currency is None else currency
    now = observed_at or datetime.now(timezone.utc)
    try:
        if not await account_state_schema_ready(db):
            return SnapshotResult("NO_FUNDED_STATE", reason="Funded account state schema not migrated")
        async with db.begin_nested():
            from ...db.models import FundedBrokerAccountState as _State
            state = (await db.execute(select(_State).where(_State.broker_account_id == _uuid(broker_account_id)))).scalar_one_or_none()
            verified_delta = False
            traded_days: list[str] = []
            closed_trades: list[dict[str, Any]] = []
            open_charges: dict[str, Any] = {}
            expected_prior = None
            if (state is not None and state.status in {"ACTIVE", "DAY_PAUSED", "TARGET_PENDING_QUALIFICATION"}
                    and state.daily_rule_date == rule_date_for(now, state.rule_timezone, state.daily_reset_time)
                    and _dec(balance) is not None and _dec(state.last_verified_balance) is not None):
                balance_changed = _dec(balance) != _dec(state.last_verified_balance)
                qualification_meta = dict(state.qualification_json or {})
                pending_reason = qualification_meta.get("broker_sync_pending")
                retry_after = _utc(qualification_meta.get("broker_sync_retry_after"))
                if pending_reason and retry_after and now < retry_after:
                    # Do not advance the funded financial cursor while an earlier balance
                    # delta remains unresolved. Keep the exact prior snapshot for retry.
                    await _remember_equity_near_reset(db, state, at=snapshot_at, equity=equity)
                    return SnapshotResult("SYNC_PENDING", int(state.state_version), state.status,
                                          f"Broker balance delta reconciliation retry is scheduled for {retry_after.isoformat()}")

                # A changed balance or an already-pending financial delta MUST be reconciled.
                # An unchanged balance means no new closed trade to count: the cached trading-day
                # result stays valid, so it is neither re-read nor marked UNVERIFIED.
                must_verify_financial_delta = balance_changed or bool(pending_reason)
                if must_verify_financial_delta:
                    expected_prior = state.broker_snapshot_at
                    verified_delta, traded_days, reason = await _verify_tradelocker_balance_delta(
                        db, state, info, now=now, closed_sink=closed_trades, ledger_sink=open_charges)
                    if not verified_delta:
                        await _remember_equity_near_reset(db, state, at=snapshot_at, equity=equity)
                        return await _mark_broker_history_sync_pending(
                            db, broker_account_id, expected_snapshot_at=expected_prior,
                            reason=reason or "Broker balance change is unverified", now=now)
                    if reason:
                        # Financial delta is verified; only the day count is not. Do not turn
                        # this into broker_sync_pending.
                        _mark_qualification_history_unverified(state, reason=reason, now=now)
            result = await record_verified_broker_snapshot(
                db, broker_account_id=broker_account_id, balance=balance, equity=equity, snapshot_at=snapshot_at,
                currency=currency, source=source, now=now, initialization=initialization,
                balance_delta_verified=verified_delta, expected_prior_snapshot_at=expected_prior,
                traded_rule_dates=traded_days, closed_trades=closed_trades if verified_delta else None,
                open_charges=open_charges or None)
            if result.outcome == "SYNC_PENDING":
                await _remember_equity_near_reset(db, state, at=snapshot_at, equity=equity)
            return result
    except Exception as exc:
        logger.exception("FUNDED_ACCOUNT_STATE_SNAPSHOT_FAILED account_suffix=%s source=%s error_type=%s",
                         str(broker_account_id)[-4:], source, type(exc).__name__)
        return SnapshotResult("ERROR", reason=f"{type(exc).__name__}: {' '.join(str(exc).split())[:300]}")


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


async def account_history_verified(db: AsyncSession, state: FundedBrokerAccountState) -> bool:
    """Whether this assignment has auditable complete-history initialization evidence."""
    from .funded_trading_days import cache_of
    qualification = dict(state.qualification_json or {})
    # Once counted, the stored per-day totals are the answer. A later failed read or a pending balance
    # check does not make them wrong: closes missed meanwhile are added by the next delta read.
    if cache_of(state) is not None:
        return True
    if qualification.get("broker_sync_pending"):
        return False
    if "history_verified" in qualification:
        return bool(qualification.get("history_verified"))
    # Compatibility with accounts initialized by the first funded auto-sync patch.
    # Only the audited activation event carries the explicit history_reconciled flag;
    # balance snapshots or a non-zero day counter are not sufficient evidence.
    payload = (await db.execute(
        select(FundedAccountStateEvent.payload)
        .where(FundedAccountStateEvent.account_state_id == state.id,
               FundedAccountStateEvent.event_type == "ACCOUNT_ACTIVATED")
        .order_by(FundedAccountStateEvent.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    return bool(isinstance(payload, dict) and payload.get("history_reconciled"))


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
    qualification = qualification_progress(state)
    qmeta = dict(state.qualification_json or {})
    history_verified = await account_history_verified(db, state)
    qualification["history_verified"] = history_verified
    qualification["status"] = "VERIFIED" if history_verified else "UNVERIFIED"
    # The requirement is a frozen profile rule: it is known whether or not broker history is available.
    qualification["required_days"] = qualification.get("minimum_trading_days")
    qualification["trading_days"] = int(state.trading_days or 0) if history_verified else None
    qualification["qualifying_days"] = int(state.qualifying_days or 0) if history_verified else None
    if not history_verified:
        qualification["days_completed"] = None
        qualification["met"] = False
        qualification["evaluable"] = False
        qualification["issue"] = str(qmeta.get("broker_sync_pending") or qmeta.get("history_verification_issue") or
            "Complete verified broker trade history is not available for trading-day qualification.")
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
        "qualification": qualification,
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


def funded_initialization_for(state: FundedBrokerAccountState | None, now: datetime) -> dict[str, Any]:
    """Initialization status of a newly assigned deployment or follower, from its account's one state."""
    status = getattr(state, "status", None)
    if status in {"ACTIVE", "TARGET_PENDING_QUALIFICATION", "DAY_PAUSED"}:
        return {"status": "READY", "attempts": 0, "reason": None,
                "initialized_at": (state.broker_snapshot_at or now).isoformat(),
                "source": "REUSED_VERIFIED_FUNDED_ACCOUNT_STATE"}
    if status is not None and status != "PENDING_VERIFICATION":
        return {"status": "BLOCKED", "attempts": 0,
                "reason": f"The assigned funded account lifecycle is {status}; new entries cannot trade on this state."}
    return {"status": "INITIALIZING", "attempts": 0, "reason": None,
            "message": "Broker history reconciliation is queued; funded entries remain disabled until verified."}


async def funded_followers_of_account(db: AsyncSession, broker_account_id: Any, *, exclude_source_id: Any = None) -> list:
    """Enabled follower configurations trading this broker account (they have no deployment of their own)."""
    from ...db.models import FundedCopyFollower as FF
    from .funded_copy_service import copy_schema_ready
    if not await copy_schema_ready(db):
        return []
    cond = [FF.broker_account_id == _uuid(broker_account_id), FF.enabled.is_(True)]
    if exclude_source_id is not None:
        cond.append(FF.source_deployment_id != _uuid(exclude_source_id))
    return list((await db.execute(select(FF).where(*cond).order_by(FF.created_at))).scalars().all())


async def ensure_account_state_for_deployment(db: AsyncSession, deployment, *, now: datetime | None = None) -> FundedBrokerAccountState | None:
    """One account state per funded broker account, frozen to the deployment's validated profile/phase.

    * no state yet: assign in PENDING_VERIFICATION; only the broker-history worker may initialize it;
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
        rows = [tuple(r) for r in rows] + [
            (f.funded_profile_id, f.funded_phase_number, f.funded_profile_snapshot)
            for f in await funded_followers_of_account(db, account, exclude_source_id=deployment.id)]
        # Only deployments/followers bound to a DIFFERENT profile/phase/version conflict; ones already on the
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

    Release requires a flat, unused account: no non-archived deployment trading it or copying to it,
    no active reservation, no open exposure, no open protection, no open local position or
    working order, zero held/open/unknown risk and no open position in a current broker snapshot.
    deployments_except=(profile_id, phase): re-assignment of an already released account. Only a
    conflicting user of the account or a running protection blocks it; FUNDED deployments already bound
    to exactly that new profile/phase do not. Open positions never block saving an assignment: it starts
    PENDING_VERIFICATION, and every entry re-reads the broker and counts the account's open risk first.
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
    followers = [f for f in await funded_followers_of_account(db, account) if deployments_except is None
                 or (str(f.funded_profile_id), int(f.funded_phase_number or 1)) != (str(deployments_except[0]), int(deployments_except[1]))]
    if followers:
        blockers.append(f"{len(followers)} funded copy follower configuration(s) still use this account")
    protections = await count(select(func.count(FundedAccountProtection.id)).where(
        FundedAccountProtection.broker_account_id == account, FundedAccountProtection.status.in_(OPEN_PROTECTION_STATUSES)))
    if protections:
        blockers.append(f"{protections} open protection run(s)")
    if deployments_except is not None:
        return blockers
    reservations = await count(select(func.count(FundedRiskReservation.id)).where(
        FundedRiskReservation.account_state_id == state.id, FundedRiskReservation.status.in_(ACTIVE_RESERVATION_STATUSES)))
    if reservations:
        blockers.append(f"{reservations} active risk reservation(s)")
    exposures = await count(select(func.count(FundedAccountExposure.id)).where(
        FundedAccountExposure.account_state_id == state.id, FundedAccountExposure.status == "OPEN"))
    if exposures:
        blockers.append(f"{exposures} open exposure(s)")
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
    from .account_snapshot_service import snapshot_freshness, snapshot_from_metadata
    snap = snapshot_from_metadata(meta)
    if snapshot_freshness(snap)["snapshot_stale"]:
        snap = None   # an old snapshot says nothing about what is open now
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
    followers = await funded_followers_of_account(db, account)   # same account, same one profile version
    for row in followers:
        if str(row.funded_profile_id) != str(deployment.funded_profile_id) or int(row.funded_phase_number or 1) != phase:
            raise FundedAccountStateError("A funded copy follower on this account uses a different profile/phase")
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
        tz_name, reset_text = daily_clock(snapshot)
        incoming = {"rule_timezone": tz_name, "daily_reset_time": reset_text,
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
    for row in [*deployments, *followers]:
        row.funded_profile_snapshot = snapshot
        row.funded_risk_plan_snapshot = list(snapshot.get("risk_tiers") or [])
    await db.flush()
    return {"from_version": old_version, "to_version": new_version, "deployments": [str(r.id) for r in deployments],
            "account_status": state.status if state is not None else None,
            "revalidation_required": True}

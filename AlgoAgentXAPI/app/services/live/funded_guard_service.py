from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
import logging
import os
import json
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings

from ...db.models import (
    BrokerAccount,
    FundedAccountPhase,
    FundedAccountProfile,
    FundedRiskTier,
    FundedBrokerAccountState,
    FundedLiveDailySnapshot,
    FundedLiveEvent,
    FundedLiveRiskDecision,
    FundedLiveState,
    LivePosition,
    LiveTradeLog,
    StrategyDeployment,
)
from ..funded_backtest.risk_policy import apply_effective_risk_guard, resolve_dynamic_risk
from ..funded_backtest.rule_engine import (
    calculate_max_loss_floor,
    evaluate_consistency,
    qualifies_trading_day,
    remaining_loss_capacity,
)

POLICY_FUNDED = "FUNDED"
RISK_DYNAMIC = "DYNAMIC"
RISK_FIXED = "FIXED"
ACTIVE_GUARD_STATES = {"READY", "RUNNING", "WARNING", "PAYOUT_ELIGIBLE", "PAYOUT_READY"}
# Account states that end trading on this phase. Only these and a drawdown breach may stop the engine.
TERMINAL_ACCOUNT_STATES = {"BREACHED", "LOCKED", "TARGET_REACHED", "PASS_READY", "OFFICIALLY_CONFIRMED_PASS",
                           "PHASE_TRANSITION_PENDING", "CLOSED"}
BLOCKING_GUARD_STATES = {"BLOCKED", "FAILED", "PASS_READY", "AWAITING_PROVIDER_TRANSITION"}
logger = logging.getLogger(__name__)
DEFAULT_BROKER_STATE_MAX_AGE_SECONDS = 120
ZERO = Decimal("0")
ONE = Decimal("1")


def _d(value: Any, default: str = "0") -> Decimal:
    try:
        if value in (None, ""):
            return Decimal(default)
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def _json_number(value: Decimal | None):
    return None if value is None else str(value)


def _snapshot_profile(deployment: StrategyDeployment) -> dict[str, Any]:
    raw = deployment.funded_profile_snapshot or {}
    return dict(raw.get("profile") or {}) if isinstance(raw, dict) else {}


def _snapshot_phases(deployment: StrategyDeployment) -> list[dict[str, Any]]:
    raw = deployment.funded_profile_snapshot or {}
    phases = raw.get("phases") or [] if isinstance(raw, dict) else []
    return [dict(x) for x in phases if isinstance(x, dict)]


def _snapshot_tiers(deployment: StrategyDeployment) -> list[dict[str, Any]]:
    raw = deployment.funded_risk_plan_snapshot
    if isinstance(raw, dict):
        raw = raw.get("risk_tiers") or []
    if not isinstance(raw, list):
        raw = (deployment.funded_profile_snapshot or {}).get("risk_tiers") or []
    return [dict(x) for x in raw if isinstance(x, dict)]


def _phase_config(deployment: StrategyDeployment) -> dict[str, Any] | None:
    phases = sorted(_snapshot_phases(deployment), key=lambda x: int(x.get("sequence") or x.get("phase_number") or 0))
    if not phases:
        return None
    requested = int(deployment.funded_phase_number or phases[0].get("phase_number") or 1)
    return next((p for p in phases if int(p.get("phase_number") or 0) == requested), None)


def _rules_config(deployment: StrategyDeployment) -> dict[str, Any]:
    profile = _snapshot_profile(deployment)
    rules = profile.get("rules_json") or {}
    return dict(rules) if isinstance(rules, dict) else {}


def _payout_config(deployment: StrategyDeployment) -> dict[str, Any]:
    profile = _snapshot_profile(deployment)
    payout = profile.get("payout_config") or {}
    return dict(payout) if isinstance(payout, dict) else {}


def _funded_rule_config(deployment: StrategyDeployment) -> dict[str, Any]:
    phase = _phase_config(deployment)
    if phase:
        return phase
    # Instant profiles keep rule thresholds in payout_config/rules_json.
    payout = _payout_config(deployment)
    rules = _rules_config(deployment)
    return {**rules, **payout}


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _rule_clock(deployment: StrategyDeployment, now_utc: datetime | None = None) -> tuple[Any, str, str]:
    now_utc = now_utc or datetime.now(timezone.utc)
    from .funded_daily_rule import daily_clock
    tz_name, reset_text = daily_clock(deployment.funded_profile_snapshot)
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid funded rule timezone: {tz_name}") from exc
    try:
        hh, mm = [int(x) for x in reset_text.split(":", 1)]
        reset = time(hour=hh, minute=mm)
    except Exception as exc:
        raise ValueError(f"Invalid funded daily_reset_time: {reset_text}") from exc
    local_now = now_utc.astimezone(tz)
    local_date = local_now.date()
    if local_now.timetz().replace(tzinfo=None) < reset:
        local_date = local_date - timedelta(days=1)
    return local_date, tz_name, reset_text


def _broker_sources(broker: BrokerAccount) -> list[dict[str, Any]]:
    """Return complete, timestamped financial sources; never splice fields across sources.

    TradeLocker publishes ``account_equity`` (projectedBalance) in the stored
    account_snapshot, while its legacy ``last_test.equity`` is intentionally null.
    A connection timestamp is not a financial observation and is never promoted
    to one here.
    """
    meta = broker.metadata_json if isinstance(broker.metadata_json, dict) else {}
    out: list[dict[str, Any]] = []
    try:
        from .account_snapshot_service import snapshot_from_metadata
        snapshot = snapshot_from_metadata(meta)
    except Exception:
        snapshot = None
    if isinstance(snapshot, dict):
        out.append({
            "balance": snapshot.get("balance"),
            "equity": snapshot.get("account_equity"),
            "free_margin": snapshot.get("free_margin"),
            "currency": snapshot.get("currency"),
            "synced_at": snapshot.get("snapshot_at"),
            "source": snapshot.get("source") or "BROKER_ACCOUNT_SNAPSHOT",
            "equity_source": snapshot.get("account_equity_source"),
            "observation_id": snapshot.get("observation_id"),
            "broker_account_id": snapshot.get("broker_account_id"),
        })

    agent = meta.get("mt5_agent") if isinstance(meta.get("mt5_agent"), dict) else None
    if agent:
        out.append({**agent, "synced_at": agent.get("last_heartbeat_at") or agent.get("synced_at"),
                    "source": "MT5_AGENT_HEARTBEAT"})
    for key in ("last_test", "account_info", "selected_account", "mt5_selected_account",
                "ctrader_selected_account", "upstox_account_info"):
        value = meta.get(key)
        if isinstance(value, dict):
            out.append(value)
    return out


async def _with_verified_account_equity(db: AsyncSession, broker_account_id, broker: dict[str, Any],
                                       max_age_seconds: int) -> dict[str, Any]:
    """Brokers without an equity column (TradeLocker): use the funded account state's VERIFIED equity,
    written by the same broker sync (projectedBalance), only when that snapshot is itself fresh.
    Never estimates; leaves equity None (=> blocked) otherwise."""
    from ...db.models import FundedBrokerAccountState
    try:
        row = (await db.execute(select(FundedBrokerAccountState.last_verified_equity, FundedBrokerAccountState.broker_snapshot_at)
                                .where(FundedBrokerAccountState.broker_account_id == broker_account_id))).one_or_none()
    except Exception:
        return broker
    if row is None or row.last_verified_equity is None or row.broker_snapshot_at is None:
        return broker
    at = row.broker_snapshot_at if row.broker_snapshot_at.tzinfo else row.broker_snapshot_at.replace(tzinfo=timezone.utc)
    age = max(ZERO, _d((datetime.now(timezone.utc) - at).total_seconds()))
    if age > Decimal(max_age_seconds):
        return broker
    return {**broker, "equity": _d(row.last_verified_equity), "equity_source": "FUNDED_VERIFIED_SNAPSHOT",
            "equity_age_seconds": age}


def broker_funded_state(broker: BrokerAccount, *, max_age_seconds: int = DEFAULT_BROKER_STATE_MAX_AGE_SECONDS) -> dict[str, Any]:
    """Read balance/equity from one explicit broker observation and its timestamp.

    Do not combine a balance from one record with equity or a timestamp from another.
    ``last_connected_at`` is intentionally excluded: account connectivity is not proof
    that a financial snapshot has been refreshed.
    """
    now = datetime.now(timezone.utc)
    candidates: list[tuple[datetime, dict[str, Any]]] = []
    for source in _broker_sources(broker):
        raw_balance = source.get("balance")
        raw_equity = source.get("equity")
        if raw_equity in (None, ""):
            raw_equity = source.get("account_equity")
        taken = _parse_datetime(
            source.get("synced_at") or source.get("snapshot_at") or source.get("timestamp") or source.get("updated_at")
        )
        if taken is None or raw_balance in (None, "") or raw_equity in (None, ""):
            continue
        balance, equity = _d(raw_balance), _d(raw_equity)
        if not balance.is_finite() or not equity.is_finite() or balance <= 0 or equity <= 0:
            continue
        if taken > now + timedelta(seconds=30):
            continue
        candidates.append((taken, {
            "balance": balance,
            "equity": equity,
            "free_margin": _d(source.get("free_margin") or source.get("freeMargin"))
                if source.get("free_margin") not in (None, "") or source.get("freeMargin") not in (None, "") else None,
            "currency": str(source.get("currency") or source.get("account_currency") or "").upper() or None,
            "synced_at": taken,
            "source": source.get("source") or "BROKER_FINANCIAL_SNAPSHOT",
            "equity_source": source.get("equity_source"),
            "observation_id": source.get("observation_id"),
            "broker_account_id": source.get("broker_account_id"),
        }))
    if not candidates:
        return {"balance": None, "equity": None, "free_margin": None, "currency": None,
                "synced_at": None, "age_seconds": None, "fresh": False, "source": None}

    taken, selected = max(candidates, key=lambda item: item[0])
    age_seconds = max(ZERO, _d((now - taken).total_seconds()))
    selected.update({"age_seconds": age_seconds, "fresh": age_seconds <= Decimal(max_age_seconds)})
    return selected


DEFAULT_SNAPSHOT_MATCH_TOLERANCE_MS = 1000
RECONCILED_STATUSES = {"RECONCILED", "RECONCILED_WITHIN_TOLERANCE", "STATE_AHEAD"}


def snapshot_match_tolerance_ms() -> int:
    """Timestamp tolerance for two reads of *identical* balance/equity (configurable, default 1000 ms).

    It never applies when a value differs, so it cannot hide a financial change."""
    raw = getattr(settings, "funded_snapshot_match_tolerance_ms", None) or os.getenv("FUNDED_SNAPSHOT_MATCH_TOLERANCE_MS")
    try:
        value = int(raw) if raw not in (None, "") else DEFAULT_SNAPSHOT_MATCH_TOLERANCE_MS
    except (TypeError, ValueError):
        value = DEFAULT_SNAPSHOT_MATCH_TOLERANCE_MS
    return max(0, min(value, 5000))


def _money_text(value: Any) -> str | None:
    return None if value is None else format(value, "f")


def snapshot_reconciliation(account_state: FundedBrokerAccountState | None, broker: dict[str, Any] | None, *,
                            tolerance_ms: int | None = None) -> dict[str, Any]:
    """Compare the published broker observation with the funded account state's verified observation.

    Returns a diagnostic dict (never raises). ``reconciled`` is True only for:

    * RECONCILED - the same observation (identical storage-scale balance/equity and timestamp);
    * RECONCILED_WITHIN_TOLERANCE - identical balance/equity, timestamps differ by <= tolerance
      (two reads of an unchanged account; no financial difference exists to reconcile);
    * STATE_AHEAD - the funded state already holds a *newer* broker observation than the published
      snapshot. That observation passed record_verified_broker_snapshot (delta rules, currency,
      lifecycle) and is the latest verified financial state; consumers must use it
      (see authoritative_observation), never the older published values.

    BROKER_AHEAD (the broker published an observation the funded state has not accepted),
    VALUE_MISMATCH, ACCOUNT_MISMATCH and any MISSING_* status remain blocking.
    """
    from .account_snapshot_service import canonical_observation_time, observation_fingerprint, quantize_money

    tolerance = snapshot_match_tolerance_ms() if tolerance_ms is None else max(0, int(tolerance_ms))
    state_account = str(getattr(account_state, "broker_account_id", "") or "") or None
    state_at = canonical_observation_time(getattr(account_state, "broker_snapshot_at", None)) if account_state is not None else None
    state_balance = quantize_money(getattr(account_state, "last_verified_balance", None)) if account_state is not None else None
    state_equity = quantize_money(getattr(account_state, "last_verified_equity", None)) if account_state is not None else None
    broker = broker if isinstance(broker, dict) else {}
    broker_at = canonical_observation_time(broker.get("synced_at"))
    broker_balance = quantize_money(broker.get("balance"))
    broker_equity = quantize_money(broker.get("equity"))
    broker_account = str(broker.get("broker_account_id") or "") or None
    fingerprint_account = state_account or broker_account
    diag: dict[str, Any] = {
        "broker_account_id": state_account or broker_account,
        "broker_snapshot_id": broker.get("observation_id")
            or observation_fingerprint(fingerprint_account, broker_at, broker_balance, broker_equity),
        "broker_snapshot_at": broker_at.isoformat() if broker_at else None,
        "broker_balance": _money_text(broker_balance),
        "broker_equity": _money_text(broker_equity),
        "broker_currency": broker.get("currency"),
        "broker_source": broker.get("source"),
        "funded_last_verified_snapshot_id": observation_fingerprint(fingerprint_account, state_at, state_balance, state_equity),
        "funded_last_verified_at": state_at.isoformat() if state_at else None,
        "funded_last_verified_balance": _money_text(state_balance),
        "funded_last_verified_equity": _money_text(state_equity),
        "balance_delta": _money_text(broker_balance - state_balance) if broker_balance is not None and state_balance is not None else None,
        "equity_delta": _money_text(broker_equity - state_equity) if broker_equity is not None and state_equity is not None else None,
        "timestamp_difference_ms": round((broker_at - state_at).total_seconds() * 1000, 3) if broker_at and state_at else None,
        "snapshot_age_seconds": round((datetime.now(timezone.utc) - broker_at).total_seconds(), 3) if broker_at else None,
        "tolerance_ms": tolerance,
        "failing_fields": [],
    }

    def result(status: str, *fields: str) -> dict[str, Any]:
        diag.update(status=status, reconciled=status in RECONCILED_STATUSES, failing_fields=list(fields))
        return diag

    if account_state is None:
        return result("MISSING_FUNDED_STATE", "funded_account_state")
    if broker_balance is None or broker_equity is None or broker_at is None:
        missing = [name for name, value in (("broker_balance", broker_balance), ("broker_equity", broker_equity),
                                            ("broker_snapshot_at", broker_at)) if value is None]
        return result("MISSING_BROKER_OBSERVATION", *missing)
    if state_balance is None or state_equity is None or state_at is None:
        return result("MISSING_FUNDED_REFERENCE", "funded_last_verified_balance", "funded_last_verified_equity",
                      "funded_last_verified_at")
    if broker_account and state_account and broker_account.lower() != state_account.lower():
        return result("ACCOUNT_MISMATCH", "broker_account_id")
    diff_ms = (broker_at - state_at).total_seconds() * 1000
    value_fields = [name for name, a, b in (("balance", broker_balance, state_balance), ("equity", broker_equity, state_equity))
                    if a != b]
    if not value_fields and abs(diff_ms) <= tolerance:
        return result("RECONCILED" if diff_ms == 0 else "RECONCILED_WITHIN_TOLERANCE")
    if diff_ms < 0:
        return result("STATE_AHEAD")
    if diff_ms == 0:
        return result("VALUE_MISMATCH", *value_fields)
    return result("BROKER_AHEAD", "broker_snapshot_at", *value_fields)


def authoritative_observation(account_state: FundedBrokerAccountState | None, broker: dict[str, Any] | None,
                              reconciliation: dict[str, Any], *, max_age_seconds: int) -> dict[str, Any] | None:
    """The one financial observation every guard/eligibility consumer must use.

    Normally the published broker snapshot (it is identical to the funded state). When the funded
    state holds a newer verified observation, that observation is the latest verified financial
    state; return it with its own timestamp, age and freshness. Never splices values across
    observations and never fabricates any value."""
    if reconciliation.get("status") != "STATE_AHEAD" or account_state is None:
        return broker
    at = _parse_datetime(account_state.broker_snapshot_at)
    age = max(ZERO, _d((datetime.now(timezone.utc) - at).total_seconds()))
    return {
        **(broker or {}),
        "balance": _d(account_state.last_verified_balance),
        "equity": _d(account_state.last_verified_equity),
        "free_margin": None,  # not part of the funded verified observation
        "synced_at": at,
        "age_seconds": age,
        "fresh": age <= Decimal(max_age_seconds),
        "source": "FUNDED_VERIFIED_OBSERVATION",
        "observation_id": reconciliation.get("funded_last_verified_snapshot_id"),
    }


def broker_snapshot_reconciled(account_state: FundedBrokerAccountState | None,
                               broker: dict[str, Any] | None) -> bool:
    """Whether the funded state has accepted the latest broker financial observation.

    Shared by the runtime guard and the API/UI eligibility view; see snapshot_reconciliation."""
    return bool(snapshot_reconciliation(account_state, broker)["reconciled"])


def unreconciled_reason(diag: dict[str, Any]) -> str:
    """Exact, credential-free blocking reason naming the failing field and comparison."""
    fields = ", ".join(diag.get("failing_fields") or []) or "unknown"
    return (
        "Latest broker balance/equity observation has not been reconciled into the funded account state "
        f"(status {diag.get('status')}; failing field(s): {fields}; broker {diag.get('broker_snapshot_at')} "
        f"balance {diag.get('broker_balance')} equity {diag.get('broker_equity')} vs funded "
        f"{diag.get('funded_last_verified_at')} balance {diag.get('funded_last_verified_balance')} "
        f"equity {diag.get('funded_last_verified_equity')}; time difference {diag.get('timestamp_difference_ms')} ms). "
        "New entries remain blocked until the funded account state accepts this observation."
    )


def log_reconciliation(diag: dict[str, Any], *, deployment_id: Any, purpose: str, entry_eligibility: str,
                       blocking_reason: str | None, assignment_id: Any = None, stage: str = "GUARD") -> None:
    """Structured FUNDED_SNAPSHOT_RECONCILIATION record (no tokens, credentials or broker payloads)."""
    from .account_snapshot_service import runtime_identity
    record = {"deployment_id": str(deployment_id), "funded_assignment_id": str(assignment_id) if assignment_id else None,
              "purpose": purpose, "reconciliation_status": diag.get("status"), "reconciliation_stage": stage,
              "reconciliation_reason": ", ".join(diag.get("failing_fields") or []) or None,
              "entry_eligibility": entry_eligibility, "blocking_reason": (blocking_reason or "")[:500] or None,
              **{k: v for k, v in diag.items() if k not in {"failing_fields", "reconciled", "status"}},
              **runtime_identity()}
    if not diag.get("reconciled"):
        level = logging.WARNING
    elif diag.get("status") != "RECONCILED":
        level = logging.INFO  # accepted, but not the identical observation: keep visible
    else:
        level = logging.DEBUG
    logger.log(level, "FUNDED_SNAPSHOT_RECONCILIATION %s", json.dumps(record, default=str))


def _is_follower(deployment: Any) -> bool:
    """A follower account executing a signal of the primary deployment (see funded_follower_setup)."""
    return bool(getattr(deployment, "_funded_follower_id", None))


async def add_funded_event(
    db: AsyncSession,
    deployment: StrategyDeployment,
    event_type: str,
    title: str,
    *,
    message: str | None = None,
    severity: str = "INFO",
    metadata: dict[str, Any] | None = None,
) -> FundedLiveEvent | None:
    if _is_follower(deployment):
        # Deployment-scoped rows describe the primary account. A follower's lifecycle events are recorded
        # on its own account state, and its decision on its dispatch row.
        logger.info("FUNDED_FOLLOWER_EVENT account_suffix=%s event=%s message=%s",
                    str(deployment.broker_account_id)[-4:], event_type, message or title)
        return None
    row = FundedLiveEvent(
        deployment_id=deployment.id,
        event_type=event_type,
        severity=severity,
        title=title,
        message=message,
        metadata_json=metadata or {},
    )
    db.add(row)
    return row


FUNDED_HARD_MAX_RISK = Decimal("0.02")


class FundedRiskConfigError(ValueError):
    """Validation failure carrying the exact safe diagnostic used by the guard."""

    def __init__(self, message: str, diagnostic: dict[str, Any]):
        super().__init__(message)
        self.diagnostic = diagnostic


def _strict_risk_decimal(value: Any, field_name: str, *, allow_none: bool = False) -> Decimal | None:
    if value is None or value == "":
        if allow_none:
            return None
        raise ValueError(f"{field_name} is missing; funded risk values must be decimal fractions (2.00% = 0.02).")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} is not a valid decimal risk fraction: {value!r}.") from exc
    if not parsed.is_finite():
        raise ValueError(f"{field_name} must be finite.")
    return parsed


def validate_funded_risk_configuration(deployment: StrategyDeployment) -> dict[str, Any]:
    """Validate the persisted funded risk plan without requiring live broker values.

    Readiness and deployment-start validation must validate the exact same persisted
    plan as the runtime guard.  Dynamic resolution (which tier is selected) still
    requires a verified broker balance and is deliberately performed only by
    ``resolve_funded_risk_config``.
    """
    hard_max = FUNDED_HARD_MAX_RISK
    mode = str(getattr(deployment, "funded_risk_mode", None) or "DYNAMIC").strip().upper()
    configured_raw = getattr(deployment, "funded_configured_max_risk_pct", None)
    fixed_raw = getattr(deployment, "funded_fixed_risk_pct", None)
    tiers = _snapshot_tiers(deployment) if mode == RISK_DYNAMIC else []
    diagnostic: dict[str, Any] = {
        "deployment_id": str(getattr(deployment, "id", "")),
        "risk_mode": mode,
        "raw_requested_risk": str(fixed_raw) if mode == RISK_FIXED and fixed_raw is not None else None,
        "normalized_requested_risk": None,
        "configured_max_risk": None if configured_raw is None else str(configured_raw),
        "hard_max_risk": str(hard_max),
        "effective_max_risk": None,
        "risk_unit": "DECIMAL_FRACTION",
        "validation_result": "REJECT",
        "validation_reason": None,
        "dynamic_risk_tier": None,
        "risk_tiers": [
            {"name": tier.get("name"), "sort_order": tier.get("sort_order"),
             "risk_percent_raw": str(tier.get("risk_percent")),
             "min_account_return_pct": str(tier.get("min_account_return_pct"))
             if tier.get("min_account_return_pct") is not None else None,
             "max_account_return_pct": str(tier.get("max_account_return_pct"))
             if tier.get("max_account_return_pct") is not None else None,
             "is_active": bool(tier.get("is_active", True))}
            for tier in tiers
        ],
        "backend_version": os.getenv("APP_VERSION") or os.getenv("BUILD_SHA") or os.getenv("GIT_COMMIT") or "unknown",
    }

    def reject(message: str, *, cause: Exception | None = None):
        diagnostic["validation_result"] = "REJECT"
        diagnostic["validation_reason"] = message
        logger.warning("FUNDED_RISK_CONFIG_VALIDATION %s", json.dumps(diagnostic, sort_keys=True, default=str))
        error = FundedRiskConfigError(message, dict(diagnostic))
        if cause is not None:
            raise error from cause
        raise error

    try:
        configured = hard_max if configured_raw is None else _strict_risk_decimal(
            configured_raw, "configured_max_risk_pct"
        )
    except ValueError as exc:
        reject(str(exc), cause=exc)
    diagnostic["configured_max_risk"] = str(configured)
    if configured is None or configured <= 0:
        reject("Configured maximum risk must be greater than 0%; use null to inherit the 2.00% system maximum.")
    if configured > hard_max:
        diagnostic["effective_max_risk"] = str(hard_max)
        reject((f"Configured maximum risk {configured * 100:.4f}% exceeds the enforced "
                f"{hard_max * 100:.2f}% maximum. Risk values use decimal fractions."))
    diagnostic["effective_max_risk"] = str(min(configured, hard_max))

    requested: Decimal | None = None
    try:
        if mode == RISK_FIXED:
            requested = _strict_risk_decimal(fixed_raw, "funded_fixed_risk_pct")
        elif mode == RISK_DYNAMIC:
            tiers = validate_risk_tiers(tiers)
        else:
            reject(f"Unsupported funded risk mode {mode!r}; expected FIXED or DYNAMIC.")
    except (ValueError, InvalidOperation, TypeError) as exc:
        reject(str(exc), cause=exc)

    if requested is not None:
        diagnostic["normalized_requested_risk"] = str(requested)
        if requested <= 0:
            reject("Requested funded risk must be greater than 0%.")
        if requested > hard_max:
            reject((f"Requested funded risk {requested * 100:.4f}% exceeds the enforced "
                    f"{hard_max * 100:.2f}% maximum."))

    diagnostic["validation_result"] = "PASS"
    diagnostic["validation_reason"] = "Risk configuration is within the 2.00% hard maximum."
    return {
        "risk_mode": mode,
        "fixed_risk_pct": requested,
        "configured_max_risk_pct": configured,
        "hard_max_risk_pct": hard_max,
        "effective_max_risk_pct": min(configured, hard_max),
        "risk_tiers": tiers,
        "diagnostic": diagnostic,
    }


def resolve_funded_risk_config(deployment: StrategyDeployment, *, initial_account_size: Any,
                               current_balance: Any, current_equity: Any = None) -> dict[str, Any]:
    """Resolve one funded risk configuration using a single decimal-fraction contract.

    All persisted/API risk percentages are fractions: 1% == 0.01 and 2% == 0.02.
    Values are never auto-scaled from percent units because doing so could turn a genuine
    over-limit value into an apparently valid one. Rejections carry the same complete,
    credential-free diagnostic that is written to logs and the latest guard decision.
    """
    hard_max = FUNDED_HARD_MAX_RISK
    try:
        configuration = validate_funded_risk_configuration(deployment)
    except FundedRiskConfigError as exc:
        # Enrich static-plan failures with the actual runtime inputs. For a malformed
        # dynamic tier we can still identify which tier would have been selected from
        # the broker balance without authorizing it; this is diagnostics only.
        diagnostic = dict(exc.diagnostic)
        diagnostic.update({
            "initial_account_size": str(initial_account_size) if initial_account_size is not None else None,
            "current_balance": str(current_balance) if current_balance is not None else None,
            "current_equity": str(current_equity) if current_equity is not None else None,
        })
        if str(getattr(deployment, "funded_risk_mode", None) or "DYNAMIC").strip().upper() == RISK_DYNAMIC:
            try:
                diagnostic_initial = _strict_risk_decimal(initial_account_size, "initial_account_size")
                diagnostic_balance = _strict_risk_decimal(current_balance, "current_balance")
                candidate = resolve_dynamic_risk(
                    diagnostic_initial, diagnostic_balance, _snapshot_tiers(deployment)
                )
                diagnostic.update({
                    "dynamic_risk_tier": candidate.selected_tier_name,
                    "raw_requested_risk": str(candidate.requested_risk_percentage),
                    "normalized_requested_risk": str(candidate.requested_risk_percentage),
                    "account_return": str(candidate.account_return_percentage),
                })
            except Exception:
                # Do not replace the real configuration rejection with a diagnostic error.
                pass
        error = FundedRiskConfigError(str(exc), diagnostic)
        logger.warning("FUNDED_RISK_CONFIG_REJECTED %s", json.dumps(diagnostic, sort_keys=True, default=str))
        raise error from exc
    mode = configuration["risk_mode"]
    configured = configuration["configured_max_risk_pct"]
    fixed_raw = getattr(deployment, "funded_fixed_risk_pct", None)
    raw_tiers = configuration["risk_tiers"]
    diag: dict[str, Any] = {
        "deployment_id": str(getattr(deployment, "id", "")),
        "risk_mode": mode,
        "initial_account_size": str(initial_account_size) if initial_account_size is not None else None,
        "current_balance": str(current_balance) if current_balance is not None else None,
        "current_equity": str(current_equity) if current_equity is not None else None,
        "dynamic_risk_tier": None,
        "raw_requested_risk": str(fixed_raw) if mode == RISK_FIXED and fixed_raw is not None else None,
        "normalized_requested_risk": None,
        "configured_max_risk": str(configured),
        "hard_max_risk": str(hard_max),
        "effective_max_risk": None,
        "risk_unit": "DECIMAL_FRACTION",
        "validation_result": "REJECT",
        "validation_reason": None,
        "risk_tiers": [
            {"name": t.get("name"), "sort_order": t.get("sort_order"),
             "risk_percent_raw": str(t.get("risk_percent")),
             "min_account_return_pct": str(t.get("min_account_return_pct")) if t.get("min_account_return_pct") is not None else None,
             "max_account_return_pct": str(t.get("max_account_return_pct")) if t.get("max_account_return_pct") is not None else None,
             "is_active": bool(t.get("is_active", True))}
            for t in raw_tiers
        ],
        "backend_version": os.getenv("APP_VERSION") or os.getenv("BUILD_SHA") or os.getenv("GIT_COMMIT") or "unknown",
    }

    def reject(message: str, *, cause: Exception | None = None):
        diag["validation_result"] = "REJECT"
        diag["validation_reason"] = message
        logger.warning("FUNDED_RISK_CONFIG_VALIDATION %s", json.dumps(diag, sort_keys=True, default=str))
        error = FundedRiskConfigError(message, dict(diag))
        if cause is not None:
            raise error from cause
        raise error

    try:
        initial = _strict_risk_decimal(initial_account_size, "initial_account_size")
        balance = _strict_risk_decimal(current_balance, "current_balance")
        equity = _strict_risk_decimal(current_equity, "current_equity", allow_none=True)
    except ValueError as exc:
        reject(str(exc), cause=exc)
    diag["initial_account_size"] = str(initial)
    diag["current_balance"] = str(balance)
    diag["current_equity"] = None if equity is None else str(equity)
    if initial <= 0 or balance <= 0:
        reject("Funded risk resolution requires positive initial account size and current broker balance.")

    diag["effective_max_risk"] = str(min(configured, hard_max))

    account_return = None
    try:
        if mode == RISK_FIXED:
            requested = configuration["fixed_risk_pct"]
            account_return = (balance - initial) / initial   # shown and stored (NOT NULL) in both risk modes
        elif mode == "DYNAMIC":
            tiers = raw_tiers
            resolved = resolve_dynamic_risk(initial, balance, tiers)
            requested = _strict_risk_decimal(resolved.requested_risk_percentage, "dynamic_requested_risk")
            diag["dynamic_risk_tier"] = resolved.selected_tier_name
            account_return = resolved.account_return_percentage
            diag["account_return"] = str(account_return)
            diag["raw_requested_risk"] = str(resolved.requested_risk_percentage)
        else:
            reject(f"Unsupported funded risk mode {mode!r}; expected FIXED or DYNAMIC.")
    except (ValueError, InvalidOperation, TypeError) as exc:
        reject(str(exc), cause=exc)

    diag["normalized_requested_risk"] = str(requested)
    if requested <= 0:
        reject("Requested funded risk must be greater than 0%.")
    if requested > hard_max:
        reject((f"Requested funded risk {requested * 100:.4f}% exceeds the enforced "
                f"{hard_max * 100:.2f}% maximum."))
    diag["validation_result"] = "PASS"
    diag["validation_reason"] = "Risk configuration is within the 2.00% hard maximum."
    logger.info("FUNDED_RISK_CONFIG_VALIDATION %s", json.dumps(diag, sort_keys=True, default=str))
    return {"requested_risk_pct": requested, "configured_max_risk_pct": configured,
            "hard_max_risk_pct": hard_max, "effective_max_risk_pct": min(configured, hard_max),
            "risk_tier_name": diag.get("dynamic_risk_tier"), "account_return_pct": account_return, "diagnostic": diag}


def validate_risk_tiers(tiers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    active = sorted([dict(t) for t in tiers if bool(t.get("is_active", True))], key=lambda t: int(t.get("sort_order") or 0))
    if not active:
        raise ValueError("At least one active funded risk tier is required")
    orders = [int(t.get("sort_order") or 0) for t in active]
    if len(orders) != len(set(orders)):
        raise ValueError("Funded risk tier sort_order values must be unique")
    for i, tier in enumerate(active):
        risk = _d(tier.get("risk_percent"))
        if not risk.is_finite() or risk <= 0 or risk > Decimal("0.02"):
            raise ValueError(
                "Funded risk tier risk_percent must be > 0 and <= 2.00% "
                f"(tier={tier.get('name')!r}, persisted_value={tier.get('risk_percent')!r}, "
                "unit=DECIMAL_FRACTION)."
            )
        low = tier.get("min_account_return_pct")
        high = tier.get("max_account_return_pct")
        if low is not None and high is not None and _d(low) >= _d(high):
            raise ValueError(f"Invalid funded risk tier range: {tier.get('name')}")
        if i == 0 and low is not None:
            raise ValueError("First active funded risk tier must have an open lower bound")
        if i == len(active) - 1 and high is not None:
            raise ValueError("Last active funded risk tier must have an open upper bound")
        if i:
            prev_high = active[i - 1].get("max_account_return_pct")
            if prev_high is None or low is None or _d(prev_high) != _d(low):
                raise ValueError("Active funded risk tiers must have no gaps or overlaps")
    return active


async def validate_funded_profile_for_user(db: AsyncSession, profile_id: UUID, user_id: UUID):
    from ..funded_backtest.profile_versioning import profile_version_schema_ready
    if not await profile_version_schema_ready(db):
        raise ValueError("Funded Profile Manager migration 20270105_funded_profile_versions is not applied")
    profile = (await db.execute(
        select(FundedAccountProfile).where(
            FundedAccountProfile.id == profile_id,
            FundedAccountProfile.is_active.is_(True),
            or_(FundedAccountProfile.user_id == user_id, FundedAccountProfile.is_template.is_(True)),
        ).with_for_update(of=FundedAccountProfile)
    )).scalar_one_or_none()
    if profile is None:
        raise ValueError("Funded account profile not found, inactive, or not available to this user")
    phases = (await db.execute(select(FundedAccountPhase).where(FundedAccountPhase.profile_id == profile.id).order_by(FundedAccountPhase.sequence))).scalars().all()
    tiers = (await db.execute(select(FundedRiskTier).where(FundedRiskTier.profile_id == profile.id).order_by(FundedRiskTier.sort_order))).scalars().all()
    return profile, list(phases), list(tiers)


@dataclass
class FundedLiveGuardDecision:
    allowed_new_entry: bool
    reason: str | None
    guard_status: str
    balance: Decimal | None = None
    equity: Decimal | None = None
    free_margin: Decimal | None = None
    daily_floor: Decimal | None = None
    max_floor: Decimal | None = None
    remaining_daily_capacity: Decimal | None = None
    remaining_max_capacity: Decimal | None = None
    account_return_pct: Decimal = ZERO
    selected_risk_tier_name: str | None = None
    requested_risk_pct: Decimal = ZERO
    requested_risk_amount: Decimal = ZERO
    effective_risk_pct: Decimal = ZERO
    effective_risk_amount: Decimal = ZERO
    limiting_rule: str | None = None
    rule_date: Any = None
    rule_timezone: str | None = None
    phase_number: int | None = None
    # Entries are blocked only until a financial reference is verified again; the engine may run meanwhile.
    recoverable: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key, value in list(data.items()):
            if isinstance(value, Decimal):
                data[key] = str(value)
            elif hasattr(value, "isoformat"):
                data[key] = value.isoformat()
        return data


async def _state_for_update(db: AsyncSession, deployment_id) -> FundedLiveState | None:
    return (await db.execute(select(FundedLiveState).where(FundedLiveState.deployment_id == deployment_id))).scalar_one_or_none()


async def _open_positions_count(db: AsyncSession, deployment_id) -> int:
    return int((await db.execute(select(func.count(LivePosition.id)).where(LivePosition.deployment_id == deployment_id, LivePosition.status == "OPEN"))).scalar_one() or 0)


async def _get_daily_snapshot(db: AsyncSession, deployment_id, rule_date) -> FundedLiveDailySnapshot | None:
    return (await db.execute(select(FundedLiveDailySnapshot).where(
        FundedLiveDailySnapshot.deployment_id == deployment_id,
        FundedLiveDailySnapshot.rule_date == rule_date,
    ))).scalar_one_or_none()


async def _finalize_previous_day(db: AsyncSession, deployment: StrategyDeployment, state: FundedLiveState, now: datetime) -> None:
    if state.rule_date is None:
        return
    snap = await _get_daily_snapshot(db, deployment.id, state.rule_date)
    if snap is None:
        return
    snap.end_balance = state.last_balance
    snap.end_equity = state.last_equity
    snap.day_realized_pnl = _d(state.last_balance) - _d(snap.start_balance)
    snap.day_unrealized_pnl = _d(state.last_equity) - _d(state.last_balance)
    snap.day_total_pnl = _d(state.last_equity) - _d(snap.start_equity)
    cfg = _funded_rule_config(deployment)
    try:
        snap.qualifying_day = qualifies_trading_day(
            day_closed_profit=snap.day_realized_pnl,
            trades_count=snap.trades_count,
            account_size=state.initial_account_size,
            mode=cfg.get("qualifying_day_mode") or "ANY_TRADE_DAY",
            minimum_profit_pct=cfg.get("minimum_qualifying_day_profit_pct") or _payout_config(deployment).get("qualifying_day_minimum_profit_pct"),
        )
    except ValueError:
        snap.qualifying_day = False
    if snap.trades_count > 0:
        state.trading_days = int(state.trading_days or 0) + 1
    if snap.qualifying_day:
        state.qualifying_days = int(state.qualifying_days or 0) + 1
    snap.state = "FINAL"


async def _ensure_state(db: AsyncSession, deployment: StrategyDeployment, broker: dict[str, Any], now: datetime,
                        account_state: FundedBrokerAccountState | None = None) -> FundedLiveState:
    """Maintain the deployment guard projection from the account-level verified state.

    The account row is the financial authority. This deployment-scoped row is retained
    for existing UI/risk calculations, but it is never initialized from an unverified
    current broker balance or from a client-selected attach mode.

    A follower account has no deployment row of its own, so its projection is built from its account
    state for this evaluation only and is never stored (the stored row belongs to the primary account).
    """
    follower = _is_follower(deployment)
    state = None if follower else await _state_for_update(db, deployment.id)
    if account_state is None:
        account_state = (await db.execute(select(FundedBrokerAccountState).where(
            FundedBrokerAccountState.broker_account_id == deployment.broker_account_id
        ))).scalar_one_or_none()
    if account_state is None or account_state.status not in {"ACTIVE", "TARGET_PENDING_QUALIFICATION"}:
        status = account_state.status if account_state is not None else "UNASSIGNED"
        raise ValueError(f"Funded account initialization is not verified (account state: {status})")

    from .funded_account_state_service import rule_date_for
    rule_date, tz_name, reset_text = _rule_clock(deployment, now)
    account_rule_date = rule_date_for(now, account_state.rule_timezone, account_state.daily_reset_time)
    stale_after = int(getattr(settings, "live_account_snapshot_stale_seconds", 300) or 300)
    snap_at = account_state.broker_snapshot_at
    if account_state.daily_rule_date != account_rule_date:
        raise ValueError(f"Funded daily baseline for {account_rule_date.isoformat()} is not reconciled")
    if snap_at is None or (now - (snap_at if snap_at.tzinfo else snap_at.replace(tzinfo=timezone.utc))).total_seconds() > stale_after:
        raise ValueError("Funded account's verified broker snapshot is stale")

    profile = _snapshot_profile(deployment)
    initial = _d(account_state.initial_account_size)
    balance = _d(account_state.last_verified_balance)
    equity = _d(account_state.last_verified_equity)
    day_balance = _d(account_state.daily_baseline_balance)
    day_equity = _d(account_state.daily_baseline_equity)
    high_balance = _d(account_state.high_water_balance, str(initial))
    high_equity = _d(account_state.high_water_equity, str(initial))
    # START_OF_DAY_BALANCE never uses reset-time equity, which can be unknown when a position spans the reset.
    from .funded_daily_rule import daily_mode
    equity_basis = daily_mode(deployment.funded_profile_snapshot, _funded_rule_config(deployment).get("daily_drawdown_mode")) != "START_OF_DAY_BALANCE"
    if initial <= 0 or day_balance <= 0 or (equity_basis and day_equity <= 0) or balance <= 0 or equity <= 0:
        raise ValueError("Verified funded account financial state is incomplete")
    report_start_equity = day_equity if day_equity > 0 else equity  # audit row only, as in _update_daily_snapshot
    day_equity = day_equity if day_equity > 0 else None

    if state is None:
        state = FundedLiveState(
            deployment_id=deployment.id,
            guard_status="READY",
            rule_date=rule_date,
            rule_timezone=tz_name,
            daily_reset_time=reset_text,
            initial_account_size=initial,
            phase_number=deployment.funded_phase_number,
            phase_start_balance=_d(account_state.phase_start_balance, str(initial)),
            phase_start_equity=_d(account_state.phase_start_equity, str(initial)),
            day_start_balance=day_balance,
            day_start_equity=day_equity,
            high_water_balance=high_balance,
            high_water_equity=high_equity,
            last_balance=balance,
            last_equity=equity,
            trading_days=int(account_state.trading_days or 0),
            qualifying_days=int(account_state.qualifying_days or 0),
            warning_state_json={},
        )
        if follower:
            return state
        db.add(state)
        await db.flush()
        db.add(FundedLiveDailySnapshot(
            deployment_id=deployment.id,
            rule_date=rule_date,
            start_balance=day_balance,
            start_equity=report_start_equity,
            peak_balance=balance,
            peak_equity=equity,
            low_equity=equity,
        ))
        await add_funded_event(db, deployment, "FUNDED_GUARD_INITIALIZED", "Funded live guard initialized from verified broker account state",
                               metadata={"rule_date": rule_date.isoformat(), "rule_timezone": tz_name, "source": "FUNDED_BROKER_ACCOUNT_STATE"})
    else:
        if state.rule_date != rule_date:
            await _finalize_previous_day(db, deployment, state, now)
            state.rule_date = rule_date
            state.rule_timezone = tz_name
            state.daily_reset_time = reset_text
            state.day_start_balance = day_balance
            state.day_start_equity = day_equity
            state.warning_state_json = {k: v for k, v in dict(state.warning_state_json or {}).items() if str(k).startswith("MAX_")}
            # One report row per rule date: an existing row for this date is restarted, never duplicated.
            day_row = await _get_daily_snapshot(db, deployment.id, rule_date)
            if day_row is None:
                day_row = FundedLiveDailySnapshot(deployment_id=deployment.id, rule_date=rule_date)
                db.add(day_row)
            day_row.start_balance, day_row.start_equity = day_balance, report_start_equity
            day_row.peak_balance, day_row.peak_equity, day_row.low_equity = balance, equity, equity
            await add_funded_event(db, deployment, "FUNDED_RULE_DAY_STARTED", "Funded rule day baseline reconciled from broker history",
                                   metadata={"rule_date": rule_date.isoformat(), "rule_timezone": tz_name, "daily_reset_time": reset_text})
        # Account-wide historical references and trading-day counters win over any
        # deployment-local projection, preserving shared-account semantics.
        state.high_water_balance = max(_d(state.high_water_balance, str(initial)), high_balance)
        state.high_water_equity = max(_d(state.high_water_equity, str(initial)), high_equity)
        state.trading_days = int(account_state.trading_days or 0)
        state.qualifying_days = int(account_state.qualifying_days or 0)
    return state

async def _update_daily_snapshot(db: AsyncSession, deployment: StrategyDeployment, state: FundedLiveState, balance: Decimal, equity: Decimal) -> None:
    if _is_follower(deployment):
        return
    snap = await _get_daily_snapshot(db, deployment.id, state.rule_date)
    if snap is None:
        snap = FundedLiveDailySnapshot(
            deployment_id=deployment.id,
            rule_date=state.rule_date,
            start_balance=state.day_start_balance or balance,
            start_equity=state.day_start_equity or equity,
        )
        db.add(snap)
    snap.end_balance = balance
    snap.end_equity = equity
    snap.peak_balance = max(_d(snap.peak_balance, str(balance)), balance)
    snap.peak_equity = max(_d(snap.peak_equity, str(equity)), equity)
    if snap.low_equity is None:
        snap.low_equity = equity
    else:
        snap.low_equity = min(_d(snap.low_equity), equity)
    snap.day_realized_pnl = balance - _d(snap.start_balance)
    snap.day_unrealized_pnl = equity - balance
    snap.day_total_pnl = equity - _d(snap.start_equity)
    dd = max(ZERO, _d(snap.peak_equity, str(equity)) - equity)
    snap.daily_drawdown_amount = dd
    snap.daily_drawdown_pct = ZERO if _d(snap.peak_equity) <= 0 else dd / _d(snap.peak_equity)


async def _phase_and_payout_status(db: AsyncSession, deployment: StrategyDeployment, state: FundedLiveState, now: datetime) -> None:
    profile = _snapshot_profile(deployment)
    challenge = str(profile.get("challenge_type") or "CUSTOM").upper()
    balance = _d(state.last_balance)
    initial = _d(state.initial_account_size)
    phase = _phase_config(deployment)
    if phase:
        target_pct = phase.get("profit_target_pct")
        target_required = bool(phase.get("profit_target_required", True))
        if target_required and target_pct is not None:
            base = _d(state.phase_start_balance, str(initial))
            state.target_balance = base * (ONE + _d(target_pct))
            denom = max(Decimal("0.00000001"), state.target_balance - base)
            state.target_progress_pct = max(ZERO, min(ONE, (balance - base) / denom))
            if balance >= state.target_balance and state.target_reached_at is None:
                state.target_reached_at = now
                await add_funded_event(db, deployment, "FUNDED_TARGET_REACHED", "Funded phase target reached", metadata={"balance": str(balance), "target_balance": str(state.target_balance), "phase": state.phase_number})
        else:
            state.target_progress_pct = ONE
        required_days = int(phase.get("minimum_trading_days") or 0)
        mode = str(phase.get("qualifying_day_mode") or "ANY_TRADE_DAY").upper()
        completed = int(state.qualifying_days if mode == "MIN_PROFIT_DAY" else state.trading_days)
        target_ok = (not target_required) or (state.target_balance is not None and balance >= state.target_balance)
        if target_ok and completed >= required_days and state.guard_status not in {"FAILED", "BLOCKED", "PASS_READY", "AWAITING_PROVIDER_TRANSITION"}:
            state.guard_status = "PASS_READY"
            state.guard_reason = "Phase pass conditions satisfied; waiting for explicit provider phase transition"
            deployment.auto_trade_enabled = False
            if deployment.status == "RUNNING":
                deployment.status = "PAUSED"
            await add_funded_event(db, deployment, "FUNDED_PHASE_PASS_READY", "Funded phase is ready to pass", message=state.guard_reason, metadata={"phase": state.phase_number, "trading_days": state.trading_days, "qualifying_days": state.qualifying_days})
        return

    if challenge != "INSTANT" or _is_follower(deployment):
        return   # payout history is kept per deployment for the primary account only
    payout = _payout_config(deployment)
    if not payout:
        return
    profit = max(ZERO, balance - initial)
    target = _d(payout.get("profit_target_amount")) if payout.get("profit_target_amount") is not None else initial * _d(payout.get("profit_target_pct"))
    minimum_payout = _d(payout.get("minimum_payout_amount"))
    req_trading = int(payout.get("minimum_trading_days") or 0)
    req_qualifying = int(payout.get("minimum_qualifying_profitable_days") or 0)
    snaps = (await db.execute(select(FundedLiveDailySnapshot).where(FundedLiveDailySnapshot.deployment_id == deployment.id))).scalars().all()
    positive = [_d(s.day_realized_pnl) for s in snaps if _d(s.day_realized_pnl) > 0]
    best = max(positive, default=ZERO)
    consistency_ok = True
    consistency_pct = ZERO
    if payout.get("consistency_rule_enabled"):
        maximum = payout.get("consistency_maximum_pct")
        if maximum is None:
            consistency_ok = False
        else:
            c = evaluate_consistency(best, positive, maximum)
            consistency_ok = bool(c["satisfied"])
            consistency_pct = _d(c["consistency_pct"])
    eligible = (
        state.guard_status not in {"FAILED", "BLOCKED"}
        and (target <= 0 or profit >= target)
        and (minimum_payout <= 0 or profit >= minimum_payout)
        and int(state.trading_days or 0) >= req_trading
        and int(state.qualifying_days or 0) >= req_qualifying
        and consistency_ok
    )
    if eligible and state.payout_eligible_at is None:
        state.payout_eligible_at = now
        state.guard_status = "PAYOUT_ELIGIBLE"
        await add_funded_event(db, deployment, "FUNDED_PAYOUT_ELIGIBLE", "Funded account is payout eligible", metadata={"profit": str(profit), "consistency_pct": str(consistency_pct)})
    if state.payout_eligible_at is not None:
        wait_days = int(payout.get("payout_waiting_calendar_days") or 0)
        ready_at = state.payout_eligible_at + timedelta(days=wait_days)
        if now >= ready_at and state.payout_ready_at is None and state.guard_status not in {"FAILED", "BLOCKED"}:
            state.payout_ready_at = ready_at
            state.guard_status = "PAYOUT_READY"
            await add_funded_event(db, deployment, "FUNDED_PAYOUT_READY", "Funded account payout is ready", metadata={"ready_at": ready_at.isoformat()})


async def _warning_events(db: AsyncSession, deployment: StrategyDeployment, state: FundedLiveState) -> None:
    warnings = dict(state.warning_state_json or {})
    cfg = _funded_rule_config(deployment)
    pairs = [
        ("DAILY", _d(cfg.get("daily_drawdown_pct")), state.remaining_daily_capacity, state.daily_floor, state.day_start_equity),
        ("MAX", _d(cfg.get("max_drawdown_pct")), state.remaining_max_capacity, state.max_loss_floor, state.initial_account_size),
    ]
    for label, pct, remaining, floor, reference in pairs:
        if pct <= 0 or remaining is None or floor is None or reference is None:
            continue
        allowance = max(ZERO, _d(reference) - _d(floor))
        if allowance <= 0:
            continue
        used_pct = ONE - max(ZERO, min(ONE, _d(remaining) / allowance))
        for threshold in (Decimal("0.50"), Decimal("0.75"), Decimal("0.90")):
            key = f"{label}_{int(threshold * 100)}"
            if used_pct >= threshold and not warnings.get(key):
                warnings[key] = True
                await add_funded_event(db, deployment, f"FUNDED_{label}_DD_WARNING", f"Funded {label.lower()} drawdown warning", severity="WARNING", metadata={"used_pct": str(used_pct), "threshold": str(threshold), "remaining_capacity": _json_number(remaining)})
    state.warning_state_json = warnings


async def evaluate_funded_guard(
    db: AsyncSession,
    deployment: StrategyDeployment,
    *,
    signal_id: UUID | None = None,
    purpose: str = "ENTRY",
    max_age_seconds: int = DEFAULT_BROKER_STATE_MAX_AGE_SECONDS,
    persist_decision: bool = True,
    auto_pause_on_breach: bool = True,
) -> FundedLiveGuardDecision:
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() != POLICY_FUNDED:
        return FundedLiveGuardDecision(True, None, "STANDARD")
    if _is_follower(deployment):
        persist_decision = False   # stored decisions are the primary's; a follower's goes to its dispatch row
    if not deployment.broker_account_id:
        return FundedLiveGuardDecision(False, "Funded deployment has no broker account", "BLOCKED")
    broker_row = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    if broker_row is None:
        return FundedLiveGuardDecision(False, "Funded broker account not found", "BLOCKED")
    broker = broker_funded_state(broker_row, max_age_seconds=max_age_seconds)
    if broker.get("equity") is None:
        broker = await _with_verified_account_equity(db, deployment.broker_account_id, broker, max_age_seconds)
    profile = _snapshot_profile(deployment)
    profile_currency = str(profile.get("account_currency") or "USD").upper()
    now = datetime.now(timezone.utc)
    account_state = (await db.execute(select(FundedBrokerAccountState).where(
        FundedBrokerAccountState.broker_account_id == deployment.broker_account_id
    ))).scalar_one_or_none()
    history_verified = False
    if account_state is not None:
        from .funded_account_state_service import account_history_verified
        history_verified = await account_history_verified(db, account_state)
    # One comparison, computed once, shared by every check below and by the persisted decision.
    reconciliation = snapshot_reconciliation(account_state, broker)
    broker = authoritative_observation(account_state, broker, reconciliation, max_age_seconds=max_age_seconds) or broker
    current_rule_day = None
    if account_state is not None:
        from .funded_account_state_service import rule_date_for
        try:
            current_rule_day = rule_date_for(now, account_state.rule_timezone, account_state.daily_reset_time)
        except Exception:
            current_rule_day = None

    fail_reason = None
    fail_status = "BLOCKED"
    recoverable = False
    if account_state is not None and str(account_state.user_id) != str(deployment.user_id):
        fail_reason = "Funded broker account state ownership does not match this deployment"
    elif account_state is not None and str(account_state.profile_id) != str(deployment.funded_profile_id):
        fail_reason = "Funded broker account is assigned to a different funded profile"
    elif account_state is not None and int(account_state.phase_number or 1) != int(deployment.funded_phase_number or 1):
        fail_reason = "Funded broker account is assigned to a different funded phase"
    elif broker_row.status != "CONNECTED":
        fail_reason = "Funded broker is not CONNECTED"
    elif not broker.get("fresh"):
        fail_reason = "Funded broker balance/equity is stale; fresh broker sync is required"
        recoverable = True
    elif broker.get("balance") is None or _d(broker.get("balance")) <= 0:
        fail_reason = "Valid positive broker balance is required for funded trading"
    elif broker.get("equity") is None or _d(broker.get("equity")) <= 0:
        fail_reason = "Valid positive broker equity is required for funded trading"
    elif not broker.get("currency"):
        fail_reason = "Broker account currency is unavailable for funded compatibility validation"
    elif str(broker.get("currency")).upper() != profile_currency:
        fail_reason = f"Broker currency {broker.get('currency')} does not match funded profile currency {profile_currency}"
    elif account_state is None:
        fail_reason = "Funded broker account has no verified account-level initialization state"
    # Trading-day / qualifying-day history is a funded-program progress metric, not
    # an input to drawdown or position-risk authorization. Its verification state is
    # reported independently as VERIFIED/UNVERIFIED and must never block entries by
    # itself. Financial delta reconciliation remains a hard gate below via
    # broker_sync_pending and snapshot_reconciliation().
    elif account_state.status not in {"ACTIVE", "TARGET_PENDING_QUALIFICATION"}:
        init_status = str((deployment.funded_initialization_json or {}).get("status") or "INITIALIZING").upper()
        fail_reason = f"Funded account initialization is not ready (account state {account_state.status}; initialization {init_status})"
        recoverable = account_state.status == "DAY_PAUSED"
    # The specific financial causes come before the generic observation comparison: when the funded
    # state refused the latest observation for one of these reasons, report that reason itself.
    elif (account_state.qualification_json or {}).get("broker_sync_pending"):
        fail_reason = "Funded broker balance changed without verified delta-history reconciliation: " + str(
            (account_state.qualification_json or {}).get("broker_sync_pending"))
        recoverable = True
    elif current_rule_day is None:
        fail_reason = "Funded rule timezone/daily reset could not be resolved"
    elif account_state.daily_rule_date != current_rule_day:
        fail_reason = f"Funded daily baseline for {current_rule_day.isoformat()} has not been reconciled from broker history"
        recoverable = True
    elif not reconciliation["reconciled"]:
        fail_reason = unreconciled_reason(reconciliation)
        recoverable = True
    elif str((deployment.funded_initialization_json or {}).get("status") or "").upper() != "READY":
        fail_reason = ("Funded deployment initialization is not READY: " +
                       str((deployment.funded_initialization_json or {}).get("status") or "UNKNOWN"))
    else:
        snap_at = account_state.broker_snapshot_at
        if snap_at is None or (now - (snap_at if snap_at.tzinfo else snap_at.replace(tzinfo=timezone.utc))).total_seconds() > max_age_seconds:
            fail_reason = "Funded account's authoritative broker snapshot is stale"
            recoverable = True
    log_reconciliation(reconciliation, deployment_id=deployment.id, purpose=purpose,
                       entry_eligibility="BLOCKED" if fail_reason else "ALLOWED", blocking_reason=fail_reason,
                       assignment_id=getattr(account_state, "id", None))
    if fail_reason:
        decision = FundedLiveGuardDecision(False, fail_reason, fail_status, balance=broker.get("balance"), equity=broker.get("equity"), free_margin=broker.get("free_margin"), recoverable=recoverable)
        existing_state = None if _is_follower(deployment) else await _state_for_update(db, deployment.id)
        if existing_state is not None and str(existing_state.guard_status or "").upper() not in {
                "FAILED", "PASS_READY", "AWAITING_PROVIDER_TRANSITION"}:
            existing_state.guard_status = "BLOCKED"
            existing_state.guard_reason = fail_reason
            existing_state.last_evaluated_at = datetime.now(timezone.utc)
        # Missing or unverified data blocks this entry only: status, Auto Runner and the user's Auto Trade
        # choice stay as they are, so candles and signals continue. A finished phase stops the engine.
        if (auto_pause_on_breach and purpose.upper() in {"SYNC", "ENTRY", "START"}
                and account_state is not None and account_state.status in TERMINAL_ACCOUNT_STATES):
            deployment.auto_trade_enabled = False
            if deployment.status == "RUNNING":
                deployment.status = "PAUSED"
        if persist_decision:
            db.add(FundedLiveRiskDecision(deployment_id=deployment.id, signal_id=signal_id, balance=broker.get("balance"), equity=broker.get("equity"), allowed=False, reason=fail_reason, metadata_json={"purpose": purpose, "broker_state_age_seconds": _json_number(broker.get("age_seconds")), "financial_reconciliation": {k: v for k, v in reconciliation.items() if k != "reconciled"}}))
            await add_funded_event(db, deployment, "FUNDED_BROKER_STATE_STALE", "Funded broker state is not safe for entry", message=fail_reason, severity="WARNING")
        return decision

    balance = _d(broker["balance"])
    equity = _d(broker["equity"])
    state = await _ensure_state(db, deployment, broker, now, account_state=account_state)
    cfg = _funded_rule_config(deployment)
    if cfg.get("daily_drawdown_pct") is None or cfg.get("daily_drawdown_mode") is None:
        reason = "Funded profile does not define a daily drawdown rule for the active stage"
        return FundedLiveGuardDecision(False, reason, "BLOCKED", balance=balance, equity=equity)
    if cfg.get("max_drawdown_pct") is None or cfg.get("max_drawdown_mode") is None:
        reason = "Funded profile does not define a maximum drawdown rule for the active stage"
        return FundedLiveGuardDecision(False, reason, "BLOCKED", balance=balance, equity=equity)

    state.last_balance = balance
    state.last_equity = equity
    state.last_free_margin = broker.get("free_margin")
    state.high_water_balance = max(_d(state.high_water_balance, str(balance)), balance)
    state.high_water_equity = max(_d(state.high_water_equity, str(equity)), equity)
    state.last_evaluated_at = now
    from .funded_daily_rule import daily_mode, live_daily_floor
    day_mode = daily_mode(deployment.funded_profile_snapshot, cfg.get("daily_drawdown_mode"))
    state.daily_floor = live_daily_floor(
        day_mode, initial_balance=state.initial_account_size,
        start_balance=state.day_start_balance, start_equity=state.day_start_equity,
        drawdown_pct=cfg.get("daily_drawdown_pct"),
    )
    state.max_loss_floor = calculate_max_loss_floor(
        cfg.get("max_drawdown_mode"), initial_balance=state.initial_account_size,
        high_water_balance=state.high_water_balance, high_water_equity=state.high_water_equity,
        drawdown_pct=cfg.get("max_drawdown_pct"),
    )
    # New-entry capacity uses the stricter of the observed rule-day floor and the floor implied by the
    # broker's verified day P&L (balance - todayNet); breach detection below keeps state.daily_floor.
    from .funded_daily_capacity import broker_day_baseline, entry_daily_floor
    try:
        day_baseline = broker_day_baseline(broker_row.metadata_json, tz_name=state.rule_timezone,
                                           reset_text=state.daily_reset_time, now=now)
    except ValueError:
        day_baseline = None
    entry_floor, _floor_source = entry_daily_floor(
        mode=day_mode, initial_balance=state.initial_account_size,
        drawdown_pct=cfg.get("daily_drawdown_pct"), observed_floor=state.daily_floor, broker_baseline=day_baseline)
    state.remaining_daily_capacity = remaining_loss_capacity(equity, entry_floor)
    state.remaining_max_capacity = remaining_loss_capacity(equity, state.max_loss_floor)
    await _update_daily_snapshot(db, deployment, state, balance, equity)

    breach = None
    if equity <= _d(state.daily_floor):
        breach = "DAILY_DD"
    elif equity <= _d(state.max_loss_floor):
        breach = "MAX_DD"
    if breach:
        first_breach = state.failed_at is None or str(state.guard_status or "").upper() != "FAILED"
        state.guard_status = "FAILED"
        state.guard_reason = f"Funded {breach} floor breached by broker equity"
        state.failed_at = state.failed_at or now
        if auto_pause_on_breach:
            deployment.auto_trade_enabled = False
            if deployment.status == "RUNNING":
                deployment.status = "PAUSED"
        if first_breach:
            await add_funded_event(db, deployment, f"FUNDED_{breach}_BREACHED", "Funded account drawdown rule breached", message=state.guard_reason, severity="ERROR", metadata={"equity": str(equity), "daily_floor": _json_number(state.daily_floor), "max_floor": _json_number(state.max_loss_floor)})
        decision = FundedLiveGuardDecision(False, state.guard_reason, "FAILED", balance, equity, broker.get("free_margin"), state.daily_floor, state.max_loss_floor, state.remaining_daily_capacity, state.remaining_max_capacity, rule_date=state.rule_date, rule_timezone=state.rule_timezone, phase_number=state.phase_number)
    else:
        risk_config = None
        try:
            risk_config = resolve_funded_risk_config(
                deployment, initial_account_size=state.initial_account_size,
                current_balance=balance, current_equity=equity,
            )
            requested_pct = risk_config["requested_risk_pct"]
            configured_max = risk_config["configured_max_risk_pct"]
            hard_max_risk = risk_config["hard_max_risk_pct"]
            tier_name = risk_config.get("risk_tier_name")
            account_return = risk_config.get("account_return_pct")
            risk_diagnostic = risk_config.get("diagnostic") or {}
            match = next((t for t in _snapshot_tiers(deployment) if str(t.get("name")) == str(tier_name)), None)
            tier_order = int((match or {}).get("sort_order") or 0) or None
        except (ValueError, InvalidOperation) as exc:
            state.guard_status = "BLOCKED"
            state.guard_reason = str(exc)
            deployment.auto_trade_enabled = False
            diagnostic = getattr(exc, "diagnostic", None) or {
                "deployment_id": str(deployment.id),
                "risk_mode": str(deployment.funded_risk_mode or "DYNAMIC").upper(),
                "raw_requested_risk": str(deployment.funded_fixed_risk_pct) if deployment.funded_fixed_risk_pct is not None else None,
                "normalized_requested_risk": None,
                "configured_max_risk": str(deployment.funded_configured_max_risk_pct) if deployment.funded_configured_max_risk_pct is not None else str(FUNDED_HARD_MAX_RISK),
                "dynamic_risk_tier": None,
                "risk_tiers": _snapshot_tiers(deployment),
                "initial_account_size": str(state.initial_account_size),
                "current_balance": str(balance), "current_equity": str(equity),
                "risk_unit": "DECIMAL_FRACTION", "hard_max_risk": str(FUNDED_HARD_MAX_RISK),
                "effective_max_risk": None,
                "validation_result": "REJECT", "validation_reason": str(exc),
                "backend_version": os.getenv("APP_VERSION") or os.getenv("BUILD_SHA") or os.getenv("GIT_COMMIT") or "unknown",
            }
            logger.warning("FUNDED_RISK_CONFIG_REJECTED deployment=%s diagnostic=%s", deployment.id,
                           json.dumps(diagnostic, sort_keys=True, default=str))
            decision = FundedLiveGuardDecision(False, state.guard_reason, "BLOCKED", balance, equity,
                                               broker.get("free_margin"), state.daily_floor, state.max_loss_floor,
                                               state.remaining_daily_capacity, state.remaining_max_capacity,
                                               rule_date=state.rule_date, rule_timezone=state.rule_timezone,
                                               phase_number=state.phase_number)
            if persist_decision:
                db.add(FundedLiveRiskDecision(deployment_id=deployment.id, signal_id=signal_id,
                    balance=balance, equity=equity, allowed=False, reason=state.guard_reason,
                    metadata_json={"purpose": purpose, "risk_diagnostic": diagnostic}))
            return decision
        er = apply_effective_risk_guard(
            current_balance=balance,
            requested_risk_percentage=requested_pct,
            remaining_daily_capacity=state.remaining_daily_capacity,
            remaining_max_capacity=state.remaining_max_capacity,
            configured_max_risk=min(configured_max, hard_max_risk),
            safety_buffer_percentage=_d(deployment.funded_safety_buffer_pct),
        )
        if er.effective_risk_percentage > hard_max_risk:
            raise ValueError("Effective funded risk exceeded the enforced 2.00% maximum")
        state.account_return_pct = account_return
        state.selected_risk_tier_name = tier_name
        state.selected_risk_tier_sort_order = tier_order
        state.requested_risk_pct = er.requested_risk_percentage
        state.requested_risk_amount = er.requested_risk_amount
        state.effective_risk_pct = er.effective_risk_percentage
        state.effective_risk_amount = er.effective_risk_amount
        state.limiting_rule = er.limiting_rule
        # BLOCKED can be transient (for example stale broker state). Once a fresh
        # authoritative broker state is valid again, allow the guard to recover.
        # FAILED/PASS_READY/provider-transition states are intentionally terminal
        # until explicit lifecycle action.
        if str(state.guard_status or "").upper() not in {"FAILED", "PASS_READY", "AWAITING_PROVIDER_TRANSITION"}:
            state.guard_status = "RUNNING" if deployment.status == "RUNNING" else "READY"
            state.guard_reason = None
        if er.effective_risk_amount <= 0:
            state.guard_status = "BLOCKED"
            state.guard_reason = "No funded loss capacity remains for a new entry"
        elif er.limiting_rule and purpose.upper() in {"ENTRY", "START"}:
            await add_funded_event(db, deployment, "FUNDED_RISK_REDUCED", "Funded guard reduced requested trade risk", severity="WARNING", metadata={"requested_risk_amount": str(er.requested_risk_amount), "effective_risk_amount": str(er.effective_risk_amount), "limiting_rule": er.limiting_rule})
        await _warning_events(db, deployment, state)
        await _phase_and_payout_status(db, deployment, state, now)
        allowed = state.guard_status not in BLOCKING_GUARD_STATES and er.effective_risk_amount > 0
        decision = FundedLiveGuardDecision(
            allowed, state.guard_reason if not allowed else None, state.guard_status,
            balance, equity, broker.get("free_margin"), state.daily_floor, state.max_loss_floor,
            state.remaining_daily_capacity, state.remaining_max_capacity, account_return, tier_name,
            er.requested_risk_percentage, er.requested_risk_amount, er.effective_risk_percentage,
            er.effective_risk_amount, er.limiting_rule, state.rule_date, state.rule_timezone, state.phase_number,
        )

    # The same deployment-scoped eligibility projection used by the API/UI is the
    # final runtime gate. This prevents a guard calculation from authorizing an entry
    # while the authoritative account snapshot, history, lifecycle or persisted
    # initialization state would still make the UI report BLOCKED.
    runtime_eligibility = None
    if decision.allowed_new_entry:
        from types import SimpleNamespace
        projected_risk_decision = SimpleNamespace(
            allowed=True, reason=None, balance=decision.balance, equity=decision.equity,
            evaluated_at=now,
        )
        runtime_eligibility = build_entry_eligibility(
            deployment=deployment,
            account_state=account_state,
            broker_row=broker_row,
            broker=broker,
            guard_state=state,
            history_verified=history_verified,
            latest_risk_decision=projected_risk_decision,
            now=now,
        )
        if not runtime_eligibility.get("allowed"):
            block_reasons = runtime_eligibility.get("reasons") or ["Funded entry eligibility is not verified."]
            final_reason = str(block_reasons[0])
            state.guard_status = "BLOCKED"
            state.guard_reason = final_reason
            state.last_evaluated_at = now
            decision = FundedLiveGuardDecision(
                False, final_reason, "BLOCKED", decision.balance, decision.equity,
                decision.free_margin, decision.daily_floor, decision.max_floor,
                decision.remaining_daily_capacity, decision.remaining_max_capacity,
                decision.account_return_pct, decision.selected_risk_tier_name,
                decision.requested_risk_pct, decision.requested_risk_amount,
                decision.effective_risk_pct, decision.effective_risk_amount,
                decision.limiting_rule, decision.rule_date, decision.rule_timezone,
                decision.phase_number,
            )

    if persist_decision:
        db.add(FundedLiveRiskDecision(
            deployment_id=deployment.id,
            signal_id=signal_id,
            balance=decision.balance,
            equity=decision.equity,
            daily_floor=decision.daily_floor,
            max_floor=decision.max_floor,
            remaining_daily_capacity=decision.remaining_daily_capacity,
            remaining_max_capacity=decision.remaining_max_capacity,
            risk_mode=deployment.funded_risk_mode,
            risk_tier=decision.selected_risk_tier_name,
            requested_risk_pct=decision.requested_risk_pct,
            requested_risk_amount=decision.requested_risk_amount,
            effective_risk_pct=decision.effective_risk_pct,
            effective_risk_amount=decision.effective_risk_amount,
            limiting_rule=decision.limiting_rule,
            allowed=decision.allowed_new_entry,
            reason=decision.reason,
            metadata_json={"purpose": purpose, "rule_date": str(decision.rule_date), "rule_timezone": decision.rule_timezone,
                       "risk_diagnostic": risk_config.get("diagnostic") if "risk_config" in locals() else None,
                       "entry_eligibility": runtime_eligibility,
                       "financial_observation": {"snapshot_id": reconciliation.get("funded_last_verified_snapshot_id"),
                                                 "snapshot_at": reconciliation.get("funded_last_verified_at"),
                                                 "reconciliation_status": reconciliation.get("status")}},
        ))
        if not decision.allowed_new_entry and decision.guard_status not in {"FAILED", "PASS_READY"}:
            await add_funded_event(db, deployment, "FUNDED_ENTRY_BLOCKED", "Funded guard blocked a new entry", message=decision.reason, severity="WARNING", metadata={"purpose": purpose})
    return decision


def build_entry_eligibility(*, deployment: StrategyDeployment, account_state: FundedBrokerAccountState | None,
                             broker_row: BrokerAccount | None, broker: dict[str, Any] | None,
                             guard_state: FundedLiveState | None, history_verified: bool,
                             latest_risk_decision: FundedLiveRiskDecision | None,
                             now: datetime | None = None) -> dict[str, Any]:
    """One deployment-scoped entry eligibility projection shared by all funded UI panels.

    Account lifecycle ACTIVE is necessary but never sufficient: the deployment guard,
    the exact broker financial observation, financial delta reconciliation and latest
    persisted risk decision must all agree before entries are authorized. Historical
    trading-day qualification is informational and may remain UNVERIFIED without
    blocking risk authorization; broker_sync_pending remains a hard financial gate.
    """
    now = now or datetime.now(timezone.utc)
    reasons: list[str] = []
    guard_status = str(guard_state.guard_status or "NOT_INITIALIZED").upper() if guard_state is not None else "NOT_INITIALIZED"
    lifecycle_status = str(account_state.status) if account_state is not None else "NOT_INITIALIZED"
    if account_state is None or lifecycle_status not in {"ACTIVE", "TARGET_PENDING_QUALIFICATION"}:
        reasons.append(f"Funded account lifecycle status is {lifecycle_status}.")
    if broker_row is None or str(broker_row.status or "").upper() != "CONNECTED":
        reasons.append("Funded broker account is not connected.")
    # Do not block risk authorization merely because optional historical trading-day
    # qualification could not be reconstructed. `history_verified` is still exposed
    # below so the UI can show UNVERIFIED. A broker balance/equity delta that is not
    # reconciled is a different, safety-critical condition and remains blocked by the
    # explicit broker_sync_pending check immediately below.
    broker_sync_pending = bool(account_state is not None and (account_state.qualification_json or {}).get("broker_sync_pending"))
    if broker_sync_pending:
        reasons.append("Broker balance delta-history reconciliation is pending.")
    initialization_status = str((deployment.funded_initialization_json or {}).get("status") or "UNKNOWN").upper()
    if initialization_status != "READY":
        reasons.append(f"Deployment initialization is {initialization_status}.")
    reconciliation = snapshot_reconciliation(account_state, broker)
    broker = authoritative_observation(account_state, broker, reconciliation,
                                       max_age_seconds=DEFAULT_BROKER_STATE_MAX_AGE_SECONDS) or broker
    if broker is None or not broker.get("fresh") or broker.get("balance") is None or broker.get("equity") is None:
        reasons.append("A fresh positive broker balance/equity snapshot is required.")
    if not reconciliation["reconciled"]:
        reasons.append(unreconciled_reason(reconciliation))
    if guard_status not in ACTIVE_GUARD_STATES:
        reasons.append(str(guard_state.guard_reason if guard_state is not None else None) or f"Funded guard status is {guard_status}.")
    if latest_risk_decision is None:
        reasons.append("A persisted funded risk decision is required before new entries.")
    else:
        # The decision belongs to a past signal; every new entry is evaluated again with fresh broker
        # figures. So a different balance is normal after any closed trade, and a refusal stops counting
        # once the guard has evaluated the account again and is healthy.
        decided_at = _parse_datetime(latest_risk_decision.evaluated_at)
        guard_at = _parse_datetime(getattr(guard_state, "last_evaluated_at", None))
        superseded = bool(guard_status in ACTIVE_GUARD_STATES and decided_at and guard_at and guard_at > decided_at)
        if not bool(latest_risk_decision.allowed) and not superseded:
            reasons.append(str(latest_risk_decision.reason or "The latest funded risk decision blocked new entries."))
    if account_state is not None:
        try:
            from .funded_account_state_service import rule_date_for
            expected_rule_date = rule_date_for(now, account_state.rule_timezone, account_state.daily_reset_time)
            if account_state.daily_rule_date != expected_rule_date:
                reasons.append(f"Funded daily baseline for {expected_rule_date.isoformat()} is not reconciled.")
        except Exception as exc:
            reasons.append(f"Funded rule timezone/reset could not be verified ({type(exc).__name__}).")
    return {
        "allowed": not reasons,
        "status": "READY" if not reasons else "BLOCKED",
        "reasons": reasons,
        "guard_status": guard_status,
        "lifecycle_status": lifecycle_status,
        "history_verified": history_verified,
        "qualification_status": "VERIFIED" if history_verified else "UNVERIFIED",
        "financial_reconciliation": {k: v for k, v in reconciliation.items() if k != "reconciled"},
        "qualification_blocks_entries": False,
        "latest_risk_decision_at": _parse_datetime(latest_risk_decision.evaluated_at).isoformat()
            if latest_risk_decision is not None and _parse_datetime(latest_risk_decision.evaluated_at) else None,
    }


def _daily_drawdown_view(account_state: FundedBrokerAccountState | None, state: FundedLiveState | None,
                         broker: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    """Daily drawdown numbers for the API: the account's persisted reference for the current funded day with
    the latest verified equity. Falls back to the last guard evaluation when there is no such reference."""
    from .funded_account_state_service import daily_floor_of, daily_reference_of, rule_date_for
    out = {
        "daily_floor": None if state is None else _json_number(state.daily_floor),
        "remaining_daily_capacity": None if state is None else _json_number(state.remaining_daily_capacity),
        "daily_reference": None, "daily_reference_at": None,
    }
    reference = None if account_state is None else daily_reference_of(account_state)
    if reference is None or account_state.daily_rule_date != rule_date_for(
            now, account_state.rule_timezone, account_state.daily_reset_time):
        return out
    equity = (broker or {}).get("equity")
    equity = account_state.last_verified_equity if equity is None else equity
    floor = daily_floor_of(account_state)
    out.update(daily_floor=_json_number(floor), daily_reference=_json_number(reference),
               daily_reference_at=account_state.daily_baseline_at.isoformat() if account_state.daily_baseline_at else None)
    if equity is not None:
        out["remaining_daily_capacity"] = _json_number(remaining_loss_capacity(equity, floor))
    return out


async def funded_status_payload(db: AsyncSession, deployment: StrategyDeployment) -> dict[str, Any] | None:
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() != POLICY_FUNDED:
        return None
    state = await _state_for_update(db, deployment.id)
    profile = _snapshot_profile(deployment)
    phase = _phase_config(deployment)
    broker_row = None
    broker = None
    if deployment.broker_account_id:
        broker_row = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
        if broker_row:
            broker = broker_funded_state(broker_row)
    account_state = None
    if deployment.broker_account_id:
        account_state = (await db.execute(select(FundedBrokerAccountState).where(
            FundedBrokerAccountState.broker_account_id == deployment.broker_account_id
        ))).scalar_one_or_none()
    latest_risk_decision = (await db.execute(
        select(FundedLiveRiskDecision)
        .where(FundedLiveRiskDecision.deployment_id == deployment.id)
        .order_by(FundedLiveRiskDecision.evaluated_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    risk_diagnostic = ((latest_risk_decision.metadata_json or {}).get("risk_diagnostic")
                       if latest_risk_decision is not None and isinstance(latest_risk_decision.metadata_json, dict) else None)
    history_verified = False
    if account_state is not None:
        from .funded_account_state_service import account_history_verified
        history_verified = await account_history_verified(db, account_state)
    if broker is not None and account_state is not None:
        broker = authoritative_observation(account_state, broker, snapshot_reconciliation(account_state, broker),
                                           max_age_seconds=DEFAULT_BROKER_STATE_MAX_AGE_SECONDS) or broker
    eligibility = build_entry_eligibility(
        deployment=deployment, account_state=account_state, broker_row=broker_row, broker=broker,
        guard_state=state, history_verified=history_verified, latest_risk_decision=latest_risk_decision,
    )
    daily = _daily_drawdown_view(account_state, state, broker, datetime.now(timezone.utc))
    return {
        "account_policy_type": "FUNDED",
        "entry_eligibility": eligibility,
        "risk_diagnostic": risk_diagnostic,
        "profile": {
            "id": str(deployment.funded_profile_id) if deployment.funded_profile_id else None,
            "name": profile.get("name"),
            "provider_name": profile.get("provider_name"),
            "challenge_type": profile.get("challenge_type"),
            "account_size": profile.get("account_size"),
            "account_currency": profile.get("account_currency"),
        },
        "phase": phase,
        "phase_number": deployment.funded_phase_number,
        "risk_mode": deployment.funded_risk_mode,
        "risk_plan": deployment.funded_risk_plan_snapshot,
        "fixed_risk_pct": _json_number(deployment.funded_fixed_risk_pct),
        "safety_buffer_pct": _json_number(deployment.funded_safety_buffer_pct),
        "configured_max_risk_pct": _json_number(deployment.funded_configured_max_risk_pct),
        "initialization": deployment.funded_initialization_json or {"status": "INITIALIZING"},
        "broker": None if broker is None else {
            "balance": _json_number(broker.get("balance")), "equity": _json_number(broker.get("equity")), "free_margin": _json_number(broker.get("free_margin")),
            "currency": broker.get("currency"), "fresh": broker.get("fresh"), "age_seconds": _json_number(broker.get("age_seconds")),
            "synced_at": broker.get("synced_at").isoformat() if broker.get("synced_at") else None,
        },
        "guard": None if state is None else {
            "status": state.guard_status, "reason": state.guard_reason,
            "rule_date": state.rule_date.isoformat() if state.rule_date else None,
            "rule_timezone": state.rule_timezone, "daily_reset_time": state.daily_reset_time,
            "balance": _json_number(state.last_balance), "equity": _json_number(state.last_equity),
            "daily_reference": daily["daily_reference"], "daily_reference_at": daily["daily_reference_at"],
            "daily_floor": daily["daily_floor"], "max_floor": _json_number(state.max_loss_floor),
            "remaining_daily_capacity": daily["remaining_daily_capacity"], "remaining_max_capacity": _json_number(state.remaining_max_capacity),
            "account_return_pct": _json_number(state.account_return_pct), "risk_tier": state.selected_risk_tier_name,
            "requested_risk_pct": _json_number(state.requested_risk_pct), "requested_risk_amount": _json_number(state.requested_risk_amount),
            "effective_risk_pct": _json_number(state.effective_risk_pct), "effective_risk_amount": _json_number(state.effective_risk_amount), "limiting_rule": state.limiting_rule,
            "trading_days": state.trading_days, "qualifying_days": state.qualifying_days,
            "qualification_status": "VERIFIED" if history_verified else "UNVERIFIED",
            "risk_diagnostic": risk_diagnostic,
            "target_balance": _json_number(state.target_balance), "target_progress_pct": _json_number(state.target_progress_pct), "target_reached_at": state.target_reached_at.isoformat() if state.target_reached_at else None,
            "payout_eligible_at": state.payout_eligible_at.isoformat() if state.payout_eligible_at else None, "payout_ready_at": state.payout_ready_at.isoformat() if state.payout_ready_at else None,
            "failed_at": state.failed_at.isoformat() if state.failed_at else None, "last_evaluated_at": state.last_evaluated_at.isoformat() if state.last_evaluated_at else None,
        },
    }


async def funded_compatibility_preview(db: AsyncSession, deployment: StrategyDeployment) -> dict[str, Any]:
    payload = await funded_status_payload(db, deployment)
    if payload is None:
        return {"ready": True, "reason": None}
    try:
        decision = await evaluate_funded_guard(db, deployment, purpose="READINESS", persist_decision=False, auto_pause_on_breach=False)
        return {"ready": bool(decision.allowed_new_entry), "reason": decision.reason, "decision": decision.to_dict(), **payload}
    except Exception as exc:
        return {"ready": False, "reason": str(exc), **payload}


async def _follower_trades_today(db: AsyncSession, deployment: Any) -> int:
    """Entries sent to this follower account for this deployment in the account's current rule day."""
    from sqlalchemy import func, or_
    from ...db.models import LiveOrder
    from .funded_daily_capacity import rule_day_window
    now = datetime.now(timezone.utc)
    start, end = rule_day_window(*_rule_clock(deployment, now))
    return int((await db.execute(select(func.count(LiveOrder.id)).where(
        LiveOrder.deployment_id == deployment.id, LiveOrder.broker_account_id == deployment.broker_account_id,
        or_(LiveOrder.action.is_(None), LiveOrder.action == "ENTRY"),
        LiveOrder.status.notin_(("REJECTED", "ERROR", "SKIPPED", "CANCELLED", "CANCELED", "FAILED")),
        LiveOrder.created_at >= start, LiveOrder.created_at < end))).scalar() or 0)


async def current_funded_trades_count(db: AsyncSession, deployment: StrategyDeployment) -> int:
    """Return the deployment trade count for the current funded rule day.

    The funded rule day may differ from UTC midnight, so max-trades/day for a
    FUNDED deployment must use its funded daily snapshot rather than a UTC query.
    """
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() != POLICY_FUNDED:
        return 0
    if _is_follower(deployment):
        return await _follower_trades_today(db, deployment)
    state = await _state_for_update(db, deployment.id)
    if state is None or state.rule_date is None:
        return 0
    snap = await _get_daily_snapshot(db, deployment.id, state.rule_date)
    return int(getattr(snap, "trades_count", 0) or 0) if snap is not None else 0


async def record_funded_trade_count(db: AsyncSession, deployment: StrategyDeployment, *, pnl: Decimal | None = None) -> None:
    """Update the current funded daily audit row after a broker-confirmed trade/position close.

    This is intentionally conservative: account balance/equity remains authoritative;
    the count/PnL fields exist for qualifying-day and audit reporting only.
    """
    if str(getattr(deployment, "account_policy_type", "STANDARD") or "STANDARD").upper() != POLICY_FUNDED:
        return
    if _is_follower(deployment):
        return   # counted from its own orders (_follower_trades_today)
    state = await _state_for_update(db, deployment.id)
    if state is None or state.rule_date is None:
        return
    snap = await _get_daily_snapshot(db, deployment.id, state.rule_date)
    if snap is None:
        return
    snap.trades_count = int(snap.trades_count or 0) + 1
    if pnl is not None:
        if _d(pnl) > 0:
            snap.winning_trades = int(snap.winning_trades or 0) + 1
        elif _d(pnl) < 0:
            snap.losing_trades = int(snap.losing_trades or 0) + 1

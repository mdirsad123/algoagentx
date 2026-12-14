"""Copy Trading setup from Settings: follower accounts of one FUNDED primary deployment.

A follower is configuration only (one funded_copy_followers row): a broker account plus its own funded
profile/phase (frozen version), risk mode (DYNAMIC: its own profile risk tiers on its own balance;
FIXED: its own fixed %), safety buffer and max risk. Saving followers never creates a deployment, runner
or signal engine, never changes Auto Trade and never needs a flat account: open exposure is valued by
the funded account state when an order is about to be placed.

The account's profile/phase and all money state stay in the one FundedBrokerAccountState per broker
account: one real account has one set of firm limits and one risk budget. An account that is already in
use (a primary of another deployment, or a follower of one) can be added freely: the follower takes
over the account's existing profile/phase instead of the selected one.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

MAX_FIXED_RISK = Decimal("0.02")
FOLLOWER_RISK_MODES = ("DYNAMIC", "FIXED")


def spec_risk_mode(spec: dict) -> str:
    """DYNAMIC unless FIXED is explicitly chosen (unknown values are reported by spec_reasons)."""
    return str(spec.get("funded_risk_mode") or "DYNAMIC").upper()


def source_values(row) -> dict[str, Any]:
    """Plain values of the primary deployment used by the follower checks."""
    return {"id": str(row.id), "name": row.name, "user_id": str(row.user_id), "mode": row.mode,
            "broker_account_id": str(row.broker_account_id) if row.broker_account_id else None,
            "account_policy_type": str(getattr(row, "account_policy_type", "") or "STANDARD").upper()}


def spec_reasons(spec: dict, source: dict, *, risk_values: bool = True) -> list[str]:
    """Static checks on one follower spec (no I/O). risk_values=False (selection preflight) skips the
    numeric risk inputs, which the UI validates locally and apply validates again."""
    reasons = []
    if source.get("account_policy_type") != "FUNDED":
        reasons.append("Funded copy trading requires a FUNDED source deployment")
    if str(spec.get("broker_account_id")) == str(source.get("broker_account_id")):
        reasons.append("Follower must use its own broker account, not the source account")
    mode = spec_risk_mode(spec)
    if mode not in FOLLOWER_RISK_MODES:
        reasons.append("Follower risk mode must be DYNAMIC or FIXED")
    elif mode == "FIXED" and risk_values:
        fixed = spec.get("funded_fixed_risk_pct")
        try:
            fixed_value = Decimal(str(fixed)) if fixed is not None else None
        except Exception:
            fixed_value = None
        if fixed_value is None or not fixed_value.is_finite() or fixed_value <= 0 or fixed_value > MAX_FIXED_RISK:
            reasons.append("Follower fixed risk % must be greater than 0 and at most 2.00%")
    if not risk_values:
        return reasons
    buffer = spec.get("funded_safety_buffer_pct")
    if buffer is not None:
        try:
            buffer_value = Decimal(str(buffer))
        except Exception:
            buffer_value = Decimal("NaN")
        if not buffer_value.is_finite() or not (Decimal("0") <= buffer_value < Decimal("1")):
            reasons.append("Safety buffer must be between 0% and 99%")
    cap = spec.get("funded_configured_max_risk_pct")
    if cap is not None:
        try:
            cap_value = Decimal(str(cap))
        except Exception:
            cap_value = Decimal("NaN")
        if not cap_value.is_finite() or cap_value <= 0 or cap_value > MAX_FIXED_RISK:
            reasons.append("Maximum risk % must be greater than 0 and at most 2.00%")
    return reasons


def broker_reasons(broker, source: dict) -> list[str]:
    """Provider/environment support for the follower broker account (fail closed)."""
    from ..brokers.factory import get_broker_code
    from .funded_copy_service import SUPPORTED_FOLLOWER_MODES, SUPPORTED_FOLLOWER_PROVIDERS
    if broker is None or str(broker.user_id) != str(source.get("user_id")):
        return ["Broker account not found"]
    reasons = []
    if str(broker.status or "").upper() != "CONNECTED":
        reasons.append("Broker account is not CONNECTED")
    mode = str(broker.mode or "").upper()
    if mode != str(source.get("mode") or "").upper():
        reasons.append("Broker account DEMO/LIVE environment differs from the source")
    if mode not in SUPPORTED_FOLLOWER_MODES:
        reasons.append(f"Funded followers are supported in {', '.join(sorted(SUPPORTED_FOLLOWER_MODES))} only")
    provider = get_broker_code(broker)
    if provider not in SUPPORTED_FOLLOWER_PROVIDERS:
        reasons.append(f"Funded follower execution is not supported for {provider}")
    return reasons


def duplicate_account_reasons(specs: list[dict]) -> list[list[str]]:
    """Per spec: the same account appears more than once in this request (it would be traded twice)."""
    seen: set[str] = set()
    out = []
    for spec in specs:
        account = str(spec.get("broker_account_id"))
        out.append(["This broker account is selected for more than one follower"] if account in seen else [])
        seen.add(account)
    return out


def profile_reasons(profile, phases, profile_snapshot: dict, spec: dict) -> list[str]:
    """Lightweight (no broker I/O) checks of the follower's OWN selected funded profile/phase/risk tiers."""
    from ..funded_backtest.v1_rules import profile_dict_from_snapshot, profile_rule_validation
    from .funded_guard_service import validate_risk_tiers
    reasons: list[str] = []
    phase = spec.get("funded_phase_number")
    if str(getattr(profile, "challenge_type", "") or "").upper() != "INSTANT":
        if phase is None:
            return ["Current funded phase is required for challenge profiles"]
        if not any(int(p.phase_number) == int(phase) for p in phases):
            return ["Selected funded phase does not exist in this profile"]
    else:
        phase = None
    snap_profile, snap_phases = profile_dict_from_snapshot(profile_snapshot)
    if profile_rule_validation(snap_profile, snap_phases, phase)["status"] != "COMPLETE":
        reasons.append("The funded profile's firm rules are incomplete for this phase; complete the profile first")
    if spec_risk_mode(spec) == "DYNAMIC":
        try:
            validate_risk_tiers(list(profile_snapshot.get("risk_tiers") or []))
        except ValueError as exc:
            reasons.append(f"DYNAMIC risk needs valid risk tiers in the selected profile: {exc}")
    return reasons


async def _assignment_in_use(db, state, source_id) -> bool:
    """The account's profile/phase is fixed: it was verified, or another deployment or primary relies on it."""
    from ...db.models import StrategyDeployment
    from .funded_account_state_service import INACTIVE_DEPLOYMENT_STATUSES, func_upper, funded_followers_of_account
    if state.status == "CLOSED":
        return False
    if state.status != "PENDING_VERIFICATION":
        return True
    return bool((await db.execute(select(StrategyDeployment.id).where(
        StrategyDeployment.broker_account_id == state.broker_account_id,
        func_upper(StrategyDeployment.account_policy_type) == "FUNDED",
        StrategyDeployment.status.notin_(INACTIVE_DEPLOYMENT_STATUSES)).limit(1))).first()
        or await funded_followers_of_account(db, state.broker_account_id, exclude_source_id=source_id))


async def resolve_follower_profile(db, spec: dict, *, source_id, user_id) -> SimpleNamespace:
    """The funded profile/phase this follower will trade under (nothing written, no broker I/O).

    Normally the selected one. When the account already has an assignment in use, that assignment is used
    instead, so the account keeps one set of limits. Raises ValueError for an unusable selection.
    Returns spec (with the effective profile/phase), snapshot, reasons and existing_assignment, which
    names the account's profile/phase when it replaced a different selection.
    """
    from ...db.models import FundedBrokerAccountState
    from ..funded_backtest.snapshots import build_profile_snapshot
    from .funded_guard_service import validate_funded_profile_for_user
    state = (await db.execute(select(FundedBrokerAccountState).where(
        FundedBrokerAccountState.broker_account_id == spec["broker_account_id"],
        FundedBrokerAccountState.user_id == user_id))).unique().scalar_one_or_none()
    existing = None
    if state is not None and await _assignment_in_use(db, state, source_id):
        snapshot = state.profile_snapshot or {}
        details = snapshot.get("profile") or {}
        instant = str(details.get("challenge_type") or "").upper() == "INSTANT"
        profile = SimpleNamespace(challenge_type=details.get("challenge_type"))
        phases = [SimpleNamespace(phase_number=p.get("phase_number")) for p in snapshot.get("phases") or []]
        effective = {**spec, "funded_profile_id": state.profile_id, "funded_phase_number": None if instant else int(state.phase_number)}
        if (str(spec.get("funded_profile_id")), int(spec.get("funded_phase_number") or 1)) != (str(state.profile_id), int(state.phase_number)):
            existing = {"profile_name": details.get("name"), "phase_number": effective["funded_phase_number"]}
    else:
        profile, phases, tiers = await validate_funded_profile_for_user(db, spec["funded_profile_id"], user_id)
        snapshot = build_profile_snapshot(profile, phases, tiers)
        effective = dict(spec)
        if str(profile.challenge_type or "").upper() == "INSTANT":
            effective["funded_phase_number"] = None
        if state is not None and state.status != "CLOSED" and _matches(
                SimpleNamespace(funded_profile_id=state.profile_id, funded_phase_number=state.phase_number), effective):
            snapshot = state.profile_snapshot   # the account's assignment is the authority: reuse its frozen version
    return SimpleNamespace(spec=effective, snapshot=snapshot, existing_assignment=existing,
                           reasons=profile_reasons(profile, phases, snapshot, effective))


# --------------------------------------------------------------------------- saving


class FollowerConfigError(ValueError):
    """Nothing was saved. `results` lists the reasons per submitted follower."""

    def __init__(self, results: list[dict[str, Any]]):
        self.results = results
        super().__init__("; ".join(f"{r.get('broker_label') or r['broker_account_id']}: {', '.join(r['reasons'])}"
                                   for r in results if r["reasons"]) or "Invalid follower configuration")


def _matches(row, spec: dict) -> bool:
    return (row is not None and str(row.funded_profile_id) == str(spec.get("funded_profile_id"))
            and int(row.funded_phase_number or 1) == int(spec.get("funded_phase_number") or 1))


async def save_followers(db, source, specs: list[dict], *, now: datetime | None = None) -> list:
    """Replace the primary's follower list atomically (caller commits; FollowerConfigError saves nothing).

    Every submitted follower is validated before anything is written. An unchanged existing follower only
    has its risk inputs checked, so a follower that is temporarily disconnected or locked never blocks
    saving the others. A removed follower is disabled, not deleted: its open position stays tracked.
    """
    from ...db.models import BrokerAccount, FundedCopyFollower, StrategyDeployment
    from .funded_account_state_service import (FundedAccountStateError, ensure_account_state_for_deployment,
                                               funded_initialization_for)

    now = now or datetime.now(timezone.utc)
    values = source_values(source)
    # Two concurrent saves of one deployment are serialized here.
    await db.execute(select(StrategyDeployment.id).where(StrategyDeployment.id == source.id).with_for_update())
    existing = {str(r.broker_account_id): r for r in (await db.execute(select(FundedCopyFollower).where(
        FundedCopyFollower.source_deployment_id == source.id))).scalars().all()}
    results, prepared = [], []
    for spec, reasons in zip(specs, duplicate_account_reasons(specs)):
        account = str(spec["broker_account_id"])
        row = existing.get(account)
        unchanged = row is not None and row.enabled and _matches(row, spec)
        broker = await db.get(BrokerAccount, spec["broker_account_id"])
        if broker is not None and str(broker.user_id) != values["user_id"]:
            broker = None   # same message as missing: no cross-user existence leak
        reasons = reasons + spec_reasons(spec, values)
        snapshot, phase = None, None
        if not unchanged:
            reasons += broker_reasons(broker, values)
        try:
            if unchanged:
                snapshot, phase = row.funded_profile_snapshot, row.funded_phase_number
                if spec_risk_mode(spec) == "DYNAMIC":
                    from .funded_copy_service import follower_risk_reasons
                    reasons += follower_risk_reasons(SimpleNamespace(
                        funded_risk_mode="DYNAMIC", funded_profile_snapshot=snapshot,
                        funded_risk_plan_snapshot=row.funded_risk_plan_snapshot))
            else:
                resolved = await resolve_follower_profile(db, spec, source_id=source.id, user_id=source.user_id)
                spec, snapshot, phase = resolved.spec, resolved.snapshot, resolved.spec["funded_phase_number"]
                reasons += resolved.reasons
        except ValueError as exc:
            reasons.append(str(exc))
        results.append({"broker_account_id": account, "broker_label": getattr(broker, "account_label", None), "reasons": reasons})
        prepared.append((spec, row, unchanged, snapshot, phase))
    if any(r["reasons"] for r in results):
        raise FollowerConfigError(results)

    wanted = {str(s["broker_account_id"]) for s in specs}
    for account, row in existing.items():
        if account not in wanted:
            row.enabled = False
    await db.flush()   # a removed follower no longer counts as a user of its account below

    saved = []
    for index, (spec, row, unchanged, snapshot, phase) in enumerate(prepared):
        if row is None:
            row = FundedCopyFollower(user_id=source.user_id, source_deployment_id=source.id,
                                     broker_account_id=spec["broker_account_id"])
        fixed = spec_risk_mode(spec) == "FIXED"
        buffer = spec.get("funded_safety_buffer_pct")
        cap = spec.get("funded_configured_max_risk_pct")
        row.enabled = True
        row.funded_risk_mode = spec_risk_mode(spec)
        row.funded_fixed_risk_pct = Decimal(str(spec["funded_fixed_risk_pct"])) if fixed else None
        row.funded_safety_buffer_pct = Decimal(str(buffer)) if buffer is not None else Decimal("0.05")
        row.funded_configured_max_risk_pct = Decimal(str(cap)) if cap is not None else None
        if not unchanged:
            row.funded_profile_id = spec["funded_profile_id"]
            row.funded_phase_number = phase
            row.funded_profile_snapshot = snapshot
            row.funded_risk_plan_snapshot = list((snapshot or {}).get("risk_tiers") or [])
            try:
                state = await ensure_account_state_for_deployment(db, follower_target(source, row), now=now)
            except FundedAccountStateError as exc:
                results[index]["reasons"].append(str(exc))
                raise FollowerConfigError(results) from exc
            row.funded_initialization_json = funded_initialization_for(state, now)
        db.add(row)
        saved.append(row)
    await db.flush()
    return saved


# --------------------------------------------------------------------------- execution target

# Sizing caps of the primary that would otherwise leak into the follower's own lot calculation.
_PRIMARY_ONLY = {"quantity_mode": "RISK_BASED", "fixed_quantity": None, "max_quantity": None, "max_order_value": None,
                 "max_daily_loss": None, "mt5_demo_max_lot": None, "copy_trading_enabled": False,
                 "copy_broker_account_ids": [], "last_broker_sync_at": None}
FOLLOWER_FUNDED_FIELDS = ("funded_profile_id", "funded_phase_number", "funded_profile_snapshot", "funded_risk_plan_snapshot",
                          "funded_risk_mode", "funded_fixed_risk_pct", "funded_safety_buffer_pct",
                          "funded_configured_max_risk_pct", "funded_initialization_json")


def follower_snapshot(source, follower) -> dict[str, Any]:
    """Primary strategy routing + the follower's own account, funded profile and risk, as plain values.

    The id stays the primary deployment's id: orders and positions of every account belong to the one
    primary deployment and are told apart by broker_account_id, exactly as in Standard copy trading.
    """
    from ...db.models import StrategyDeployment
    values = {c.key: getattr(source, c.key, None) for c in StrategyDeployment.__mapper__.column_attrs}
    values.update(_PRIMARY_ONLY)
    values.update({name: getattr(follower, name) for name in FOLLOWER_FUNDED_FIELDS})
    values.update(account_policy_type="FUNDED", broker_account_id=follower.broker_account_id,
                  risk_per_trade=follower.funded_fixed_risk_pct or Decimal("0.01"),   # legacy column; the guard sizes
                  _copy_execution_target=True, _funded_follower_id=str(follower.id) if follower.id else "new")
    return values


def follower_target(source, follower) -> SimpleNamespace:
    """Detached deployment-like object; nothing done to it can change the primary deployment row."""
    return SimpleNamespace(**follower_snapshot(source, follower))


def is_funded_follower(deployment) -> bool:
    return bool(getattr(deployment, "_funded_follower_id", None))

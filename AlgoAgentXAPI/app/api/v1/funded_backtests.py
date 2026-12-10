from __future__ import annotations

import asyncio
from datetime import date, datetime, time as dt_time, timedelta, timezone
import csv
import io
import logging
import os
import time as time_module
from copy import deepcopy
from decimal import Decimal
from uuid import UUID
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import or_, select, func, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from ...core.dependencies import get_current_user, get_db, require_feature
from .strategies import assert_strategy_backtest_access
from ...core.logging_config import get_activity_logger
from ...db.models import (
    FundedAccountPhase,
    FundedAccountProfile,
    FundedAccountProfileVersion,
    FundedBacktestDailySnapshot,
    FundedBacktestEvent,
    FundedBacktestPhase,
    FundedBacktestRun,
    FundedBacktestTrade,
    FundedRiskTier,
    Instrument,
    Strategy,
)
from ...schemas.funded_backtests import FundedProfileCreate, FundedProfileDuplicateRequest, FundedProfileUpdate, FundedRunRequest
from ...services.backtest_service import BacktestError, BacktestService, MarketDataNotFoundError, StrategyNotFoundError
from ...services.instrument_eligibility import backtest_block_reason
from ...services.funded_backtest import FUNDED_RULE_ENGINE_VERSION
from ...services.funded_backtest.simulator import FundedBacktestSimulator, FundedOpportunity
from ...services.funded_backtest.phase_simulator import FundedPhaseSimulator
from ...services.funded_backtest.v1_rules import (RULES_INCOMPLETE, RulesIncompleteError, phase_rule_issues, profile_dict_from_snapshot,
                                                  profile_level_issues, profile_rule_validation, resolve_phase_rules)
from ...services.funded_backtest.snapshots import build_profile_snapshot
from ...services.funded_backtest.snapshots import build_run_snapshots
from ...services.funded_backtest.profile_versioning import profile_version_schema_ready
from ...services.funded_backtest.report_exports import build_funded_excel, build_funded_pdf
from ...services.funded_backtest.billing_service import build_funded_credit_quote
from ...services.credits.management import CreditManagementService
from ...services.trade_chart_context import load_trade_chart_candles
from ...utils.api_response import success_response
from ...utils.timezone import format_kolkata_datetime, iso_utc

router = APIRouter()
logger = logging.getLogger(__name__)
activity_logger = get_activity_logger()


def _is_admin(current_user: dict) -> bool:
    return str(current_user.get("role") or "").upper() == "ADMIN"


def _json_safe(value: Any):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


async def _require_profile_version_schema(db: AsyncSession) -> None:
    if not await profile_version_schema_ready(db):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "FUNDED_PROFILE_SCHEMA_NOT_READY",
                "message": "Funded Profile Manager is unavailable until migration 20270105_funded_profile_versions is applied.",
            },
        )


async def _load_profile(db: AsyncSession, profile_id: UUID, current_user: dict, *, write: bool = False, lock: bool = False):
    await _require_profile_version_schema(db)
    stmt = select(FundedAccountProfile).options(
        selectinload(FundedAccountProfile.phases), selectinload(FundedAccountProfile.risk_tiers)
    ).where(FundedAccountProfile.id == profile_id)
    if write and not _is_admin(current_user):
        stmt = stmt.where(FundedAccountProfile.user_id == current_user["user_id"], FundedAccountProfile.is_template.is_(False))
    elif write:
        # Admins write shared templates and their own private profiles only. Another user's private
        # profile is read-only here (Admin -> Funded Profiles inspects it); no silent admin edits.
        stmt = stmt.where(or_(FundedAccountProfile.is_template.is_(True), FundedAccountProfile.user_id == current_user["user_id"]))
    elif not _is_admin(current_user):
        stmt = stmt.where(or_(FundedAccountProfile.user_id == current_user["user_id"], FundedAccountProfile.is_template.is_(True)))
    if lock:
        stmt = stmt.with_for_update(of=FundedAccountProfile)
    profile = (await db.execute(stmt)).scalar_one_or_none()
    if profile is None:
        raise HTTPException(status_code=404, detail="Funded account profile not found or not accessible")
    return profile


async def _load_owned_run(db: AsyncSession, run_id: UUID, current_user: dict):
    stmt = select(FundedBacktestRun).where(FundedBacktestRun.id == run_id)
    if not _is_admin(current_user):
        stmt = stmt.where(FundedBacktestRun.user_id == current_user["user_id"])
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Funded backtest run not found or not accessible")
    return row


def _phase_payload(row):
    return {c.name: getattr(row, c.name) for c in row.__table__.columns if c.name not in {"id", "profile_id", "created_at", "updated_at"}}


def _risk_payload(row):
    return {c.name: getattr(row, c.name) for c in row.__table__.columns if c.name not in {"id", "profile_id", "created_at", "updated_at"}}


def _sorted_children(profile):
    return (sorted(profile.phases, key=lambda x: x.sequence), sorted(profile.risk_tiers, key=lambda x: x.sort_order))


def _profile_snapshot(profile) -> dict:
    phases, tiers = _sorted_children(profile)
    snapshot = build_profile_snapshot(profile, phases, tiers)
    # Activation/deactivation and ORM timestamps are lifecycle metadata, not rule versions.
    profile_data = snapshot.get("profile") or {}
    for key in ("is_active", "created_at", "updated_at"):
        profile_data.pop(key, None)
    return snapshot


def _profile_validation(profile, phase_number: int | None = None) -> dict:
    """Phase 6: COMPLETE / RULES_INCOMPLETE from the same snapshot a run or deployment would freeze."""
    prof, phases = profile_dict_from_snapshot(_profile_snapshot(profile))
    return profile_rule_validation(prof, phases, phase_number)


def _profile_payload(profile):
    phases, tiers = _sorted_children(profile)
    return {
        "id": str(profile.id), "user_id": str(profile.user_id) if profile.user_id else None,
        "name": profile.name, "provider_name": profile.provider_name, "challenge_type": profile.challenge_type,
        "account_size": profile.account_size, "account_currency": profile.account_currency,
        "is_template": profile.is_template, "is_active": profile.is_active, "description": profile.description,
        "payout_config": profile.payout_config, "rules_json": profile.rules_json,
        "metadata_json": profile.metadata_json or {},
        "version": int(profile.version or 1),
        "source_template_id": str(profile.source_template_id) if profile.source_template_id else None,
        "source_template_version": profile.source_template_version,
        "ownership": "TEMPLATE" if profile.is_template else "PRIVATE",
        "rule_validation": _profile_validation(profile),
        "phases": [_phase_payload(p) for p in phases],
        "risk_tiers": [_risk_payload(t) for t in tiers],
        "created_at": profile.created_at, "updated_at": profile.updated_at,
    }


def _metadata_json(payload) -> dict | None:
    return payload.metadata_json.model_dump(mode="json") if payload.metadata_json is not None else None


def _rules_incomplete_http(validation: dict, message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": RULES_INCOMPLETE, "message": message, "issues": validation["issues"]})


def _require_complete(profile, message: str) -> None:
    validation = _profile_validation(profile)
    if validation["status"] != "COMPLETE":
        raise _rules_incomplete_http(validation, message)


async def _reload_profile(db: AsyncSession, profile_id) -> FundedAccountProfile:
    """Re-read inside the open transaction (server defaults, children) without implicit lazy I/O."""
    stmt = select(FundedAccountProfile).options(
        selectinload(FundedAccountProfile.phases), selectinload(FundedAccountProfile.risk_tiers)
    ).where(FundedAccountProfile.id == profile_id).execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one()


async def _record_version(db: AsyncSession, profile, created_by) -> None:
    """Persist the profile's CURRENT version as an immutable snapshot (idempotent per version)."""
    exists = (await db.execute(select(FundedAccountProfileVersion.id).where(
        FundedAccountProfileVersion.profile_id == profile.id,
        FundedAccountProfileVersion.version == int(profile.version or 1)))).scalar_one_or_none()
    if exists is not None:
        return
    snapshot = _profile_snapshot(profile)
    prof, phases = profile_dict_from_snapshot(snapshot)
    db.add(FundedAccountProfileVersion(profile_id=profile.id, version=int(profile.version or 1), snapshot=snapshot,
                                       rule_status=profile_rule_validation(prof, phases)["status"], created_by=created_by))
    await db.flush()


async def _audit_template_change(db: AsyncSession, current_user: dict, action: str, profile, **details) -> None:
    """Hash-chained admin audit entry for a shared-template write; commits with the change it describes."""
    if not profile.is_template:
        return
    from ...services.support_kb.audit import record_audit

    await record_audit(db, actor_id=current_user.get("user_id"), action=f"funded_template.{action}", entity_type="funded_profile",
                       entity_id=profile.id, details={"name": profile.name, "version": int(profile.version or 1),
                                                      "is_active": bool(profile.is_active), "challenge_type": profile.challenge_type,
                                                      **details})


async def _replace_children(profile, payload, db: AsyncSession | None = None):
    """Replace profile child collections without violating unique constraints.

    SQLAlchemy may schedule INSERTs before DELETEs when a delete-orphan collection is
    cleared and repopulated in the same flush. Because funded phases/risk tiers have
    per-profile unique keys, updates must flush the orphan DELETEs first, then append
    the replacement rows. New profiles do not need the intermediate flush.
    """
    profile.phases.clear()
    profile.risk_tiers.clear()

    if db is not None:
        # Force DELETEs for the existing children to reach PostgreSQL before the
        # replacement INSERTs. This avoids uq_funded_phase_profile_number and
        # uq_funded_risk_tier_order collisions during profile edits.
        await db.flush()

    for phase in payload.phases:
        profile.phases.append(FundedAccountPhase(**phase.model_dump()))
    for tier in payload.risk_tiers:
        profile.risk_tiers.append(FundedRiskTier(**tier.model_dump()))


@router.post("/profiles", status_code=status.HTTP_201_CREATED)
async def create_profile(payload: FundedProfileCreate, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await _require_profile_version_schema(db)
    if payload.is_template and not _is_admin(current_user):
        raise HTTPException(status_code=403, detail="Only admins may create shared funded-account templates")
    data = payload.model_dump(exclude={"phases", "risk_tiers", "payout_config", "metadata_json"})
    profile = FundedAccountProfile(user_id=None if payload.is_template else current_user["user_id"], version=1, **data)
    profile.payout_config = payload.payout_config.model_dump(mode="json") if payload.payout_config is not None else None
    profile.metadata_json = _metadata_json(payload)
    await _replace_children(profile, payload)
    db.add(profile)
    await db.flush()
    profile = await _reload_profile(db, profile.id)
    if profile.is_template and profile.is_active:
        try:
            _require_complete(profile, "A shared template must define every firm rule before it is active.")
        except HTTPException:
            await db.rollback()
            raise
    await _record_version(db, profile, current_user["user_id"])
    await _audit_template_change(db, current_user, "created", profile)
    await db.commit()
    profile = await _load_profile(db, profile.id, current_user)
    return success_response(_profile_payload(profile), "Funded account profile created")


@router.get("/profiles")
async def list_profiles(include_inactive: bool = False, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await _require_profile_version_schema(db)
    stmt = select(FundedAccountProfile).options(selectinload(FundedAccountProfile.phases), selectinload(FundedAccountProfile.risk_tiers))
    if not include_inactive:
        stmt = stmt.where(FundedAccountProfile.is_active.is_(True))
    # Normal flows (admins included) list the caller's own profiles plus shared templates; other users'
    # private profiles appear only in the admin oversight API (/admin/funded-profiles).
    # Inactive shared templates are hidden from users; their own inactive profiles may be listed.
    visible_templates = FundedAccountProfile.is_template.is_(True)
    if not _is_admin(current_user):
        visible_templates = visible_templates & FundedAccountProfile.is_active.is_(True)
    stmt = stmt.where(or_(FundedAccountProfile.user_id == current_user["user_id"], visible_templates))
    rows = (await db.execute(stmt.order_by(FundedAccountProfile.is_template.desc(), FundedAccountProfile.created_at.desc()))).scalars().unique().all()
    return success_response([_profile_payload(x) for x in rows])


@router.get("/profiles/{profile_id}")
async def get_profile(profile_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return success_response(_profile_payload(await _load_profile(db, profile_id, current_user)))


@router.get("/profiles/{profile_id}/validation")
async def validate_profile(profile_id: UUID, phase_number: int | None = Query(None, ge=1), current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return success_response(_profile_validation(await _load_profile(db, profile_id, current_user), phase_number))


@router.get("/profiles/{profile_id}/versions")
async def list_profile_versions(profile_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    profile = await _load_profile(db, profile_id, current_user)
    rows = (await db.execute(select(FundedAccountProfileVersion).where(FundedAccountProfileVersion.profile_id == profile.id)
                             .order_by(FundedAccountProfileVersion.version.desc()))).scalars().all()
    out = [{"version": r.version, "rule_status": r.rule_status, "created_at": r.created_at, "recorded": True,
            "current": r.version == int(profile.version or 1), "snapshot": r.snapshot} for r in rows]
    if not any(r["current"] for r in out):  # profile created before versioning, never edited since
        validation = _profile_validation(profile)
        out.insert(0, {"version": int(profile.version or 1), "rule_status": validation["status"], "created_at": profile.updated_at,
                       "recorded": False, "current": True, "snapshot": _profile_snapshot(profile)})
    return success_response(out)


@router.put("/profiles/{profile_id}")
async def update_profile(profile_id: UUID, payload: FundedProfileUpdate, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    profile = await _load_profile(db, profile_id, current_user, write=True, lock=True)
    if int(payload.expected_version) != int(profile.version or 1):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "FUNDED_PROFILE_VERSION_CONFLICT",
                "message": f"This profile changed after it was opened. Current version is {int(profile.version or 1)}; reload before saving.",
                "expected_version": int(payload.expected_version),
                "current_version": int(profile.version or 1),
            },
        )
    if bool(payload.is_template) != bool(profile.is_template):
        raise HTTPException(status_code=403 if payload.is_template and not _is_admin(current_user) else 400,
                            detail="A profile cannot be converted between a shared template and a private profile. Duplicate it instead.")
    activating = bool(payload.is_active) and not bool(profile.is_active)
    # The version being replaced is preserved first (lazy backfill for pre-versioning profiles).
    await _record_version(db, profile, None)
    for key, value in payload.model_dump(exclude={"phases", "risk_tiers", "payout_config", "metadata_json", "expected_version"}).items():
        setattr(profile, key, value)
    profile.payout_config = payload.payout_config.model_dump(mode="json") if payload.payout_config else None
    profile.metadata_json = _metadata_json(payload)
    profile.version = int(profile.version or 1) + 1
    try:
        await _replace_children(profile, payload, db=db)
        await db.flush()
        profile = await _reload_profile(db, profile_id)
        if (profile.is_template and profile.is_active) or activating:
            _require_complete(profile, "Every firm rule must be defined before this profile is active.")
        await _record_version(db, profile, current_user["user_id"])
        await _audit_template_change(db, current_user, "updated", profile, previous_version=int(payload.expected_version))
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Funded profile update conflicts with an existing phase or risk-tier sequence. Refresh the profile and try again.",
        ) from exc
    return success_response(_profile_payload(await _load_profile(db, profile_id, current_user)), "Funded account profile updated")


@router.post("/profiles/{profile_id}/duplicate", status_code=status.HTTP_201_CREATED)
async def duplicate_profile(profile_id: UUID, payload: FundedProfileDuplicateRequest | None = None,
                            current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Independent PRIVATE copy for the caller (also for admins). Later source edits never reach it."""
    source = await _load_profile(db, profile_id, current_user)
    if source.is_template and not source.is_active:
        raise HTTPException(status_code=400, detail="Inactive templates cannot be duplicated")
    await _record_version(db, source, None)   # the copied version exists as an immutable snapshot
    phases, tiers = _sorted_children(source)
    copy = FundedAccountProfile(
        user_id=current_user["user_id"], name=(payload.name if payload and payload.name else f"{source.name} Copy")[:255],
        provider_name=source.provider_name, challenge_type=source.challenge_type, account_size=source.account_size,
        account_currency=source.account_currency, is_template=False, is_active=True, description=source.description,
        payout_config=deepcopy(source.payout_config), rules_json=deepcopy(source.rules_json),
        metadata_json=deepcopy(source.metadata_json), version=1,
        source_template_id=source.id if source.is_template else source.source_template_id,
        source_template_version=int(source.version or 1) if source.is_template else source.source_template_version,
    )
    for phase in phases:
        copy.phases.append(FundedAccountPhase(**_phase_payload(phase)))
    for tier in tiers:
        copy.risk_tiers.append(FundedRiskTier(**_risk_payload(tier)))
    db.add(copy)
    await db.flush()
    copy = await _reload_profile(db, copy.id)
    await _record_version(db, copy, current_user["user_id"])
    await db.commit()
    return success_response(_profile_payload(await _load_profile(db, copy.id, current_user)), "Funded account profile duplicated")


@router.post("/profiles/{profile_id}/activate")
async def activate_profile(profile_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    profile = await _load_profile(db, profile_id, current_user, write=True)
    _require_complete(profile, "Every firm rule must be defined before this profile can be activated.")
    profile.is_active = True
    await _audit_template_change(db, current_user, "activated", profile)
    await db.commit()
    return success_response({"id": str(profile.id), "is_active": True}, "Funded account profile activated")


@router.delete("/profiles/{profile_id}")
async def deactivate_profile(profile_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Hides the profile for new runs/assignments. Running deployments and accounts keep their frozen snapshots."""
    profile = await _load_profile(db, profile_id, current_user, write=True)
    profile.is_active = False
    await _audit_template_change(db, current_user, "deactivated", profile)
    await db.commit()
    return success_response({"id": str(profile.id), "is_active": False}, "Funded account profile deactivated")


FUNDED_COST_SUMMARY_KEYS = (
    "gross_pnl", "total_spread_cost", "total_commission_cost", "total_slippage_cost",
    "total_costs", "avg_cost_per_trade", "costs_pct_of_gross_profit", "cost_model",
)


async def _check_funded_trading_costs(db: AsyncSession, payload: FundedRunRequest, instrument, instrument_spec=None) -> dict | None:
    """Trading-cost check identical to the one the funded source run executes (None when no costs section)."""
    costs = (payload.runtime_config or {}).get("costs")
    if not isinstance(costs, dict):
        return None
    return await BacktestService.check_trading_costs(
        db, costs, instrument, instrument_spec,
        timeframe=payload.timeframe, start_date=payload.start_date, end_date=payload.end_date,
    )


async def _validate_run_references(db: AsyncSession, payload: FundedRunRequest, current_user: dict):
    profile = await _load_profile(db, payload.profile_id, current_user)
    if not profile.is_active:
        raise HTTPException(status_code=400, detail="Funded account profile is inactive")
    strategy = (await db.execute(select(Strategy).where(Strategy.id == payload.strategy_id))).scalar_one_or_none()
    if strategy is not None:
        await assert_strategy_backtest_access(db, strategy, current_user)
    if strategy is None:
        raise HTTPException(status_code=404, detail="Strategy not found")
    if not _is_admin(current_user):
        visibility = str(getattr(strategy, "visibility", "") or "PRIVATE").upper()
        owner = str(getattr(strategy, "created_by", "") or "")
        if visibility != "PUBLIC" and owner != str(current_user["user_id"]):
            raise HTTPException(status_code=403, detail="Strategy is not accessible for funded backtest")
    instrument = (await db.execute(select(Instrument).where(Instrument.id == payload.instrument_id))).scalar_one_or_none()
    if instrument is None:
        raise HTTPException(status_code=404, detail="Instrument not found")
    blocked = backtest_block_reason(instrument)
    if blocked:
        raise HTTPException(status_code=409, detail=blocked)
    return profile, strategy, instrument


def _rules_validation(profile_snapshot: dict, payload: FundedRunRequest) -> dict:
    """Funded V1 rule completeness for a phase run (INSTANT keeps the legacy payout path)."""
    profile = dict(profile_snapshot.get("profile") or {})
    base_issues = profile_level_issues(profile)  # Phase 6: challenge model, currency, risk defaults
    if str(profile.get("challenge_type") or "").upper() == "INSTANT":
        return {"mode": "LEGACY_INSTANT", "complete": not base_issues, "issues": base_issues, "phase_number": None}
    issues, phase = phase_rule_issues(profile, list(profile_snapshot.get("phases") or []), payload.phase_number)
    issues = base_issues + issues
    return {
        "mode": "SINGLE_PHASE_V1", "complete": not issues, "issues": issues,
        "phase_number": int(phase.get("phase_number")) if phase else payload.phase_number,
        "phase_name": phase.get("phase_name") if phase else None,
    }


def _rules_incomplete_detail(validation: dict) -> dict:
    return {
        "code": RULES_INCOMPLETE,
        "message": "Funded rules are incomplete or ambiguous; the simulation will not guess firm rules. Complete the profile and try again.",
        "issues": validation["issues"],
    }


# ---------------------------------------------------------------- AC-3 funded plan limits
# Plan.features keys (Pricing Master); 0 = no funded-specific limit (pre-AC-3 behaviour).
# Daily runs count every accepted run of the UTC day except technical failures/cancellations
# (challenge outcomes such as PASSED or FAILED_MAX_DD are completed runs and do count).
FUNDED_NOT_COUNTED_STATUSES = ("SIMULATION_ERROR", "CANCELLED", "CANCELED", "FAILED", "ERROR", "RULES_INCOMPLETE")
FUNDED_ACTIVE_STATUSES = ("PENDING", "RUNNING")
# Same staleness window as Standard Backtest concurrency: a run stuck for a day no longer blocks.
FUNDED_ACTIVE_WINDOW = timedelta(hours=24)


async def funded_limit_state(db: AsyncSession, user_id: Any, payload: FundedRunRequest | None = None) -> dict[str, Any]:
    """Limits from the user's plan plus current usage. Read-only (Preview uses it without consuming)."""
    from ...services.subscriptions.entitlements import get_user_entitlements

    ent = await get_user_entitlements(db, user_id)
    features = ent.features or {}
    limits = {
        "daily_funded_backtests": max(int(features.get("daily_funded_backtests") or 0), 0),
        "max_concurrent_funded_backtests": max(int(features.get("max_concurrent_funded_backtests") or 0), 0),
        "max_funded_date_range_days": max(int(features.get("max_funded_date_range_days") or 0), 0),
    }
    now = datetime.now(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    uid = UUID(str(user_id))
    status_col = func.upper(FundedBacktestRun.status)
    used_today = int((await db.execute(
        select(func.count()).select_from(FundedBacktestRun).where(
            FundedBacktestRun.user_id == uid, FundedBacktestRun.created_at >= day_start,
            status_col.notin_(FUNDED_NOT_COUNTED_STATUSES),
        )
    )).scalar() or 0)
    active = int((await db.execute(
        select(func.count()).select_from(FundedBacktestRun).where(
            FundedBacktestRun.user_id == uid, status_col.in_(FUNDED_ACTIVE_STATUSES),
            FundedBacktestRun.created_at >= now - FUNDED_ACTIVE_WINDOW,
        )
    )).scalar() or 0)
    requested_days = (payload.end_date - payload.start_date).days if payload is not None else None
    daily, concurrent, max_days = limits["daily_funded_backtests"], limits["max_concurrent_funded_backtests"], limits["max_funded_date_range_days"]
    return {
        "plan_code": ent.plan_code,
        **limits,
        "used_today": used_today,
        "remaining_today": max(daily - used_today, 0) if daily else None,
        "active_runs": active,
        "remaining_concurrent": max(concurrent - active, 0) if concurrent else None,
        "requested_days": requested_days,
        "resets_at": (day_start + timedelta(days=1)).isoformat(),
    }


def funded_limit_violation(state: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    """(status_code, detail) for the first funded limit the request would exceed, else None."""
    plan = str(state.get("plan_code") or "FREE").title()
    common = {"plan_code": state.get("plan_code"), "upgrade_url": "/pricing", "limits": state}
    max_days, requested = state["max_funded_date_range_days"], state.get("requested_days")
    if max_days and requested is not None and requested > max_days:
        return 402, {"code": "PLAN_FUNDED_DATE_RANGE_LIMIT", "max_funded_date_range_days": max_days, "requested_days": requested, **common,
                     "message": f"Your {plan} plan allows funded backtests up to {max_days} days. Shorten the range or upgrade your plan."}
    daily = state["daily_funded_backtests"]
    if daily and state["used_today"] >= daily:
        return 429, {"code": "PLAN_DAILY_FUNDED_BACKTEST_LIMIT", "daily_funded_backtests": daily, "used_today": state["used_today"], **common,
                     "message": f"Daily funded backtest limit reached. Your {plan} plan allows {daily} funded backtests per UTC day; it resets at 00:00 UTC. Upgrade for more."}
    concurrent = state["max_concurrent_funded_backtests"]
    if concurrent and state["active_runs"] >= concurrent:
        return 429, {"code": "PLAN_CONCURRENT_FUNDED_BACKTEST_LIMIT", "max_concurrent_funded_backtests": concurrent, "active_runs": state["active_runs"], **common,
                     "message": f"You already have {state['active_runs']} funded backtest(s) running. Your {plan} plan allows {concurrent} at a time; start a new one when a run finishes."}
    return None


async def enforce_funded_limits(db: AsyncSession, user_id: Any, payload: FundedRunRequest) -> dict[str, Any]:
    """Authoritative check for Run. Takes a per-user transaction advisory lock (held until the
    caller commits the new run row), so parallel Run requests cannot exceed the quota."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"funded-backtest-plan-quota:{user_id}"})
    state = await funded_limit_state(db, user_id, payload)
    violation = funded_limit_violation(state)
    if violation is not None:
        await db.rollback()  # release the lock; nothing was written
        raise HTTPException(status_code=violation[0], detail=violation[1])
    return state


@router.post("/preview", dependencies=[Depends(require_feature("funded_backtesting"))])
async def preview_funded_backtest(payload: FundedRunRequest, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    profile, strategy, instrument = await _validate_run_references(db, payload, current_user)
    # AC-3: show funded plan limits and remaining usage. Preview never consumes quota; Run rechecks.
    limit_state = await funded_limit_state(db, current_user["user_id"], payload)
    limit_violation = funded_limit_violation(limit_state)
    instrument_spec = BacktestService._instrument_to_spec(instrument)
    # Preview validates market-data coverage and quotes the same candle-based
    # credit expense used by Standard Backtest. Preview does not debit credits.
    billing, market_df = await build_funded_credit_quote(db, payload=payload, instrument=instrument, user_id=str(current_user["user_id"]))
    snapshots = build_run_snapshots(profile=profile, phases=profile.phases, risk_tiers=profile.risk_tiers, runtime_config=payload.runtime_config or {}, instrument_spec=instrument_spec)
    rules_validation = _rules_validation(snapshots["funded_profile_snapshot"], payload)
    warnings = [] if rules_validation["complete"] else [f"RULES_INCOMPLETE: {i['field']} - {i['message']}" for i in rules_validation["issues"]]
    warnings += ["Drawdown evaluation uses trade-level fidelity because the reusable strategy result does not include the full intrabar price path for each trade."]
    warnings.extend([str(item) for item in (billing.get("advanced_filters") or {}).get("warnings") or [] if str(item).strip()])
    if not billing.get("has_enough_credits"):
        warnings.append("Insufficient credits for this funded backtest. Reduce the candle scope, upgrade your plan, or top up wallet credits.")
    if limit_violation is not None:
        warnings.append(limit_violation[1]["message"])
    cost_check = await _check_funded_trading_costs(db, payload, instrument, instrument_spec)
    if cost_check is not None:
        trading_costs = BacktestService.trading_costs_preview(cost_check)
    else:
        # No costs requested: still report the verified dataset basis (informational only).
        trading_costs = await BacktestService.dataset_price_basis_preview(
            db, instrument, timeframe=payload.timeframe, start_date=payload.start_date, end_date=payload.end_date,
        )
    if trading_costs and not trading_costs["valid"]:
        warnings.extend(trading_costs["errors"])
    elif trading_costs:
        warnings.extend(trading_costs["warnings"])
    return success_response({
        "plan_limits": {**limit_state, "can_run": limit_violation is None,
                        "blocked_code": limit_violation[1]["code"] if limit_violation else None},
        "valid": bool(billing.get("billable_candles", 0) > 0) and not (trading_costs and not trading_costs["valid"]) and rules_validation["complete"],
        "rules_validation": rules_validation,
        "trading_costs": trading_costs,
        "rule_engine_version": FUNDED_RULE_ENGINE_VERSION,
        "profile_id": str(profile.id),
        "strategy_id": strategy.id,
        "instrument_id": instrument.id,
        "account_name": profile.name,
        "challenge_type": profile.challenge_type,
        "initial_capital": profile.account_size,
        "risk_mode": payload.risk_mode,
        "fixed_risk_pct": payload.fixed_risk_pct,
        "safety_buffer_pct": payload.safety_buffer_pct,
        "market_data": {
            "candles": len(market_df),
            "selected_candles": billing.get("billable_candles"),
            "candles_removed": billing.get("candles_removed"),
            "from": str(market_df.iloc[0]["Date"]),
            "to": str(market_df.iloc[-1]["Date"]),
        },
        "snapshot_preview": snapshots,
        "warnings": warnings,
        "credit_policy": billing.get("credit_policy"),
        "billing": billing,
    })


def _run_payload(row):
    data = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    data["id"] = str(row.id)
    return data


def daily_snapshot_payload(row) -> dict:
    """Serialized FundedBacktestDailySnapshot, shared by /{run_id}/days and the history calendar."""
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}


def _coalesce_daily_snapshots(days):
    """Return at most one finalized snapshot per funded run trading date.

    The database contract is one row per (funded_backtest_id, trading_date).
    If an older simulator path emits the same finalized day twice (for example
    when a phase becomes terminal at the next day boundary), the latest/final
    representation wins deterministically.
    """
    by_date = {}
    order = []
    for item in days or []:
        key = item.get("trading_date")
        if key not in by_date:
            order.append(key)
        by_date[key] = item
    return [by_date[key] for key in order]


async def _persist_output(db: AsyncSession, run: FundedBacktestRun, output):
    phase_id_by_number: dict[int, UUID] = {}
    for item in output.phases:
        if not item:
            continue
        row = FundedBacktestPhase(
            funded_backtest_id=run.id,
            phase_number=int(item.get("phase_number") or 1),
            phase_name=item.get("phase_name") or f"Phase {item.get('phase_number') or 1}",
            starting_at=item.get("starting_at"), ending_at=item.get("ending_at"),
            starting_balance=item.get("starting_balance") or run.initial_capital,
            ending_balance=item.get("ending_balance"), target_pct=item.get("target_pct"),
            target_amount=item.get("target_amount"), target_reached=bool(item.get("target_reached")),
            maximum_drawdown=item.get("maximum_drawdown"), worst_daily_drawdown=item.get("worst_daily_drawdown"),
            trading_days=int(item.get("trading_days") or 0), qualifying_days=int(item.get("qualifying_days") or 0),
            phase_status=item.get("phase_status") or item.get("status") or "INCOMPLETE",
            passed_at=item.get("passed_at"), failed_at=item.get("failed_at"), failure_reason=item.get("failure_reason"),
        )
        db.add(row)
        await db.flush()
        phase_id_by_number[row.phase_number] = row.id

    for item in output.trades:
        tier_id = item.get("selected_risk_tier_id")
        try:
            tier_id = UUID(str(tier_id)) if tier_id else None
        except Exception:
            tier_id = None
        db.add(FundedBacktestTrade(
            funded_backtest_id=run.id,
            funded_phase_id=phase_id_by_number.get(item.get("phase_number")),
            source_trade_id=item.get("source_trade_id"), trade_number=item["trade_number"],
            entry_time=item["entry_time"], exit_time=item.get("exit_time"), side=item["side"],
            entry_price=item["entry_price"], exit_price=item.get("exit_price"), stop_loss=item.get("stop_loss"), target=item.get("target"), rr_ratio=item.get("rr_ratio"), exit_type=item.get("exit_type"),
            balance_before_trade=item["balance_before_trade"], equity_before_trade=item["equity_before_trade"], account_return_pct_before_trade=item["account_return_pct_before_trade"],
            selected_risk_tier_id=tier_id, selected_risk_tier_name=item.get("selected_risk_tier_name"), requested_risk_pct=item["requested_risk_pct"], effective_risk_pct=item["effective_risk_pct"], requested_risk_amount=item["requested_risk_amount"], actual_risk_amount=item.get("actual_risk_amount"),
            quantity_mode=item.get("quantity_mode"), calculated_lot_size=item.get("calculated_lot_size"), calculated_quantity=item.get("calculated_quantity"), pnl=item.get("pnl"), r_multiple=item.get("r_multiple"),
            gross_pnl=item.get("gross_pnl"), spread_cost=item.get("spread_cost"), commission_cost=item.get("commission_cost"),
            slippage_cost=item.get("slippage_cost"), total_cost=item.get("total_cost"),
            intended_entry_price=item.get("intended_entry_price"), fill_entry_price=item.get("fill_entry_price"),
            intended_exit_price=item.get("intended_exit_price"), fill_exit_price=item.get("fill_exit_price"),
            balance_after_trade=item.get("balance_after_trade"), equity_after_trade=item.get("equity_after_trade"), daily_pnl_after_trade=item.get("daily_pnl_after_trade"), daily_dd_pct_used=item.get("daily_dd_pct_used"), max_dd_pct_used=item.get("max_dd_pct_used"),
            qualifying_day_state=item.get("qualifying_day_state"), consistency_contribution=item.get("consistency_contribution"), rule_event=item.get("rule_event"), account_state_after_trade=item.get("account_state_after_trade"),
        ))

    positive_total = Decimal("0")
    best_day = Decimal("0")
    for item in _coalesce_daily_snapshots(output.days):
        pnl = Decimal(str(item.get("day_pnl") or 0))
        if pnl > 0:
            positive_total += pnl
            best_day = max(best_day, pnl)
        consistency = Decimal("0") if positive_total <= 0 else best_day / positive_total
        db.add(FundedBacktestDailySnapshot(
            funded_backtest_id=run.id, funded_phase_id=phase_id_by_number.get(item.get("phase_number")), trading_date=item["trading_date"],
            start_balance=item["start_balance"], start_equity=item["start_equity"], end_balance=item["end_balance"], end_equity=item["end_equity"], day_pnl=item["day_pnl"], day_return_pct=item["day_return_pct"], peak_equity=item.get("peak_equity"), low_equity=item.get("low_equity"), daily_drawdown_amount=item.get("daily_drawdown_amount"), daily_drawdown_pct=item.get("daily_drawdown_pct"), trades_count=item.get("trades_count", 0), winning_trades=item.get("winning_trades", 0), losing_trades=item.get("losing_trades", 0), qualifying_day=bool(item.get("qualifying_day")), qualifying_profit_threshold=item.get("qualifying_profit_threshold"), consistency_pct=consistency, state=item.get("state"), failure_reason=item.get("failure_reason"),
        ))

    for item in output.events:
        phase_number = (item.get("metadata_json") or {}).get("phase_number")
        db.add(FundedBacktestEvent(
            funded_backtest_id=run.id, funded_phase_id=phase_id_by_number.get(int(phase_number)) if phase_number else None,
            event_timestamp=item["event_timestamp"], event_type=item["event_type"], event_title=item["event_title"], message=item.get("message"), metadata_json=_json_safe(item.get("metadata_json")),
        ))


@router.post("/run", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_feature("funded_backtesting"))])
async def run_funded_backtest(
    payload: FundedRunRequest,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    profile, strategy, instrument = await _validate_run_references(db, payload, current_user)
    # Invalid trading costs can never execute: reject before a run row is created or queued.
    cost_check = await _check_funded_trading_costs(db, payload, instrument)
    gate = BacktestService.preview_gate_error((payload.runtime_config or {}).get("costs"), cost_check)
    if gate is not None:
        raise HTTPException(status_code=gate[0], detail=gate[1])
    # AC-3 funded plan limits: authoritative, under a per-user lock held until the run row commits.
    limit_state = await enforce_funded_limits(db, current_user["user_id"], payload)
    # Keep the Run request lightweight for multi-year scopes. The Funded Studio
    # already performs an authoritative billing/data Preview before Run. Exact
    # selected-candle billing is repeated inside the background worker before
    # credits are consumed, so direct API callers are still protected without
    # making this HTTP request load 1M+ candles.
    instrument_spec = BacktestService._instrument_to_spec(instrument)
    initial_snapshots = build_run_snapshots(profile=profile, phases=profile.phases, risk_tiers=profile.risk_tiers, runtime_config=payload.runtime_config or {}, instrument_spec=instrument_spec)
    rules_validation = _rules_validation(initial_snapshots["funded_profile_snapshot"], payload)
    if not rules_validation["complete"]:
        raise HTTPException(status_code=409, detail=_rules_incomplete_detail(rules_validation))
    risk_plan = {"mode": payload.risk_mode, "phase_number": rules_validation.get("phase_number"), "fixed_risk_pct": _json_safe(payload.fixed_risk_pct), "safety_buffer_pct": _json_safe(payload.safety_buffer_pct), "configured_max_risk_pct": _json_safe(payload.configured_max_risk_pct), "tiers": initial_snapshots["risk_plan_snapshot"]}
    run = FundedBacktestRun(
        user_id=current_user["user_id"], profile_id=profile.id, strategy_id=payload.strategy_id, instrument_id=payload.instrument_id,
        timeframe=payload.timeframe, start_date=payload.start_date, end_date=payload.end_date, initial_capital=profile.account_size,
        status="PENDING", current_phase=rules_validation.get("phase_number") or (profile.phases[0].phase_number if profile.phases else None),
        runtime_config_snapshot=initial_snapshots["runtime_config_snapshot"], instrument_spec_snapshot=initial_snapshots["instrument_spec_snapshot"],
        funded_profile_snapshot=initial_snapshots["funded_profile_snapshot"], risk_plan_snapshot=risk_plan, rule_engine_version=FUNDED_RULE_ENGINE_VERSION,
        summary_json={
            "execution_progress": 5,
            "execution_message": "Funded backtest queued.",
            "execution_started_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    db.add(run)
    await db.flush()
    run.status = "RUNNING"
    await db.commit()

    dispatch_mode = "background"
    try:
        from ...celery_app import celery_app, is_celery_available, is_celery_worker_available
        if is_celery_available() and is_celery_worker_available():
            celery_app.send_task(
                "app.tasks.run_funded_backtest_v2_task",
                args=[str(run.id), str(current_user["user_id"]), payload.model_dump(mode="json"), str(current_user.get("role") or "")],
            )
            dispatch_mode = "celery"
        else:
            from ...tasks import run_funded_backtest_v2_fallback
            background_tasks.add_task(
                run_funded_backtest_v2_fallback,
                str(run.id),
                str(current_user["user_id"]),
                payload.model_dump(mode="json"),
                str(current_user.get("role") or ""),
            )
    except Exception:
        from ...tasks import run_funded_backtest_v2_fallback
        background_tasks.add_task(
            run_funded_backtest_v2_fallback,
            str(run.id),
            str(current_user["user_id"]),
            payload.model_dump(mode="json"),
            str(current_user.get("role") or ""),
        )
        dispatch_mode = "background"

    activity_logger.info(
        "FUNDED BACKTEST queued | run=%s | mode=%s | strategy=%s | instrument=%s | timeframe=%s | range=%s..%s",
        run.id, dispatch_mode, getattr(strategy, "name", payload.strategy_id),
        getattr(instrument, "symbol", payload.instrument_id), payload.timeframe, payload.start_date, payload.end_date,
    )

    return success_response({
        "funded_backtest_id": str(run.id),
        "status": "RUNNING",
        "progress": 5,
        "started_at": (run.summary_json or {}).get("execution_started_at"),
        "current_phase": run.current_phase,
        "final_balance": run.final_balance,
        "final_equity": run.final_equity,
        "trades_processed": 0,
        "execution_mode": dispatch_mode,
        "message": "Funded backtest started in the background. You can leave this page while it continues.",
        "plan_limits": {
            **limit_state,
            "used_today": limit_state["used_today"] + 1,
            "remaining_today": max(limit_state["remaining_today"] - 1, 0) if limit_state["remaining_today"] is not None else None,
            "active_runs": limit_state["active_runs"] + 1,
            "remaining_concurrent": max(limit_state["remaining_concurrent"] - 1, 0) if limit_state["remaining_concurrent"] is not None else None,
        },
    }, "Funded backtest queued")


FUNDED_STALE_RUN_SECONDS = int(os.getenv("FUNDED_STALE_RUN_SECONDS", "7200") or 7200)


async def _claim_run_execution(db: AsyncSession, run_id: UUID) -> bool:
    """Transaction-scoped claim so a duplicated task cannot execute the same run twice.

    Credits, results and the final status commit in one transaction, so the claim is
    held exactly as long as the work it protects; a crashed worker releases it.
    """
    get_bind = getattr(db, "get_bind", None)
    bind = get_bind() if callable(get_bind) else None
    if getattr(getattr(bind, "dialect", None), "name", "") != "postgresql":
        return True
    result = await db.execute(text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": f"funded_run:{run_id}"})
    return bool(result.scalar())


def _stale_running_run(run, now: datetime | None = None) -> bool:
    """A RUNNING run whose worker has not reported progress for FUNDED_STALE_RUN_SECONDS."""
    if str(run.status or "").upper() not in FUNDED_ACTIVE_STATUSES:
        return False
    summary = run.summary_json or {}
    stamps = [summary.get("execution_heartbeat_at"), summary.get("execution_started_at")]
    latest = None
    for value in stamps:
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            continue
        parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        latest = parsed if latest is None or parsed > latest else latest
    if latest is None and getattr(run, "created_at", None) is not None:
        latest = run.created_at if run.created_at.tzinfo else run.created_at.replace(tzinfo=timezone.utc)
    if latest is None:
        return False
    return ((now or datetime.now(timezone.utc)) - latest).total_seconds() > FUNDED_STALE_RUN_SECONDS


async def _expire_stale_run(db: AsyncSession, run) -> bool:
    """Mark an interrupted run terminal. Nothing was charged: credits commit only with results."""
    if not _stale_running_run(run):
        return False
    summary = dict(run.summary_json or {})
    run.status = "SIMULATION_ERROR"
    run.failure_reason = "Funded backtest worker stopped before completion (no progress heartbeat). No credits were charged; run it again."
    run.summary_json = {**summary, "status": "SIMULATION_ERROR", "error_code": "WORKER_INTERRUPTED", "technical_error": run.failure_reason, "credits_consumed": 0}
    await db.commit()
    return True


async def _execute_funded_backtest_run(
    db: AsyncSession,
    run_id: UUID,
    payload: FundedRunRequest,
    user_id: str,
    user_role: str = "",
    progress_callback=None,
):
    """Execute a previously-created funded run outside the HTTP request."""
    execution_started = time_module.perf_counter()

    async def emit_progress(progress: int, message: str) -> None:
        if progress_callback is None:
            return
        try:
            await progress_callback(int(progress), str(message))
        except Exception:
            logger.exception("Funded backtest progress callback failed for %s", run_id)

    run = await db.get(FundedBacktestRun, run_id)
    if run is None:
        raise RuntimeError(f"Funded backtest run {run_id} no longer exists")
    # Restart safety: a redelivered or duplicated task never re-runs (or re-bills) a
    # finished run, and two workers never execute the same run concurrently.
    if str(run.status or "").upper() not in (*FUNDED_ACTIVE_STATUSES, "QUEUED"):
        return success_response({"funded_backtest_id": str(run.id), "status": run.status, "summary": run.summary_json or {},
                                 "already_finished": True}, "Funded backtest already finished")
    if not await _claim_run_execution(db, run.id):
        return success_response({"funded_backtest_id": str(run.id), "status": run.status, "duplicate_execution": True},
                                "Funded backtest is already executing in another worker")
    current_user = {"user_id": user_id, "role": user_role}
    profile, strategy, instrument = await _validate_run_references(db, payload, current_user)
    activity_logger.info(
        "FUNDED BACKTEST start | run=%s | strategy=%s | instrument=%s | timeframe=%s | range=%s..%s",
        run_id, getattr(strategy, "name", payload.strategy_id), getattr(instrument, "symbol", payload.instrument_id),
        payload.timeframe, payload.start_date, payload.end_date,
    )
    await emit_progress(10, "Validating funded rules and billing.")
    billing, _ = await build_funded_credit_quote(
        db,
        payload=payload,
        instrument=instrument,
        user_id=str(user_id),
    )
    instrument_spec = BacktestService._instrument_to_spec(instrument)

    # Credits are consumed before the source run, so re-check trading costs first:
    # data or Market Master settings may have changed since the run was queued.
    cost_check = await _check_funded_trading_costs(db, payload, instrument, instrument_spec)
    gate = BacktestService.preview_gate_error((payload.runtime_config or {}).get("costs"), cost_check)
    if gate is not None:
        run.status = "SIMULATION_ERROR"
        run.failure_reason = gate[1]["message"]
        run.summary_json = {
            "status": "SIMULATION_ERROR",
            "technical_error": gate[1]["message"],
            "error_code": gate[1]["code"],
            "engine_version": FUNDED_RULE_ENGINE_VERSION,
        }
        await db.commit()
        raise HTTPException(status_code=gate[0], detail={**gate[1], "funded_backtest_id": str(run.id)})

    # Funded V1: the phase and rules come from the run's immutable snapshot, never the live
    # profile. Incomplete rules stop the run here, before any credits are consumed.
    run_snapshot = run.funded_profile_snapshot or {}
    rules_validation = _rules_validation(run_snapshot, payload)
    if not rules_validation["complete"]:
        detail = _rules_incomplete_detail(rules_validation)
        run.status = RULES_INCOMPLETE
        run.failure_reason = detail["message"]
        run.summary_json = {"status": RULES_INCOMPLETE, "rules_issues": detail["issues"], "error_code": RULES_INCOMPLETE,
                            "engine_version": FUNDED_RULE_ENGINE_VERSION, "credits_consumed": 0}
        await db.commit()
        return success_response({"funded_backtest_id": str(run.id), "status": RULES_INCOMPLETE, "summary": run.summary_json}, detail["message"])

    consumption: dict[str, Any] | None = None
    try:
        try:
            consumption = await CreditManagementService.consume_credits_for_backtest(
                db=db,
                user_id=str(current_user["user_id"]),
                total_cost=Decimal(str(billing.get("credit_cost") or 0)),
                description=(
                    f"Funded backtest run {run.id}: {getattr(instrument, 'symbol', payload.instrument_id)} {payload.timeframe} "
                    f"{payload.start_date.isoformat()} to {payload.end_date.isoformat()} | "
                    f"billable candles: {billing.get('billable_candles') or 0} | "
                    f"rule: {billing.get('pricing_rule') or 'Credit expense rule'}"
                ),
                job_id=None,
                auto_commit=False,
            )
        except ValueError as exc:
            await db.rollback()
            persisted_run = await db.get(FundedBacktestRun, run.id)
            if persisted_run is not None:
                persisted_run.status = "SIMULATION_ERROR"
                persisted_run.failure_reason = str(exc)
                persisted_run.summary_json = {
                    "status": "SIMULATION_ERROR",
                    "technical_error": str(exc),
                    "billing": _json_safe(billing),
                    "engine_version": FUNDED_RULE_ENGINE_VERSION,
                }
                await db.commit()
            balances = billing.get("balances") or {}
            raise HTTPException(status_code=402, detail={
                "code": "INSUFFICIENT_CREDITS",
                "message": str(exc) or "Insufficient credits for funded backtest.",
                "needed": int(billing.get("credit_cost") or 0),
                "balance": int(balances.get("total_available") or 0),
                "funded_backtest_id": str(run.id),
                "action": {"upgrade_url": "/pricing", "topup_url": "/credits"},
            }) from exc

        source_runtime_capital = Decimal(str((((payload.runtime_config or {}).get("risk") or {}).get("initial_capital") or 100000)))
        await emit_progress(20, "Generating strategy opportunities for funded simulation.")

        async def source_progress(progress: int, message: str) -> None:
            # Map the ordinary source-engine stages into the funded 20-70% band.
            mapped = 20 + int(max(0, min(100, progress)) * 0.5)
            await emit_progress(min(70, mapped), message)

        source = await BacktestService.run_backtest(
            db=db, strategy_id=payload.strategy_id, instrument_id=payload.instrument_id, timeframe=payload.timeframe,
            start_date=payload.start_date, end_date=payload.end_date, initial_capital=source_runtime_capital,
            advanced_filters=payload.advanced_filters, runtime_config=payload.runtime_config, strategy_preset_id=payload.strategy_preset_id,
            opportunity_mode=True, progress_callback=source_progress, activity_label=f"FUNDED SOURCE run={run_id}",
            warmup_candles=BacktestService.HISTORICAL_WARMUP_CANDLES,
        )
        await emit_progress(75, f"Generated {len(source.result.trades):,} strategy opportunities. Running funded rules.")
        run.runtime_config_snapshot = _json_safe(source.runtime_config or {})
        run.instrument_spec_snapshot = _json_safe(source.instrument_spec or instrument_spec)
        opportunities = [FundedOpportunity.from_source_trade(t, i) for i, t in enumerate(source.result.trades, start=1)]
        snapshot = run.funded_profile_snapshot or {}
        profile_snapshot = snapshot.get("profile") or {}
        payout_rules = dict(profile_snapshot.get("payout_config") or {})
        profile_rules = dict(profile_snapshot.get("rules_json") or {})
        for key in ("daily_drawdown_pct", "daily_drawdown_mode", "max_drawdown_pct", "max_drawdown_mode"):
            if key in profile_rules and key not in payout_rules:
                payout_rules[key] = profile_rules[key]
        simulation_started = time_module.perf_counter()
        activity_logger.info(
            "FUNDED BACKTEST simulation | run=%s | opportunities=%s",
            run_id,
            len(opportunities),
        )
        heartbeat_seconds = max(30, int(os.getenv("BACKTEST_HEARTBEAT_LOG_SECONDS", "60") or 60))

        async def funded_simulator_heartbeat() -> None:
            while True:
                await asyncio.sleep(heartbeat_seconds)
                await emit_progress(78, "Running funded rules.")  # refreshes the stale-run heartbeat
                activity_logger.info(
                    "FUNDED BACKTEST still running | run=%s | stage=rule-simulation | opportunities=%s | elapsed=%.0fs",
                    run_id,
                    len(opportunities),
                    time_module.perf_counter() - simulation_started,
                )

        simulator_heartbeat_task = asyncio.create_task(funded_simulator_heartbeat())
        try:
            # The funded rule simulator is CPU-bound. Run it off the async event
            # loop so status polling and the rest of the API remain responsive.
            if rules_validation["mode"] == "SINGLE_PHASE_V1":
                phase_rules = resolve_phase_rules(profile_snapshot, list(snapshot.get("phases") or []), rules_validation["phase_number"])
                output = await asyncio.to_thread(
                    FundedPhaseSimulator().simulate,
                    rules=phase_rules, instrument_spec=run.instrument_spec_snapshot, opportunities=opportunities,
                    risk_mode=payload.risk_mode, fixed_risk_pct=payload.fixed_risk_pct, risk_tiers=snapshot.get("risk_tiers") or [],
                    safety_buffer_pct=payload.safety_buffer_pct, configured_max_risk_pct=payload.configured_max_risk_pct,
                    cost_settings=(source.runtime_config or {}).get("costs"),
                    range_start=datetime.combine(payload.start_date, dt_time.min, tzinfo=timezone.utc),
                    historical_end_date=payload.end_date,
                )
            else:
                output = await asyncio.to_thread(
                    FundedBacktestSimulator().simulate,
                    initial_balance=run.initial_capital,
                    challenge_type=profile_snapshot.get("challenge_type") or profile.challenge_type,
                    phases=snapshot.get("phases") or [], payout_config=payout_rules,
                    risk_tiers=snapshot.get("risk_tiers") or [], instrument_spec=run.instrument_spec_snapshot,
                    opportunities=opportunities, risk_mode=payload.risk_mode, fixed_risk_pct=payload.fixed_risk_pct,
                    safety_buffer_pct=payload.safety_buffer_pct, configured_max_risk_pct=payload.configured_max_risk_pct,
                    rule_timezone=((profile_snapshot.get("rules_json") or {}).get("rule_timezone") or "UTC"),
                    historical_end_date=payload.end_date,
                    # The exact settings the source run resolved and validated: same spread-aware
                    # trade generation, costs charged once at funded size.
                    cost_settings=(source.runtime_config or {}).get("costs"),
    )
        finally:
            simulator_heartbeat_task.cancel()
            try:
                await simulator_heartbeat_task
            except asyncio.CancelledError:
                pass
        simulation_seconds = time_module.perf_counter() - simulation_started
        await emit_progress(85, f"Funded rule simulation finished in {simulation_seconds:.1f}s. Preparing funded history save.")
        await emit_progress(92, "Saving funded trades, phases, snapshots and summary.")
        await _persist_output(db, run, output)
        run.status = output.status
        run.final_balance = output.final_balance
        run.final_equity = output.final_equity
        run.current_phase = output.current_phase
        run.passed_at = output.passed_at
        run.failed_at = output.failed_at
        run.failure_reason = output.failure_reason
        run.payout_eligible_at = output.payout_eligible_at
        run.calendar_days = int(output.summary.get("calendar_days") or 0)
        run.trading_days = int(output.summary.get("trading_days") or 0)
        run.qualifying_days = int(output.summary.get("qualifying_days") or 0)
        output.summary["source_strategy_name"] = source.strategy_name
        output.summary["source_instrument_symbol"] = source.instrument_symbol
        output.summary["source_trade_count"] = len(source.result.trades)
        output.summary["source_opportunity_count"] = len(source.result.trades)
        output.summary["source_generation_mode"] = "STRATEGY_OPPORTUNITY_MODE"
        # Same historical warmup as Standard Backtest, but funded phases and
        # risk limits only see opportunities entered in the selected period.
        output.summary["source_warmup_context"] = _json_safe(
            (source.result.summary or {}).get("warmup_context") or {}
        )
        output.summary["source_reference_capital"] = str(source_runtime_capital)
        output.summary["source_rejected_trade_count"] = int(getattr(source.result, "rejected_trade_count", 0) or 0)
        output.summary["executed_funded_trade_count"] = len(output.trades)
        output.summary["skipped_funded_opportunities"] = int(output.summary.get("skipped_unsafe_opportunities") or 0)
        if output.status == "INCOMPLETE":
            output.summary["completion_explanation"] = "Historical range ended before all configured phase requirements were satisfied."
        output.summary["payout_ready_at"] = output.payout_ready_at.isoformat() if output.payout_ready_at else None
        output.summary["strategy_snapshot"] = {"id": str(strategy.id), "name": getattr(strategy, "name", None), "lifecycle_status": getattr(strategy, "lifecycle_status", None), "updated_at": _json_safe(getattr(strategy, "updated_at", None))}
        output.summary["billing"] = {
            **_json_safe(billing),
            "included_credits_used": int((consumption or {}).get("included_debited") or 0),
            "wallet_credits_used": int((consumption or {}).get("wallet_debited") or 0),
        }
        output.summary["execution_progress"] = 100
        output.summary["execution_message"] = "Funded backtest completed."
        output.summary["execution_started_at"] = (run.summary_json or {}).get("execution_started_at") or (run.created_at.isoformat() if run.created_at else datetime.now(timezone.utc).isoformat())
        output.summary["execution_duration_seconds"] = round(time_module.perf_counter() - execution_started, 3)
        run.summary_json = _json_safe(output.summary)
        await db.commit()
        await emit_progress(100, "Funded backtest completed.")
        activity_logger.info(
            "FUNDED BACKTEST completed | run=%s | status=%s | source_trades=%s | funded_trades=%s | total=%.2fs",
            run.id, run.status, len(source.result.trades), len(output.trades), time_module.perf_counter() - execution_started,
        )
        return success_response({
            "funded_backtest_id": str(run.id),
            "status": run.status,
            "current_phase": run.current_phase,
            "final_balance": run.final_balance,
            "final_equity": run.final_equity,
            "trades_processed": len(output.trades),
            "summary": run.summary_json,
            "credits": {
                "debited": int(billing.get("credit_cost") or 0),
                "included_debited": int((consumption or {}).get("included_debited") or 0),
                "wallet_debited": int((consumption or {}).get("wallet_debited") or 0),
                "balance_after": int((consumption or {}).get("wallet_balance_after") or 0),
                "included_balance_after": int((consumption or {}).get("included_balance_after") or 0),
                "total_balance_after": int((consumption or {}).get("wallet_balance_after") or 0) + int((consumption or {}).get("included_balance_after") or 0),
                "subscription_state": (consumption or {}).get("subscription_state"),
                "deduction_order": ["subscription", "wallet"],
            },
        }, "Funded backtest completed")
    except HTTPException:
        raise
    except (MarketDataNotFoundError, StrategyNotFoundError, BacktestError, ValueError) as exc:
        run_id = run.id
        await db.rollback()
        persisted_run = await db.get(FundedBacktestRun, run_id)
        if persisted_run is not None:
            persisted_run.status = "SIMULATION_ERROR"
            persisted_run.failure_reason = str(exc)
            persisted_run.summary_json = {"status": "SIMULATION_ERROR", "technical_error": str(exc), "engine_version": FUNDED_RULE_ENGINE_VERSION}
            await db.commit()
        raise HTTPException(status_code=400, detail={"code": "FUNDED_SIMULATION_ERROR", "message": str(exc), "funded_backtest_id": str(run_id)}) from exc
    except Exception as exc:
        run_id = run.id
        await db.rollback()
        persisted_run = await db.get(FundedBacktestRun, run_id)
        if persisted_run is not None:
            persisted_run.status = "SIMULATION_ERROR"
            persisted_run.failure_reason = "Unexpected funded simulation error"
            persisted_run.summary_json = {"status": "SIMULATION_ERROR", "technical_error": str(exc), "engine_version": FUNDED_RULE_ENGINE_VERSION}
            await db.commit()
        raise HTTPException(status_code=500, detail={"code": "FUNDED_SIMULATION_ERROR", "message": "Funded simulation failed unexpectedly", "funded_backtest_id": str(run_id)}) from exc


@router.get("/runs")
@router.get("")
async def list_runs(current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db), page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=200), status_filter: str | None = Query(None, alias="status"), profile_id: UUID | None = None, strategy_id: str | None = None, instrument_id: int | None = None, start_date_from: date | None = None, start_date_to: date | None = None):
    stmt = select(FundedBacktestRun)
    count_stmt = select(func.count()).select_from(FundedBacktestRun)
    filters = [] if _is_admin(current_user) else [FundedBacktestRun.user_id == current_user["user_id"]]
    if status_filter: filters.append(FundedBacktestRun.status == status_filter.upper())
    if profile_id: filters.append(FundedBacktestRun.profile_id == profile_id)
    if strategy_id: filters.append(FundedBacktestRun.strategy_id == strategy_id)
    if instrument_id: filters.append(FundedBacktestRun.instrument_id == instrument_id)
    if start_date_from: filters.append(FundedBacktestRun.start_date >= start_date_from)
    if start_date_to: filters.append(FundedBacktestRun.end_date <= start_date_to)
    for f in filters:
        stmt = stmt.where(f); count_stmt = count_stmt.where(f)
    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    stats_stmt = select(FundedBacktestRun.status, func.count()).group_by(FundedBacktestRun.status)
    for f in ([] if _is_admin(current_user) else [FundedBacktestRun.user_id == current_user["user_id"]]):
        stats_stmt = stats_stmt.where(f)
    status_counts = {str(name): int(count) for name, count in (await db.execute(stats_stmt)).all()}
    rows = (await db.execute(stmt.order_by(FundedBacktestRun.created_at.desc()).offset((page-1)*page_size).limit(page_size))).scalars().all()
    items = []
    for x in rows:
        payload = _run_payload(x)
        summary = x.summary_json or {}
        profile_snapshot = ((x.funded_profile_snapshot or {}).get("profile") or {})
        payload.update({
            "account_name": profile_snapshot.get("name"),
            "provider_name": profile_snapshot.get("provider_name"),
            "challenge_type": profile_snapshot.get("challenge_type"),
            "account_currency": profile_snapshot.get("account_currency") or "USD",
            "strategy_name": summary.get("source_strategy_name"),
            "instrument_symbol": summary.get("source_instrument_symbol"),
            "return_pct": summary.get("return_pct"),
            "max_drawdown_pct": summary.get("max_drawdown_pct"),
            "risk_mode": summary.get("risk_mode") or (x.risk_plan_snapshot or {}).get("mode"),
            "estimated_payout_amount": (summary.get("payout") or {}).get("estimated_payout_amount"),
            "engine_version": summary.get("engine_version") or x.rule_engine_version,
            # Funded-size trading-cost totals as the simulator stored them (absent when the run
            # used no cost model); never derived from the Standard source run.
            **{key: summary[key] for key in FUNDED_COST_SUMMARY_KEYS if key in summary},
        })
        items.append(payload)
    return success_response({"items": items, "page": page, "page_size": page_size, "total": total, "status_counts": status_counts,
                             "summary": await _funded_list_summary(db, filters)})


async def _funded_list_summary(db: AsyncSession, filters: list) -> dict:
    """AC-3: statistics over the complete filtered run set (``status_counts`` above is unchanged).

    Final-balance PnL is only summed within one account currency; runs without a known currency
    are counted separately. Non-numeric summary values are ignored rather than cast.
    """
    from sqlalchemy import Float, case, cast as sa_cast

    def _num(key: str):
        field = FundedBacktestRun.summary_json[key]
        return case((func.jsonb_typeof(field) == "number", sa_cast(field.astext, Float)), else_=None)

    currency = func.upper(func.nullif(func.trim(FundedBacktestRun.funded_profile_snapshot["profile"]["account_currency"].astext), ""))
    base = select(
        func.upper(FundedBacktestRun.status).label("status"),
        _num("return_pct").label("return_pct"),
        _num("max_drawdown_pct").label("max_drawdown_pct"),
        (FundedBacktestRun.final_balance - FundedBacktestRun.initial_capital).label("pnl"),
        currency.label("currency"),
    )
    for f in filters:
        base = base.where(f)
    sub = base.subquery()
    totals = (await db.execute(select(func.count(), func.avg(sub.c.return_pct), func.avg(sub.c.max_drawdown_pct),
                                      func.coalesce(func.sum(case((sub.c.status.in_(("PASSED", "PASS_READY")), 1), else_=0)), 0)))).one()
    statuses = (await db.execute(select(sub.c.status, func.count()).group_by(sub.c.status))).all()
    currencies = (await db.execute(select(sub.c.currency, func.count(), func.coalesce(func.sum(sub.c.pnl), 0))
                                   .where(sub.c.currency.isnot(None), sub.c.pnl.isnot(None)).group_by(sub.c.currency))).all()
    unknown = int((await db.execute(select(func.count()).select_from(sub).where(sub.c.currency.is_(None), sub.c.pnl.isnot(None)))).scalar() or 0)
    rnd = lambda v: round(float(v), 4) if v is not None else None  # noqa: E731
    return {
        "total_runs": int(totals[0] or 0),
        "status_breakdown": {str(name or "UNKNOWN"): int(n) for name, n in statuses},
        "avg_return_pct": rnd(totals[1]),
        "avg_max_drawdown_pct": rnd(totals[2]),
        "passed_runs": int(totals[3] or 0),
        "pnl_by_currency": [{"currency": c, "runs": int(n), "net_profit": rnd(t)} for c, n, t in sorted(currencies, key=lambda r: str(r[0]))],
        "unknown_currency_runs": unknown,
    }


async def _run_report(run, db):
    phases = (await db.execute(select(FundedBacktestPhase).where(FundedBacktestPhase.funded_backtest_id == run.id).order_by(FundedBacktestPhase.phase_number))).scalars().all()
    return {**_run_payload(run), "summary": run.summary_json or {}, "phase_summaries": [{c.name: getattr(p, c.name) for c in p.__table__.columns} for p in phases], "account_snapshot": run.funded_profile_snapshot, "runtime_snapshot": run.runtime_config_snapshot, "instrument_snapshot": run.instrument_spec_snapshot, "risk_plan_snapshot": run.risk_plan_snapshot}


@router.get("/runs/{run_id}")
@router.get("/{run_id}")
async def get_run(run_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    run = await _load_owned_run(db, run_id, current_user)
    await _expire_stale_run(db, run)
    return success_response(await _run_report(run, db))


@router.get("/runs/{run_id}/status")
@router.get("/{run_id}/status")
async def get_run_status(run_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    run = await _load_owned_run(db, run_id, current_user)
    await _expire_stale_run(db, run)
    summary = run.summary_json or {}
    terminal = str(run.status or "").upper() not in {"PENDING", "RUNNING"}
    return success_response({
        "id": str(run.id),
        "status": run.status,
        "progress": 100 if terminal else int(summary.get("execution_progress") or 0),
        "message": summary.get("execution_message") or ("Funded backtest completed." if terminal else "Funded backtest is running."),
        "started_at": summary.get("execution_started_at") or (run.created_at.isoformat() if run.created_at else None),
        "duration_seconds": summary.get("execution_duration_seconds"),
        "current_phase": run.current_phase,
        "trades_processed": summary.get("total_trades", 0),
        "current_balance": run.final_balance,
        "current_equity": run.final_equity,
        "target_progress": (summary.get("progress") or {}).get("target"),
        "trading_days": run.trading_days,
        "qualifying_days": run.qualifying_days,
        "failure_reason": run.failure_reason,
        "payout": summary.get("payout"),
        "technical_error": summary.get("technical_error"),
        "error_code": summary.get("error_code"),
        "rules_issues": summary.get("rules_issues"),
        "outcome_flags": summary.get("outcome_flags"),
    })


@router.get("/{run_id}/trades")
@router.get("/runs/{run_id}/trades")
async def get_run_trades(run_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db), page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=500), phase: int | None = None, side: str | None = None):
    await _load_owned_run(db, run_id, current_user)
    stmt = select(FundedBacktestTrade).where(FundedBacktestTrade.funded_backtest_id == run_id)
    if side: stmt = stmt.where(FundedBacktestTrade.side == side.upper())
    if phase is not None:
        phase_id = (await db.execute(select(FundedBacktestPhase.id).where(FundedBacktestPhase.funded_backtest_id == run_id, FundedBacktestPhase.phase_number == phase))).scalar_one_or_none()
        if phase_id: stmt = stmt.where(FundedBacktestTrade.funded_phase_id == phase_id)
    count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = (await db.execute(stmt.order_by(FundedBacktestTrade.trade_number).offset((page-1)*page_size).limit(page_size))).scalars().all()
    return success_response({"items": [{c.name: getattr(x, c.name) for c in x.__table__.columns} for x in rows], "page": page, "page_size": page_size, "total": total})


@router.get("/{run_id}/trades/{trade_id}/chart-context")
@router.get("/runs/{run_id}/trades/{trade_id}/chart-context")
async def get_funded_trade_chart_context(
    run_id: UUID,
    trade_id: UUID,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return market candles + funded overlays for visual trade verification.

    The funded simulator recalculates position size/PnL but keeps the source
    opportunity entry/exit timestamps and prices. That is enough to render the
    same market candle context without persisting image blobs per trade.
    """
    run = await _load_owned_run(db, run_id, current_user)
    trade = (
        await db.execute(
            select(FundedBacktestTrade).where(
                FundedBacktestTrade.id == trade_id,
                FundedBacktestTrade.funded_backtest_id == run_id,
            )
        )
    ).scalar_one_or_none()
    if trade is None:
        raise HTTPException(status_code=404, detail="Funded trade not found or not accessible")

    instrument_symbol = (
        await db.execute(select(Instrument.symbol).where(Instrument.id == run.instrument_id))
    ).scalar_one_or_none()

    candles = []
    lookup_meta: dict[str, Any] = {}
    warning = None
    try:
        candles, lookup_meta = await load_trade_chart_candles(
            db,
            instrument_id=run.instrument_id,
            timeframe=run.timeframe,
            entry_time=trade.entry_time,
            exit_time=trade.exit_time,
            candles_before=50,
            candles_after=30,
            allow_legacy_ist_shift_fallback=True,
        )
        warning = lookup_meta.get("warning")
    except Exception:
        warning = "No candle data found for this funded trade context."

    chart_entry_time = iso_utc(trade.entry_time)
    chart_exit_time = iso_utc(trade.exit_time)
    if candles and int(lookup_meta.get("lookup_shift_minutes") or 0) != 0:
        chart_entry_time = lookup_meta.get("lookup_entry_time") or chart_entry_time
        chart_exit_time = lookup_meta.get("lookup_exit_time") or chart_exit_time

    trade_payload = {c.name: getattr(trade, c.name) for c in trade.__table__.columns}
    trade_payload = _json_safe(trade_payload)
    trade_payload["entry_time"] = iso_utc(trade.entry_time)
    trade_payload["exit_time"] = iso_utc(trade.exit_time)

    return success_response(
        {
            "trade": trade_payload,
            "candles": candles,
            "overlays": {
                "side": trade.side,
                "entry_price": _json_safe(trade.entry_price),
                "exit_price": _json_safe(trade.exit_price),
                "stop_loss": _json_safe(trade.stop_loss),
                "target": _json_safe(trade.target),
                "entry_time": chart_entry_time,
                "exit_time": chart_exit_time,
                "exit_reason": trade.exit_type,
                "signal_reason": None,
                "pnl": _json_safe(trade.pnl),
                "r_multiple": _json_safe(trade.r_multiple),
            },
            "meta": {
                "instrument_symbol": instrument_symbol,
                "timeframe": run.timeframe,
                "funded_backtest_id": str(run.id),
                "funded_trade_id": str(trade.id),
                "source_trade_id": trade.source_trade_id,
                "candles_before": 50,
                "candles_after": 30,
                "warning": warning,
                "market_timestamp_storage": lookup_meta.get("market_timestamp_storage"),
                "lookup_shift_minutes": lookup_meta.get("lookup_shift_minutes", 0),
                "lookup_entry_time": lookup_meta.get("lookup_entry_time"),
                "lookup_exit_time": lookup_meta.get("lookup_exit_time"),
                "source": "funded_trade",
            },
        }
    )


@router.get("/{run_id}/days")
@router.get("/runs/{run_id}/days")
async def get_run_days(run_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await _load_owned_run(db, run_id, current_user)
    rows = (await db.execute(select(FundedBacktestDailySnapshot).where(FundedBacktestDailySnapshot.funded_backtest_id == run_id).order_by(FundedBacktestDailySnapshot.trading_date))).scalars().all()
    return success_response([daily_snapshot_payload(x) for x in rows])


@router.get("/{run_id}/events")
@router.get("/runs/{run_id}/events")
async def get_run_events(run_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db), page: int = Query(1, ge=1), page_size: int = Query(200, ge=1, le=500)):
    await _load_owned_run(db, run_id, current_user)
    total = int((await db.execute(select(func.count()).select_from(FundedBacktestEvent).where(FundedBacktestEvent.funded_backtest_id == run_id))).scalar_one() or 0)
    rows = (await db.execute(select(FundedBacktestEvent).where(FundedBacktestEvent.funded_backtest_id == run_id).order_by(FundedBacktestEvent.event_timestamp, FundedBacktestEvent.created_at).offset((page-1)*page_size).limit(page_size))).scalars().all()
    return success_response({"items": [{c.name: getattr(x, c.name) for c in x.__table__.columns} for x in rows], "page": page, "page_size": page_size, "total": total})


@router.get("/{run_id}/equity")
@router.get("/runs/{run_id}/equity")
async def get_run_equity(run_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    run = await _load_owned_run(db, run_id, current_user)
    phase_rows = (await db.execute(select(FundedBacktestPhase).where(FundedBacktestPhase.funded_backtest_id == run_id))).scalars().all()
    phase_numbers = {p.id: p.phase_number for p in phase_rows}
    trades = (await db.execute(select(FundedBacktestTrade).where(FundedBacktestTrade.funded_backtest_id == run_id).order_by(FundedBacktestTrade.trade_number))).scalars().all()
    points = []
    if trades:
        first = trades[0]
        points.append({"sequence": 0, "timestamp": first.entry_time, "balance": first.balance_before_trade, "equity": first.equity_before_trade, "daily_dd_pct": None, "max_dd_pct": None, "phase": phase_numbers.get(first.funded_phase_id), "event": "START"})
    for t in trades:
        points.append({"sequence": t.trade_number, "timestamp": t.exit_time or t.entry_time, "balance": t.balance_after_trade, "equity": t.equity_after_trade, "daily_dd_pct": t.daily_dd_pct_used, "max_dd_pct": t.max_dd_pct_used, "phase": phase_numbers.get(t.funded_phase_id), "event": t.rule_event})
    return success_response({"items": points, "mode": "CLOSED_TRADE", "drawdown_evaluation_mode": (run.summary_json or {}).get("drawdown_evaluation_mode", "TRADE_LEVEL")})


async def _all_report_rows(run_id: UUID, db: AsyncSession):
    phases = (await db.execute(select(FundedBacktestPhase).where(FundedBacktestPhase.funded_backtest_id == run_id).order_by(FundedBacktestPhase.phase_number))).scalars().all()
    trades = (await db.execute(select(FundedBacktestTrade).where(FundedBacktestTrade.funded_backtest_id == run_id).order_by(FundedBacktestTrade.trade_number))).scalars().all()
    days = (await db.execute(select(FundedBacktestDailySnapshot).where(FundedBacktestDailySnapshot.funded_backtest_id == run_id).order_by(FundedBacktestDailySnapshot.trading_date))).scalars().all()
    events = (await db.execute(select(FundedBacktestEvent).where(FundedBacktestEvent.funded_backtest_id == run_id).order_by(FundedBacktestEvent.event_timestamp, FundedBacktestEvent.created_at))).scalars().all()
    def rows(items):
        return [{c.name: getattr(x, c.name) for c in x.__table__.columns} for x in items]
    return rows(phases), rows(trades), rows(days), rows(events)


@router.get("/{run_id}/export/trades.csv", dependencies=[Depends(require_feature("advanced_exports"))])
async def export_funded_trades_csv(run_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await _load_owned_run(db, run_id, current_user)
    _, trades, _, _ = await _all_report_rows(run_id, db)
    fields = ["trade_number","funded_phase_id","entry_time","exit_time","side","entry_price","stop_loss","target","exit_price","selected_risk_tier_name","requested_risk_pct","effective_risk_pct","actual_risk_amount","calculated_lot_size","calculated_quantity","intended_entry_price","fill_entry_price","intended_exit_price","fill_exit_price","pnl","gross_pnl","spread_cost","commission_cost","slippage_cost","total_cost","r_multiple","balance_before_trade","balance_after_trade","daily_dd_pct_used","max_dd_pct_used","account_state_after_trade"]
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    csv_rows = []
    for row in trades:
        safe_row = {k: _json_safe(v) for k, v in row.items()}
        if row.get("entry_time"):
            safe_row["entry_time"] = format_kolkata_datetime(row.get("entry_time"), fallback="", include_timezone=True)
        if row.get("exit_time"):
            safe_row["exit_time"] = format_kolkata_datetime(row.get("exit_time"), fallback="", include_timezone=True)
        csv_rows.append(safe_row)
    writer.writerows(csv_rows)
    content = out.getvalue().encode("utf-8")
    return StreamingResponse(io.BytesIO(content), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="funded-backtest-{run_id}-trades.csv"'})


@router.get("/{run_id}/export/excel", dependencies=[Depends(require_feature("advanced_exports"))])
async def export_funded_excel(run_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    run = await _load_owned_run(db, run_id, current_user)
    report = await _run_report(run, db)
    phases, trades, days, events = await _all_report_rows(run_id, db)
    content = build_funded_excel(_json_safe(report), _json_safe(phases), _json_safe(trades), _json_safe(days), _json_safe(events))
    return StreamingResponse(io.BytesIO(content), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="funded-backtest-{run_id}.xlsx"'})


@router.get("/{run_id}/export/pdf", dependencies=[Depends(require_feature("advanced_exports"))])
async def export_funded_pdf(run_id: UUID, current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    run = await _load_owned_run(db, run_id, current_user)
    report = await _run_report(run, db)
    phases, _, days, events = await _all_report_rows(run_id, db)
    content = build_funded_pdf(_json_safe(report), _json_safe(phases), _json_safe(days), _json_safe(events))
    return StreamingResponse(io.BytesIO(content), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="funded-backtest-{run_id}.pdf"'})

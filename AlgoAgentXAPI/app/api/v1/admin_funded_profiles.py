"""Admin -> Funded Profiles: global template management and read-only oversight of user profiles.

Reuses the Funded Profile Manager (funded_backtests.py): the same FundedAccountProfile rows, immutable
version snapshots, optimistic version token, rule validation and duplicate/lineage logic. Template
writes delegate to those endpoints (which also write the hash-chained admin audit entry); this router
only adds the admin gate (get_admin_user: admin role + MFA, re-read uncached) and template-only checks.

Oversight is read-only: admins can inspect any user's private profile, its versions and the funded
broker accounts frozen to it, but never edit a user's private profile or account assignment here.
Broker credentials are never selected; account numbers are masked.
"""
from __future__ import annotations

from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, and_, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload, selectinload

from ...core.dependencies import get_admin_user, get_db
from ...db.models import (
    BrokerAccount,
    FundedAccountProfile,
    FundedBrokerAccountState,
    StrategyDeployment,
    User,
)
from ...schemas.funded_backtests import FundedProfileCreate, FundedProfileUpdate
from ...services.support_kb.audit import record_audit
from ...utils.api_response import success_response
from . import funded_backtests as funded

router = APIRouter()

PROFILE_TYPES = {"ALL", "TEMPLATE", "PRIVATE"}
ASSIGNMENT_FILTERS = {"ALL", "ASSIGNED", "UNASSIGNED"}
STATUS_FILTERS = {"ALL", "ACTIVE", "INACTIVE"}


def mask_account_number(value: Any) -> Optional[str]:
    """Last four characters only; never the full broker login."""
    text = str(value or "").strip()
    if not text:
        return None
    return "****" if len(text) <= 4 else f"****{text[-4:]}"


def _frozen_version(snapshot: Any) -> int:
    profile = (snapshot or {}).get("profile") if isinstance(snapshot, dict) else None
    try:
        return int((profile or {}).get("version") or 1)
    except (TypeError, ValueError):
        return 1


def funded_state_noloads():
    # The state's eager broker_account/profile joins are not needed (and would load credential columns).
    return (noload(FundedBrokerAccountState.broker_account), noload(FundedBrokerAccountState.profile))


def _owner_payload(user: User | None) -> dict | None:
    if user is None:
        return None
    return {"id": str(user.id), "email": user.email, "name": user.fullname or None}


async def _template_or_404(db: AsyncSession, profile_id: UUID) -> FundedAccountProfile:
    await funded._require_profile_version_schema(db)
    row = (await db.execute(select(FundedAccountProfile).where(
        FundedAccountProfile.id == profile_id, FundedAccountProfile.is_template.is_(True)))).scalar_one_or_none()
    await db.rollback()   # read-only check; the delegated endpoint opens its own transaction
    if row is None:
        raise HTTPException(status_code=404, detail="Global funded template not found")
    return row


# --------------------------------------------------------------------------- usage aggregates

_ASSIGNMENT_COLUMNS = (
    FundedBrokerAccountState.id, FundedBrokerAccountState.profile_id, FundedBrokerAccountState.broker_account_id,
    FundedBrokerAccountState.user_id, FundedBrokerAccountState.phase_number, FundedBrokerAccountState.status,
    FundedBrokerAccountState.protection_status, FundedBrokerAccountState.profile_snapshot,
    FundedBrokerAccountState.snapshot_taken_at, FundedBrokerAccountState.updated_at,
    BrokerAccount.broker_name, BrokerAccount.account_label, BrokerAccount.mode, BrokerAccount.login_id,
    User.email, User.fullname,
)


def _assignment_summary(row) -> dict:
    return {
        "account_state_id": str(row.id),
        "broker_account_id": str(row.broker_account_id),
        "owner_email": row.email,
        "owner_name": row.fullname or None,
        "broker_name": row.broker_name,
        "account_label": row.account_label,
        "account_mode": row.mode,
        "account_number_masked": mask_account_number(row.login_id),
        "phase_number": int(row.phase_number),
        "status": row.status,
        "protection_status": row.protection_status,
        "frozen_profile_version": _frozen_version(row.profile_snapshot),
        "snapshot_taken_at": row.snapshot_taken_at,
        "updated_at": row.updated_at,
    }


async def _assignments_by_profile(db: AsyncSession, profile_ids: list[UUID]) -> dict[str, list[dict]]:
    if not profile_ids:
        return {}
    rows = (await db.execute(
        select(*_ASSIGNMENT_COLUMNS)
        .join(BrokerAccount, and_(BrokerAccount.id == FundedBrokerAccountState.broker_account_id,
                                  BrokerAccount.user_id == FundedBrokerAccountState.user_id))
        .join(User, User.id == FundedBrokerAccountState.user_id)
        .where(FundedBrokerAccountState.profile_id.in_(profile_ids))
        .order_by(FundedBrokerAccountState.updated_at.desc())
    )).all()
    out: dict[str, list[dict]] = {}
    for row in rows:
        out.setdefault(str(row.profile_id), []).append(_assignment_summary(row))
    return out


async def _count_by(db: AsyncSession, column, profile_ids: list[UUID]) -> dict[str, int]:
    if not profile_ids:
        return {}
    rows = (await db.execute(select(column, func.count()).where(column.in_(profile_ids)).group_by(column))).all()
    return {str(key): int(count) for key, count in rows}


def _summary_row(profile: FundedAccountProfile, owner: User | None, assignments: list[dict], deployments: int, copies: int) -> dict:
    primary = assignments[0] if assignments else None
    return {
        "id": str(profile.id),
        "name": profile.name,
        "profile_type": "TEMPLATE" if profile.is_template else "PRIVATE",
        "owner": _owner_payload(owner),
        "provider_name": profile.provider_name,
        "challenge_type": profile.challenge_type,
        "phase_count": len(profile.phases or []),
        "account_size": profile.account_size,
        "account_currency": profile.account_currency,
        "version": int(profile.version or 1),
        "is_active": bool(profile.is_active),
        "rule_status": funded._profile_validation(profile)["status"],
        "source_template_id": str(profile.source_template_id) if profile.source_template_id else None,
        "source_template_version": profile.source_template_version,
        "assignment_status": "ASSIGNED" if assignments else "UNASSIGNED",
        "assigned_account_count": len(assignments),
        "primary_assignment": primary,
        "deployment_count": deployments,
        "copy_count": copies,
        "created_at": profile.created_at,
        "updated_at": profile.updated_at,
    }


async def _summaries(db: AsyncSession, rows: list[tuple[FundedAccountProfile, User | None]]) -> list[dict]:
    ids = [p.id for p, _ in rows]
    assignments = await _assignments_by_profile(db, ids)
    deployments = await _count_by(db, StrategyDeployment.funded_profile_id, ids)
    copies = await _count_by(db, FundedAccountProfile.source_template_id, ids)
    return [_summary_row(p, owner, assignments.get(str(p.id), []), deployments.get(str(p.id), 0), copies.get(str(p.id), 0))
            for p, owner in rows]


def _profile_query():
    return (select(FundedAccountProfile, User)
            .outerjoin(User, User.id == FundedAccountProfile.user_id)
            .options(selectinload(FundedAccountProfile.phases), selectinload(FundedAccountProfile.risk_tiers)))


# --------------------------------------------------------------------------- global templates


@router.get("/templates")
async def list_templates(include_inactive: bool = True, admin: dict = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    await funded._require_profile_version_schema(db)
    stmt = _profile_query().where(FundedAccountProfile.is_template.is_(True))
    if not include_inactive:
        stmt = stmt.where(FundedAccountProfile.is_active.is_(True))
    rows = (await db.execute(stmt.order_by(FundedAccountProfile.is_active.desc(), FundedAccountProfile.name))).unique().all()
    summaries = await _summaries(db, [(p, u) for p, u in rows])
    profiles = {str(p.id): funded._profile_payload(p) for p, _ in rows}
    return success_response([{**profiles[s["id"]], "usage": s} for s in summaries])


@router.post("/templates", status_code=201)
async def create_template(payload: FundedProfileCreate, admin: dict = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    return await funded.create_profile(payload.model_copy(update={"is_template": True}), current_user=admin, db=db)


@router.put("/templates/{profile_id}")
async def update_template(profile_id: UUID, payload: FundedProfileUpdate, admin: dict = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    await _template_or_404(db, profile_id)
    return await funded.update_profile(profile_id, payload.model_copy(update={"is_template": True}), current_user=admin, db=db)


@router.post("/templates/{profile_id}/activate")
async def activate_template(profile_id: UUID, admin: dict = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    await _template_or_404(db, profile_id)
    return await funded.activate_profile(profile_id, current_user=admin, db=db)


@router.post("/templates/{profile_id}/deactivate")
async def deactivate_template(profile_id: UUID, admin: dict = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    """Hidden from new assignments/runs; existing accounts keep their frozen snapshots."""
    await _template_or_404(db, profile_id)
    return await funded.deactivate_profile(profile_id, current_user=admin, db=db)


@router.get("/templates/{profile_id}/versions")
async def template_versions(profile_id: UUID, admin: dict = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    await _template_or_404(db, profile_id)
    return await funded.list_profile_versions(profile_id, current_user=admin, db=db)


# --------------------------------------------------------------------------- oversight (read-only)


@router.get("/profiles")
async def list_all_profiles(
    q: Optional[str] = Query(None, max_length=200),
    profile_type: str = Query("ALL"),
    challenge_type: Optional[str] = Query(None, max_length=40),
    status: str = Query("ALL"),
    assignment: str = Query("ALL"),
    user_id: Optional[UUID] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    admin: dict = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Every funded profile across all users (private profiles + global templates), filterable."""
    await funded._require_profile_version_schema(db)
    profile_type, status, assignment = profile_type.upper(), status.upper(), assignment.upper()
    if profile_type not in PROFILE_TYPES or status not in STATUS_FILTERS or assignment not in ASSIGNMENT_FILTERS:
        raise HTTPException(status_code=422, detail="Invalid profile_type, status or assignment filter")
    conditions = []
    if profile_type != "ALL":
        conditions.append(FundedAccountProfile.is_template.is_(profile_type == "TEMPLATE"))
    if status != "ALL":
        conditions.append(FundedAccountProfile.is_active.is_(status == "ACTIVE"))
    if challenge_type:
        conditions.append(FundedAccountProfile.challenge_type == challenge_type.strip().upper())
    if user_id is not None:
        conditions.append(FundedAccountProfile.user_id == user_id)
    if assignment != "ALL":
        assigned = exists().where(FundedBrokerAccountState.profile_id == FundedAccountProfile.id)
        conditions.append(assigned if assignment == "ASSIGNED" else ~assigned)
    if q and q.strip():
        like = f"%{q.strip()}%"
        conditions.append(or_(FundedAccountProfile.name.ilike(like), FundedAccountProfile.provider_name.ilike(like),
                              User.email.ilike(like), User.fullname.ilike(like),
                              cast(FundedAccountProfile.user_id, String).ilike(like),
                              cast(FundedAccountProfile.id, String).ilike(like)))
    base = select(FundedAccountProfile.id).outerjoin(User, User.id == FundedAccountProfile.user_id).where(*conditions)
    total = int((await db.execute(select(func.count()).select_from(base.subquery()))).scalar() or 0)
    rows = (await db.execute(
        _profile_query().where(*conditions)
        .order_by(FundedAccountProfile.updated_at.desc(), FundedAccountProfile.id)
        .offset((page - 1) * page_size).limit(page_size)
    )).unique().all()
    counts = (await db.execute(select(FundedAccountProfile.is_template, func.count()).group_by(FundedAccountProfile.is_template))).all()
    totals = {"templates": 0, "private": 0}
    for is_template, count in counts:
        totals["templates" if is_template else "private"] = int(count)
    return success_response({
        "items": await _summaries(db, [(p, u) for p, u in rows]),
        "total": total, "page": page, "page_size": page_size, "totals": totals,
    })


@router.get("/profiles/{profile_id}")
async def get_profile_oversight(profile_id: UUID, admin: dict = Depends(get_admin_user), db: AsyncSession = Depends(get_db)):
    """Rules, phases, versions, owner, and every funded account frozen to this profile (read-only)."""
    await funded._require_profile_version_schema(db)
    row = (await db.execute(_profile_query().where(FundedAccountProfile.id == profile_id))).unique().one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Funded account profile not found")
    profile, owner = row
    summary = (await _summaries(db, [(profile, owner)]))[0]
    accounts = (await db.execute(
        select(FundedBrokerAccountState, BrokerAccount.broker_name, BrokerAccount.account_label, BrokerAccount.mode,
               BrokerAccount.login_id, BrokerAccount.status.label("broker_status"), User.email, User.fullname)
        .join(BrokerAccount, and_(BrokerAccount.id == FundedBrokerAccountState.broker_account_id,
                                  BrokerAccount.user_id == FundedBrokerAccountState.user_id))
        .join(User, User.id == FundedBrokerAccountState.user_id)
        .options(*funded_state_noloads())
        .where(FundedBrokerAccountState.profile_id == profile.id)
        .order_by(FundedBrokerAccountState.updated_at.desc())
    )).all()
    current_version = int(profile.version or 1)
    account_rows = []
    for state, broker_name, label, mode, login_id, broker_status, email, fullname in accounts:
        frozen = _frozen_version(state.profile_snapshot)
        account_rows.append({
            "account_state_id": str(state.id), "broker_account_id": str(state.broker_account_id),
            "owner_email": email, "owner_name": fullname or None,
            "broker_name": broker_name, "account_label": label, "account_mode": mode, "broker_status": broker_status,
            "account_number_masked": mask_account_number(login_id),
            "phase_number": int(state.phase_number),
            "phase_name": (state.phase_rules_snapshot or {}).get("phase_name"),
            "frozen_profile_version": frozen, "behind_current_version": frozen < current_version,
            "snapshot_taken_at": state.snapshot_taken_at, "rule_engine_version": state.rule_engine_version,
            "rule_timezone": state.rule_timezone, "daily_reset_time": state.daily_reset_time,
            "initial_account_size": state.initial_account_size, "account_currency": state.account_currency,
            "status": state.status, "lock_reason": state.lock_reason, "breach_rule": state.breach_rule,
            "protection_status": state.protection_status,
            "last_verified_balance": state.last_verified_balance, "last_verified_equity": state.last_verified_equity,
            "broker_snapshot_at": state.broker_snapshot_at, "max_loss_floor": state.max_loss_floor,
            "trading_days": state.trading_days, "qualifying_days": state.qualifying_days,
            "target_progress_pct": state.target_progress_pct,
            "phase_rules": state.phase_rules_snapshot or {},
            "updated_at": state.updated_at,
        })
    deployments = (await db.execute(
        select(StrategyDeployment.id, StrategyDeployment.name, StrategyDeployment.status, StrategyDeployment.mode,
               StrategyDeployment.funded_phase_number, StrategyDeployment.funded_profile_snapshot)
        .where(StrategyDeployment.funded_profile_id == profile.id)
        .order_by(StrategyDeployment.created_at.desc()).limit(100)
    )).all()
    versions = (await funded.list_profile_versions(profile.id, current_user=admin, db=db))["data"]
    if not profile.is_template:
        # Admin read of a user's private profile is itself recorded (who looked, at what).
        await record_audit(db, actor_id=admin.get("user_id"), action="funded_profile.admin_viewed", entity_type="funded_profile",
                           entity_id=profile.id, details={"owner_id": str(profile.user_id), "version": current_version})
        await db.commit()
    return success_response({
        "summary": summary,
        "profile": funded._profile_payload(profile),
        "owner": _owner_payload(owner),
        "versions": versions,
        "accounts": account_rows,
        "deployments": [{"id": str(d.id), "name": d.name, "status": d.status, "mode": d.mode,
                         "phase_number": d.funded_phase_number, "frozen_profile_version": _frozen_version(d.funded_profile_snapshot)}
                        for d in deployments],
        "read_only": not profile.is_template,
    })

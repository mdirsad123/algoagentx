"""User-authored strategies (Phase C): CRUD, verification, publishing, discovery.

Mounted at /api/v1/user-strategies (a separate prefix, so nothing here can collide with
the catch-all /api/v1/strategies/{strategy_id} routes).

Authorization is enforced in every query, not in the UI:
* Owner endpoints select ``created_by == caller AND creation_method IS NOT NULL``; any
  other strategy, including another user's private one, is a 404 (existence not leaked).
* Public endpoints return metadata only (``serialize_public``); never source, builder
  configuration or parameters.
* Admin endpoints use ``get_admin_user`` (role re-checked in the database).
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_admin_user, get_current_user, get_db, require_feature
from ...db.models import Strategy, StrategyVerification, User
from ...db.session import async_session
from ...schemas.strategies import UserStrategyContent, UserStrategyCreate, UserStrategyUpdate
from ...services import user_strategy_service as svc
from ...services.subscriptions.entitlements import get_user_entitlements as get_plan_entitlements
from ...services.strategy_sandbox.contract import (
    LIFECYCLE_ARCHIVED,
    LIFECYCLE_BACKTEST_READY,
    LIFECYCLE_DRAFT,
    RUN_ACTIVE,
    VERIFICATION_IN_PROGRESS,
    validate_builder_config,
)
from ...services.trading.runtime_config_service import resolve_runtime_config, validate_runtime_config
from ...utils.api_response import success_response

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_ACTIVE_STRATEGIES_PER_USER = 200
MAX_VERIFICATIONS_PER_HOUR = 30
MAX_BUILDER_JSON_BYTES = 200_000
RUNTIME_CONFIG_SECTIONS = {"risk", "execution", "sl_tp", "trade_management", "strategy_params"}


async def count_active_custom_strategies(db: AsyncSession, user_id: UUID) -> int:
    return int((await db.execute(select(func.count()).select_from(Strategy).where(
        Strategy.created_by == user_id, Strategy.creation_method.isnot(None), Strategy.lifecycle_status != LIFECYCLE_ARCHIVED,
    ))).scalar_one() or 0)


async def _enforce_active_strategy_quota(db: AsyncSession, user_id: UUID) -> None:
    """Plan-based active custom strategy limit, enforced server-side.

    A per-user transaction lock serialises concurrent create/duplicate/restore calls until the
    new row commits, so parallel requests cannot exceed the quota. Existing strategies are never
    deleted or hidden after a downgrade: users over the limit keep viewing, editing, archiving
    and backtesting them; they just cannot add (or restore) more until under the limit.
    """
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"custom-strategy-quota:{user_id}"})
    entitlements = await get_plan_entitlements(db, user_id)
    plan_limit = entitlements.limit("max_custom_strategies")
    limit = min(plan_limit, MAX_ACTIVE_STRATEGIES_PER_USER) if plan_limit > 0 else MAX_ACTIVE_STRATEGIES_PER_USER
    active = await count_active_custom_strategies(db, user_id)
    if active >= limit:
        await db.rollback()
        if limit < MAX_ACTIVE_STRATEGIES_PER_USER:
            raise HTTPException(status_code=402, detail={
                "code": "PLAN_STRATEGY_LIMIT",
                "plan_code": entitlements.plan_code,
                "max_custom_strategies": limit,
                "active_custom_strategies": active,
                "upgrade_url": "/pricing",
                "message": f"Your {entitlements.plan_code.title()} plan allows {limit} active custom strategies. Archive one or upgrade your plan to add more.",
            })
        raise HTTPException(status_code=409, detail=f"You can keep at most {limit} active strategies. Archive some first.")


def _uid(current_user: dict) -> UUID:
    try:
        return UUID(str(current_user["user_id"]))
    except (KeyError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid authentication credentials")


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Strategy not found")


async def _owned(db: AsyncSession, strategy_id: str, user_id: UUID, *, for_update: bool = False) -> Strategy:
    stmt = select(Strategy).where(
        Strategy.id == str(strategy_id),
        Strategy.created_by == user_id,
        Strategy.creation_method.isnot(None),
    )
    if for_update:
        stmt = stmt.with_for_update(of=Strategy)
    row = (await db.execute(stmt)).unique().scalar_one_or_none()
    if row is None:
        raise _not_found()
    return row


async def _owner_payload(db: AsyncSession, row: Strategy) -> dict[str, Any]:
    latest = await svc.expire_if_stale(db, row, await svc.latest_verification(db, row))
    data = svc.serialize_owner(row, latest)
    builder = data.get("builder")
    data["builderErrors"] = validate_builder_config(builder) if row.creation_method == "INDICATOR_BUILDER" else []
    return data


def _validate_content(content: UserStrategyContent) -> None:
    if not content.source_code.strip():
        raise HTTPException(status_code=422, detail="source_code is required")
    if content.creation_method == "INDICATOR_BUILDER":
        if not isinstance(content.builder, dict):
            raise HTTPException(status_code=422, detail="builder configuration is required for INDICATOR_BUILDER strategies")
        if len(json.dumps(content.builder)) > MAX_BUILDER_JSON_BYTES:
            raise HTTPException(status_code=422, detail="builder configuration is too large")
    elif content.builder is not None:
        raise HTTPException(status_code=422, detail="builder is only accepted for INDICATOR_BUILDER strategies")
    config = content.default_runtime_config
    if config is not None:
        unknown = set(config) - RUNTIME_CONFIG_SECTIONS
        if unknown:
            raise HTTPException(status_code=422, detail=f"Unknown runtime config section(s): {', '.join(sorted(unknown))}")

        class _Row:
            default_runtime_config = config

        result = validate_runtime_config(resolve_runtime_config(strategy=_Row()))
        if not result.get("valid"):
            raise HTTPException(status_code=422, detail="Invalid risk/exit settings: " + "; ".join(result.get("errors") or []))


def _apply(row: Strategy, content: UserStrategyContent, metadata: dict[str, Any]) -> bool:
    return svc.apply_content(
        row,
        source_code=content.source_code,
        creation_method=content.creation_method,
        strategy_params=dict(content.strategy_params or {}),
        builder=content.builder,
        source_file_name=content.source_file_name if content.creation_method == "PYTHON_UPLOAD" else None,
        default_runtime_config=content.default_runtime_config,
        metadata=metadata,
    )


def _clean(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value or None


# =========================================================================== public discovery

@router.get("/public", dependencies=[Depends(require_feature("community_strategies"))])
async def list_public_user_strategies(
    q: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(Strategy)
        .where(
            Strategy.creation_method.isnot(None),
            Strategy.visibility == "PUBLIC",
            Strategy.lifecycle_status == LIFECYCLE_BACKTEST_READY,
        )
        .order_by(Strategy.updated_at.desc())
        .limit(limit)
        .offset(offset)
    )
    if q:
        stmt = stmt.where(Strategy.name.ilike(f"%{q.strip()}%"))
    rows = (await db.execute(stmt)).unique().scalars().all()
    me = str(_uid(current_user))
    data = []
    for row in rows:
        item = svc.serialize_public(row, getattr(row.creator, "fullname", None) if row.creator else None)
        item["isMine"] = str(row.created_by) == me
        data.append(item)
    return success_response(data)


@router.get("/public/{strategy_id}", dependencies=[Depends(require_feature("community_strategies"))])
async def get_public_user_strategy(
    strategy_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    row = (await db.execute(select(Strategy).where(
        Strategy.id == strategy_id,
        Strategy.creation_method.isnot(None),
        Strategy.visibility == "PUBLIC",
        Strategy.lifecycle_status == LIFECYCLE_BACKTEST_READY,
    ))).unique().scalar_one_or_none()
    if row is None:
        raise _not_found()
    return success_response(svc.serialize_public(row, getattr(row.creator, "fullname", None) if row.creator else None))


# =========================================================================== admin (DB-verified role)

@router.get("/admin/all")
async def admin_list_user_strategies(
    owner_id: Optional[UUID] = Query(default=None),
    include_archived: bool = Query(default=True),
    admin_user: dict = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Strategy).where(Strategy.creation_method.isnot(None)).order_by(Strategy.updated_at.desc()).limit(500)
    if owner_id:
        stmt = stmt.where(Strategy.created_by == owner_id)
    if not include_archived:
        stmt = stmt.where(Strategy.lifecycle_status != LIFECYCLE_ARCHIVED)
    rows = (await db.execute(stmt)).unique().scalars().all()
    data = []
    for row in rows:
        item = svc.serialize_public(row, getattr(row.creator, "fullname", None) if row.creator else None)
        item["createdBy"] = str(row.created_by) if row.created_by else None
        data.append(item)
    return success_response(data)


@router.get("/admin/{strategy_id}")
async def admin_get_user_strategy(
    strategy_id: str,
    admin_user: dict = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    row = (await db.execute(select(Strategy).where(Strategy.id == strategy_id, Strategy.creation_method.isnot(None)))).unique().scalar_one_or_none()
    if row is None:
        raise _not_found()
    return success_response(await _owner_payload(db, row))


@router.post("/admin/{strategy_id}/unpublish")
async def admin_unpublish_user_strategy(
    strategy_id: str,
    admin_user: dict = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Moderation takedown: make a user's public strategy private again.

    Content, verification history and existing backtest reports are untouched; the
    owner can still use it privately and could republish it. Logged for audit.
    """
    row = (
        await db.execute(
            select(Strategy).where(Strategy.id == strategy_id, Strategy.creation_method.isnot(None)).with_for_update(of=Strategy)
        )
    ).unique().scalar_one_or_none()
    if row is None:
        raise _not_found()
    previous = str(row.visibility or "")
    row.visibility = "PRIVATE"
    await db.commit()
    logger.warning(
        "[MODERATION] admin=%s unpublished user strategy=%s owner=%s (was %s)",
        admin_user.get("user_id"), strategy_id, row.created_by, previous,
    )
    return success_response({"id": strategy_id, "visibility": "PRIVATE", "previousVisibility": previous},
                            "Strategy removed from the public library")


# =========================================================================== owner CRUD

@router.get("")
async def list_my_user_strategies(
    include_archived: bool = Query(default=False),
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = _uid(current_user)
    stmt = select(Strategy).where(Strategy.created_by == user_id, Strategy.creation_method.isnot(None)).order_by(Strategy.updated_at.desc())
    if not include_archived:
        stmt = stmt.where(Strategy.lifecycle_status != LIFECYCLE_ARCHIVED)
    rows = (await db.execute(stmt)).unique().scalars().all()
    run_ids = [row.latest_verification_id for row in rows if row.latest_verification_id]
    runs = {}
    if run_ids:
        runs = {r.id: r for r in (await db.execute(select(StrategyVerification).where(StrategyVerification.id.in_(run_ids)))).scalars().all()}
    data = []
    for row in rows:
        item = svc.serialize_public(row)
        item["verification"] = svc.serialize_verification(runs.get(row.latest_verification_id), row.content_sha256)
        item["backtestReady"] = row.lifecycle_status == LIFECYCLE_BACKTEST_READY
        data.append(item)
    return success_response(data)


@router.get("/quota")
async def get_my_strategy_quota(
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Active custom strategy count vs. the plan limit (for UI messaging; enforced on create)."""
    user_id = _uid(current_user)
    entitlements = await get_plan_entitlements(db, user_id)
    plan_limit = entitlements.limit("max_custom_strategies")
    limit = min(plan_limit, MAX_ACTIVE_STRATEGIES_PER_USER) if plan_limit > 0 else MAX_ACTIVE_STRATEGIES_PER_USER
    active = await count_active_custom_strategies(db, user_id)
    return success_response({
        "plan_code": entitlements.plan_code,
        "active": active,
        "limit": limit,
        "remaining": max(0, limit - active),
        "can_create": active < limit,
        "over_limit": active > limit,
    })


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_feature("strategy_builder"))])
async def create_user_strategy(
    payload: UserStrategyCreate,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = _uid(current_user)
    _validate_content(payload)
    await _enforce_active_strategy_quota(db, user_id)

    row = Strategy(
        id=f"usr-{uuid4().hex}",
        name=payload.name.strip(),
        description=_clean(payload.description),
        created_by=user_id,
        visibility="PRIVATE",
        lifecycle_status=LIFECYCLE_DRAFT,
        parameters={},
    )
    _apply(row, payload, {"strategy_type": _clean(payload.strategy_type), "market": _clean(payload.market), "timeframe": _clean(payload.timeframe)})
    row.lifecycle_status = LIFECYCLE_DRAFT
    db.add(row)
    await db.commit()
    row = await _owned(db, row.id, user_id)
    return success_response(await _owner_payload(db, row), "Draft saved")


@router.get("/{strategy_id}")
async def get_user_strategy(
    strategy_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned(db, strategy_id, _uid(current_user))
    return success_response(await _owner_payload(db, row))


@router.patch("/{strategy_id}", dependencies=[Depends(require_feature("strategy_builder"))])
async def update_user_strategy(
    strategy_id: str,
    payload: UserStrategyUpdate,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = _uid(current_user)
    row = await _owned(db, strategy_id, user_id, for_update=True)
    if row.lifecycle_status == LIFECYCLE_ARCHIVED:
        raise HTTPException(status_code=409, detail="Restore the strategy before editing it.")
    fields = payload.model_dump(exclude_unset=True)
    if "name" in fields and payload.name is not None:
        row.name = payload.name.strip()
    if "description" in fields:
        row.description = _clean(payload.description)
    metadata = {key: _clean(fields[key]) for key in ("strategy_type", "market", "timeframe") if key in fields}
    invalidated = unpublished = False
    if payload.content is not None:
        _validate_content(payload.content)
        was_public = (row.visibility or "").upper() == "PUBLIC"
        invalidated = _apply(row, payload.content, metadata)
        unpublished = was_public and (row.visibility or "").upper() != "PUBLIC"
    elif metadata:
        params = dict(row.parameters or {})
        params.update(metadata)
        row.parameters = params
    await db.commit()
    row = await _owned(db, strategy_id, user_id)
    data = await _owner_payload(db, row)
    data["verificationInvalidated"] = invalidated
    data["unpublished"] = unpublished
    message = "Saved. The strategy changed, so it must be verified again." if invalidated else "Saved"
    if unpublished:
        message += " It was unpublished until it passes verification."
    return success_response(data, message)


@router.post("/{strategy_id}/duplicate", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_feature("strategy_builder"))])
async def duplicate_user_strategy(
    strategy_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = _uid(current_user)
    source = await _owned(db, strategy_id, user_id)
    await _enforce_active_strategy_quota(db, user_id)
    params = dict(source.parameters or {})
    authoring = params.get("authoring") if isinstance(params.get("authoring"), dict) else {}
    copy = Strategy(
        id=f"usr-{uuid4().hex}",
        name=f"Copy of {source.name}"[:255],
        description=source.description,
        created_by=user_id,
        visibility="PRIVATE",
        lifecycle_status=LIFECYCLE_DRAFT,
        parameters={},
    )
    svc.apply_content(
        copy,
        source_code=str(params.get("source_code") or ""),
        creation_method=source.creation_method,
        strategy_params=dict(params.get("strategy_params") or {}),
        builder=authoring.get("builder"),
        source_file_name=authoring.get("source_file_name"),
        default_runtime_config=source.default_runtime_config,
        metadata={key: params.get(key) for key in ("strategy_type", "market", "timeframe")},
    )
    copy.lifecycle_status = LIFECYCLE_DRAFT
    db.add(copy)
    await db.commit()
    copy = await _owned(db, copy.id, user_id)
    return success_response(await _owner_payload(db, copy), "Strategy duplicated as a new draft")


@router.post("/{strategy_id}/archive")
async def archive_user_strategy(
    strategy_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = _uid(current_user)
    row = await _owned(db, strategy_id, user_id, for_update=True)
    row.lifecycle_status = LIFECYCLE_ARCHIVED
    row.visibility = "PRIVATE"
    await db.commit()
    row = await _owned(db, strategy_id, user_id)
    return success_response(await _owner_payload(db, row), "Strategy archived")


@router.post("/{strategy_id}/restore")
async def restore_user_strategy(
    strategy_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = _uid(current_user)
    row = await _owned(db, strategy_id, user_id, for_update=True)
    if row.lifecycle_status != LIFECYCLE_ARCHIVED:
        raise HTTPException(status_code=409, detail="Strategy is not archived.")
    await _enforce_active_strategy_quota(db, user_id)
    row.lifecycle_status = svc.restored_lifecycle(row, await svc.latest_verification(db, row))
    await db.commit()
    row = await _owned(db, strategy_id, user_id)
    return success_response(await _owner_payload(db, row), "Strategy restored")


@router.post("/{strategy_id}/publish", dependencies=[Depends(require_feature("strategy_publishing"))])
async def publish_user_strategy(
    strategy_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = _uid(current_user)
    row = await _owned(db, strategy_id, user_id, for_update=True)
    if not svc.content_is_verified(row):
        raise HTTPException(status_code=409, detail="Only a backtest-ready strategy (verified current version) can be published.")
    row.visibility = "PUBLIC"
    row.published_by = user_id
    await db.commit()
    row = await _owned(db, strategy_id, user_id)
    return success_response(await _owner_payload(db, row), "Strategy published. Other users can discover and backtest it; your source code stays private.")


@router.post("/{strategy_id}/unpublish")
async def unpublish_user_strategy(
    strategy_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = _uid(current_user)
    row = await _owned(db, strategy_id, user_id, for_update=True)
    row.visibility = "PRIVATE"
    await db.commit()
    row = await _owned(db, strategy_id, user_id)
    return success_response(await _owner_payload(db, row), "Strategy is private again")


# =========================================================================== verification

@router.post("/{strategy_id}/verify", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_feature("strategy_builder"))])
async def verify_user_strategy(
    strategy_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = _uid(current_user)
    row = await _owned(db, strategy_id, user_id, for_update=True)
    if row.lifecycle_status == LIFECYCLE_ARCHIVED:
        raise HTTPException(status_code=409, detail="Restore the strategy before verifying it.")
    latest = await svc.expire_if_stale(db, row, await svc.latest_verification(db, row))
    row = await _owned(db, strategy_id, user_id, for_update=True)
    if latest is not None and latest.status in RUN_ACTIVE and latest.content_sha256 == row.content_sha256:
        await db.commit()
        return success_response(await _owner_payload(db, row), "Verification already in progress")
    recent = (await db.execute(select(func.count()).select_from(StrategyVerification).where(
        StrategyVerification.requested_by == user_id,
        StrategyVerification.created_at > svc.now_utc() - timedelta(hours=1),
    ))).scalar_one()
    if recent >= MAX_VERIFICATIONS_PER_HOUR:
        raise HTTPException(status_code=429, detail="Too many verification runs. Please wait before trying again.")

    run = await svc.create_verification(db, row, user_id)
    mode = svc.dispatch_verification(str(run.id), async_session)
    row = await _owned(db, strategy_id, user_id)
    data = await _owner_payload(db, row)
    data["executor"] = mode
    return success_response(data, "Verification started")


@router.get("/{strategy_id}/verification")
async def get_user_strategy_verification(
    strategy_id: str,
    history: bool = Query(default=False),
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    row = await _owned(db, strategy_id, _uid(current_user))
    await svc.expire_if_stale(db, row, await svc.latest_verification(db, row))
    # Read the strategy row first, then the run: the run's result and the lifecycle are committed
    # together, so a run read after the row is never older than the lifecycle it is shown with.
    await db.refresh(row)
    latest = await svc.latest_verification(db, row)
    if latest is not None:
        await db.refresh(latest)
    data: dict[str, Any] = {
        "strategyId": row.id,
        "lifecycleStatus": row.lifecycle_status,
        "contentSha256": row.content_sha256,
        "backtestReady": row.lifecycle_status == LIFECYCLE_BACKTEST_READY,
        "inProgress": row.lifecycle_status in VERIFICATION_IN_PROGRESS,
        "latest": svc.serialize_verification(latest, row.content_sha256),
    }
    if history:
        runs = (await db.execute(select(StrategyVerification).where(StrategyVerification.strategy_id == row.id)
                                  .order_by(StrategyVerification.created_at.desc()).limit(20))).scalars().all()
        data["history"] = [svc.serialize_verification(run, row.content_sha256) for run in runs]
    return success_response(data)

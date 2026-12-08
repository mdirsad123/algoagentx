"""Support analytics API (AS-4), mounted at ``/admin/support-analytics``.

``view_analytics`` for the dashboard and export, ``view_performance`` for per-admin figures,
configuration managers (recent MFA) for the SLA policy. Responses and exports contain aggregate
figures only: never ticket text, customer details or internal notes. Metric definitions are in
``app/services/support_kb/analytics.py``.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import ensure_recent_admin_mfa, get_admin_user, get_db
from app.services.support_kb.access import require_permission
from app.services.support_kb.analytics import (
    AnalyticsError,
    Filters,
    SLAPolicy,
    admin_performance,
    analytics_csv,
    load_sla,
    resolve_period,
    save_sla,
    support_analytics,
)
from app.services.support_kb.audit import record_audit
from app.utils.api_response import success_response

router = APIRouter()


def _inputs(days: Optional[int], date_from: Optional[str], date_to: Optional[str], tz: str, category: Optional[str], priority: Optional[str],
            status: Optional[str], assigned_admin_id: Optional[str]):
    try:
        period = resolve_period(days=days, date_from=date_from, date_to=date_to, tz_name=tz)
        filters = Filters(category=category or None, priority=priority or None, status=status or None, assigned_admin_id=assigned_admin_id or None)
        filters.conditions()  # validates the admin filter
    except AnalyticsError as exc:
        raise HTTPException(status_code=422, detail={"code": exc.code, "message": str(exc)})
    return period, filters


_COMMON = dict(
    days=Query(30, ge=1, le=366),
    date_from=Query(None, alias="from", max_length=10),
    date_to=Query(None, alias="to", max_length=10),
    tz=Query("UTC", max_length=64),
    category=Query(None, max_length=50),
    priority=Query(None, max_length=20),
    status=Query(None, max_length=30),
    assigned_admin_id=Query(None, max_length=36),
)


@router.get("")
async def get_support_analytics(
    days: Optional[int] = _COMMON["days"],
    date_from: Optional[str] = _COMMON["date_from"],
    date_to: Optional[str] = _COMMON["date_to"],
    tz: str = _COMMON["tz"],
    category: Optional[str] = _COMMON["category"],
    priority: Optional[str] = _COMMON["priority"],
    status: Optional[str] = _COMMON["status"],
    assigned_admin_id: Optional[str] = _COMMON["assigned_admin_id"],
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
):
    _, perms = await require_permission(db, current_user, "view_analytics")
    period, filters = _inputs(days, date_from, date_to, tz, category, priority, status, assigned_admin_id)
    report = await support_analytics(db, period, filters)
    report["permissions"] = {"view_performance": bool(perms.get("view_performance")), "configure_sla": bool(perms.get("configure"))}
    return success_response(report)


@router.get("/performance")
async def get_admin_performance(
    days: Optional[int] = _COMMON["days"],
    date_from: Optional[str] = _COMMON["date_from"],
    date_to: Optional[str] = _COMMON["date_to"],
    tz: str = _COMMON["tz"],
    category: Optional[str] = _COMMON["category"],
    priority: Optional[str] = _COMMON["priority"],
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
):
    await require_permission(db, current_user, "view_performance")
    period, filters = _inputs(days, date_from, date_to, tz, category, priority, None, None)
    return success_response(await admin_performance(db, period, filters))


@router.get("/export.csv")
async def export_support_analytics(
    days: Optional[int] = _COMMON["days"],
    date_from: Optional[str] = _COMMON["date_from"],
    date_to: Optional[str] = _COMMON["date_to"],
    tz: str = _COMMON["tz"],
    category: Optional[str] = _COMMON["category"],
    priority: Optional[str] = _COMMON["priority"],
    status: Optional[str] = _COMMON["status"],
    assigned_admin_id: Optional[str] = _COMMON["assigned_admin_id"],
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
):
    _, perms = await require_permission(db, current_user, "view_analytics")
    period, filters = _inputs(days, date_from, date_to, tz, category, priority, status, assigned_admin_id)
    report = await support_analytics(db, period, filters)
    performance = await admin_performance(db, period, Filters(category=filters.category, priority=filters.priority)) if perms.get("view_performance") else None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return Response(
        content=analytics_csv(report, performance),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="support-analytics-{stamp}.csv"', "Cache-Control": "no-store"},
    )


@router.get("/sla")
async def get_sla(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    _, perms = await require_permission(db, current_user, "view_analytics", "configure")
    return success_response({"policy": (await load_sla(db)).model_dump(), "can_edit": bool(perms.get("configure"))})


@router.put("/sla")
async def update_sla(payload: dict[str, Any], db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await require_permission(db, current_user, "configure")
    ensure_recent_admin_mfa(current_user)
    try:
        policy = SLAPolicy.model_validate(payload)
    except (ValidationError, ValueError) as exc:
        message = exc.errors()[0].get("msg", "Invalid SLA policy") if isinstance(exc, ValidationError) and exc.errors() else str(exc)
        raise HTTPException(status_code=422, detail={"code": "SLA_INVALID", "message": str(message)[:300]})
    await save_sla(db, policy, admin["user_id"])
    await record_audit(db, actor_id=admin["user_id"], action="support.sla_updated", entity_type="settings", entity_id="support_sla",
                       details={"enabled": policy.enabled, "priorities": sorted(policy.targets)})
    await db.commit()
    return success_response({"policy": policy.model_dump(), "can_edit": True}, "SLA policy saved")

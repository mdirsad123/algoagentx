"""Copilot usage and cost reporting for authorised admins (content-free aggregates only)."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.admin_copilot import AdminCopilotUsage, CopilotUsageStatus
from app.db.models.users import User

from .settings import OPERATION_LABELS, PROVIDER_LABELS, PROVIDERS, AdminAIConfig

MAX_ROWS = 20000


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _bucket() -> dict[str, Any]:
    return {"requests": 0, "success": 0, "failed": 0, "invalid_output": 0, "input_tokens": 0, "output_tokens": 0,
            "total_tokens": 0, "estimated_cost_usd": 0.0, "fallback_used": 0, "latency_ms_total": 0, "latency_count": 0,
            "unpriced_requests": 0}


def _add(bucket: dict[str, Any], row: Any) -> None:
    bucket["requests"] += 1
    if row.status == CopilotUsageStatus.SUCCESS:
        bucket["success"] += 1
    elif row.status == CopilotUsageStatus.FAILED:
        bucket["failed"] += 1
    elif row.status == CopilotUsageStatus.INVALID_OUTPUT:
        bucket["invalid_output"] += 1
    bucket["input_tokens"] += int(row.input_tokens or 0)
    bucket["output_tokens"] += int(row.output_tokens or 0)
    bucket["total_tokens"] += int(row.total_tokens or 0)
    if row.estimated_cost_usd is not None:
        bucket["estimated_cost_usd"] += float(row.estimated_cost_usd)
    elif row.status in (CopilotUsageStatus.SUCCESS, CopilotUsageStatus.INVALID_OUTPUT):
        bucket["unpriced_requests"] += 1
    if row.fallback_used:
        bucket["fallback_used"] += 1
    if row.latency_ms:
        bucket["latency_ms_total"] += int(row.latency_ms)
        bucket["latency_count"] += 1


def _finalise(bucket: dict[str, Any]) -> dict[str, Any]:
    out = dict(bucket)
    count = out.pop("latency_count")
    total = out.pop("latency_ms_total")
    out["avg_latency_ms"] = int(total / count) if count else None
    out["estimated_cost_usd"] = round(out["estimated_cost_usd"], 6)
    return out


async def usage_report(db: AsyncSession, config: AdminAIConfig, *, days: int = 30) -> dict[str, Any]:
    days = max(1, min(int(days), 366))
    now = _utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)
    since = min(day_start - timedelta(days=days - 1), month_start)

    rows = (
        await db.execute(
            select(
                AdminCopilotUsage.admin_id, AdminCopilotUsage.operation, AdminCopilotUsage.status, AdminCopilotUsage.provider,
                AdminCopilotUsage.primary_provider, AdminCopilotUsage.model, AdminCopilotUsage.input_tokens, AdminCopilotUsage.output_tokens,
                AdminCopilotUsage.total_tokens, AdminCopilotUsage.estimated_cost_usd, AdminCopilotUsage.cost_status,
                AdminCopilotUsage.fallback_used, AdminCopilotUsage.latency_ms, AdminCopilotUsage.created_at,
            )
            .where(AdminCopilotUsage.created_at >= since)
            .order_by(AdminCopilotUsage.created_at.desc())
            .limit(MAX_ROWS)
        )
    ).all()

    period_start = day_start - timedelta(days=days - 1)
    today, month, period = _bucket(), _bucket(), _bucket()
    by_provider: dict[str, dict[str, Any]] = defaultdict(_bucket)
    by_model: dict[str, dict[str, Any]] = defaultdict(_bucket)
    by_operation: dict[str, dict[str, Any]] = defaultdict(_bucket)
    by_admin: dict[str, dict[str, Any]] = defaultdict(_bucket)
    daily: dict[str, dict[str, Any]] = defaultdict(_bucket)
    cost_status: dict[str, int] = defaultdict(int)
    for row in rows:
        created = _aware(row.created_at)
        if created is None:
            continue
        if created >= month_start:
            _add(month, row)
        if created >= day_start:
            _add(today, row)
        if created < period_start:
            continue
        _add(period, row)
        _add(by_provider[row.provider or row.primary_provider or "none"], row)
        if row.provider and row.model:
            _add(by_model[f"{row.provider}:{row.model}"], row)
        _add(by_operation[row.operation], row)
        _add(by_admin[str(row.admin_id) if row.admin_id else "deleted"], row)
        _add(daily[created.date().isoformat()], row)
        if row.cost_status:
            cost_status[row.cost_status] += 1

    admin_ids = [a for a in by_admin if a != "deleted"]
    names: dict[str, str] = {}
    if admin_ids:
        import uuid

        users = (await db.execute(select(User.id, User.fullname, User.email).where(User.id.in_([uuid.UUID(a) for a in admin_ids])))).all()
        names = {str(uid): (fullname or email or "Admin") for uid, fullname, email in users}

    series = []
    for offset in range(days):
        date = (period_start + timedelta(days=offset)).date().isoformat()
        bucket = _finalise(daily.get(date, _bucket()))
        series.append({"date": date, "requests": bucket["requests"], "total_tokens": bucket["total_tokens"], "estimated_cost_usd": bucket["estimated_cost_usd"]})

    month_total = _finalise(month)
    today_total = _finalise(today)
    costs = config.costs
    return {
        "days": days,
        "generated_at": now.isoformat(),
        "currency": "USD",
        "cost_note": "Estimates use the per-model prices configured in AI Settings and provider-reported token counts. Requests without configured pricing or reported usage are excluded from cost totals.",
        "today": today_total,
        "month": month_total,
        "period": _finalise(period),
        "by_provider": [{"provider": k, "label": PROVIDER_LABELS.get(k, k), **_finalise(v)} for k, v in sorted(by_provider.items())],
        "by_model": [{"model": k, **_finalise(v)} for k, v in sorted(by_model.items())],
        "by_operation": [{"operation": k, "label": OPERATION_LABELS.get(k, k), **_finalise(v)} for k, v in sorted(by_operation.items())],
        "by_admin": sorted(
            [{"admin_id": None if k == "deleted" else k, "name": names.get(k, "Deleted admin" if k == "deleted" else "Admin"), **_finalise(v)} for k, v in by_admin.items()],
            key=lambda item: item["requests"], reverse=True,
        ),
        "daily": series,
        "cost_status": dict(cost_status),
        "thresholds": {
            "daily_usd": costs.daily_threshold_usd or None,
            "monthly_usd": costs.monthly_threshold_usd or None,
            "daily_reached": bool(costs.daily_threshold_usd and today_total["estimated_cost_usd"] >= costs.daily_threshold_usd),
            "monthly_reached": bool(costs.monthly_threshold_usd and month_total["estimated_cost_usd"] >= costs.monthly_threshold_usd),
        },
        "limits": config.limits.model_dump(),
    }


async def provider_health(db: AsyncSession, *, hours: int = 24) -> dict[str, dict[str, Any]]:
    """Observed health per provider from recent Copilot requests (no provider call is made)."""
    since = _utcnow() - timedelta(hours=hours)
    rows = (
        await db.execute(
            select(AdminCopilotUsage.status, AdminCopilotUsage.provider, AdminCopilotUsage.primary_provider, AdminCopilotUsage.fallback_used,
                   AdminCopilotUsage.error_kind, AdminCopilotUsage.latency_ms, AdminCopilotUsage.created_at)
            .where(AdminCopilotUsage.created_at >= since)
            .order_by(AdminCopilotUsage.created_at.desc())
            .limit(MAX_ROWS)
        )
    ).all()
    health: dict[str, dict[str, Any]] = {
        p: {"successes": 0, "failures": 0, "last_success_at": None, "last_failure_at": None, "last_error": None, "avg_latency_ms": None, "_lat": []}
        for p in PROVIDERS
    }
    for row in rows:
        if row.status in (CopilotUsageStatus.SUCCESS, CopilotUsageStatus.INVALID_OUTPUT) and row.provider in health:
            item = health[row.provider]
            item["successes"] += 1
            item["last_success_at"] = item["last_success_at"] or _aware(row.created_at).isoformat()
            if row.latency_ms:
                item["_lat"].append(int(row.latency_ms))
        # Primary failure: the whole request failed, or fallback answered instead.
        failed_primary = row.status == CopilotUsageStatus.FAILED or (row.fallback_used and row.primary_provider != row.provider)
        if failed_primary and row.primary_provider in health:
            item = health[row.primary_provider]
            item["failures"] += 1
            item["last_failure_at"] = item["last_failure_at"] or _aware(row.created_at).isoformat()
            item["last_error"] = item["last_error"] or (row.error_kind or "error").removeprefix("primary_")
    for item in health.values():
        lat = item.pop("_lat")
        item["avg_latency_ms"] = int(sum(lat) / len(lat)) if lat else None
        total = item["successes"] + item["failures"]
        item["state"] = "unknown" if not total else ("healthy" if item["failures"] == 0 else ("degraded" if item["successes"] else "failing"))
        item["window_hours"] = hours
    return health

"""Shared AI infrastructure endpoints (Phase 3).

User: read-only status of each AI feature (access, today's quota, credits per request).
Admin: read-only provider configuration and aggregate usage. No endpoint here ever returns an
API key, a key fragment, a prompt or a completion.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...core.dependencies import get_admin_user, get_current_user, get_db
from ...db.models.ai_usage import AIUsageLog
from ...services.ai.gateway import AI_FEATURES, AIGateway
from ...services.ai.providers import ProviderRouter, get_provider_router
from ...utils.api_response import success_response

router = APIRouter()
admin_router = APIRouter()


@router.get("/features")
async def get_ai_features(
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    provider_router: ProviderRouter = Depends(get_provider_router),
):
    gateway = AIGateway(db, provider_router)
    return success_response({key: await gateway.status(key, current_user["user_id"]) for key in AI_FEATURES})


def provider_overview(provider_router: ProviderRouter, cfg=settings) -> dict:
    """Configuration summary safe for the admin UI: names, models, flags. Never keys."""
    primary = provider_router.plan()
    return {
        "providers": [
            {"name": p.name, "model": p.model, "configured": p.is_configured(), "default_primary": bool(primary) and primary[0] is p}
            for p in provider_router.providers
        ],
        "fallback_enabled": provider_router.fallback_enabled,
        "max_retries": provider_router.max_retries,
        "timeout_seconds": float(getattr(cfg, "ai_provider_timeout_seconds", 30.0)),
        "max_input_chars": provider_router.max_input_chars,
        "max_output_tokens": provider_router.max_output_tokens,
        "max_concurrent_requests": provider_router.max_concurrency,
        "features": {
            key: {
                "enabled": bool(getattr(cfg, spec.enabled_setting, False)),
                "primary_provider": str(getattr(cfg, spec.provider_setting, "") or "") or None,
                "credit_operation": spec.credit_operation,
            }
            for key, spec in AI_FEATURES.items()
        },
    }


@admin_router.get("/providers")
async def admin_ai_providers(
    _admin: dict = Depends(get_admin_user),
    provider_router: ProviderRouter = Depends(get_provider_router),
):
    return success_response(provider_overview(provider_router))


@admin_router.get("/usage")
async def admin_ai_usage(
    days: int = Query(7, ge=1, le=90),
    _admin: dict = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (
        await db.execute(
            select(
                AIUsageLog.feature, AIUsageLog.provider, AIUsageLog.status,
                func.count().label("requests"),
                func.coalesce(func.sum(AIUsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(AIUsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(AIUsageLog.credits_charged), 0).label("credits_charged"),
                func.avg(AIUsageLog.latency_ms).label("avg_latency_ms"),
                func.count(func.distinct(AIUsageLog.user_id)).label("users"),
            )
            .where(AIUsageLog.created_at >= since)
            .group_by(AIUsageLog.feature, AIUsageLog.provider, AIUsageLog.status)
            .order_by(AIUsageLog.feature, AIUsageLog.provider, AIUsageLog.status)
        )
    ).mappings().all()
    items = [
        {**dict(r), "avg_latency_ms": int(r["avg_latency_ms"]) if r["avg_latency_ms"] is not None else None}
        for r in rows
    ]
    return success_response({"days": days, "items": items})

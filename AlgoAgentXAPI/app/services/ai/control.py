"""AI Control Center runtime (AC-2): availability, operation routing and request limits.

Configuration lives in the existing non-secret ``admin_ai_settings`` row (``AdminAIConfig``; see
``admin_copilot/settings.py``). This module turns it into decisions the backend enforces:

* **Availability**: the deployment kill switch (environment, e.g. ``SUPPORT_AI_ENABLED``) is a hard
  ceiling; the runtime master switch and per-operation switches can only switch AI further OFF.
  Turning AI off blocks NEW requests only: usage history is never touched.
* **Routing**: one provider serves each request. An operation with an explicit primary uses only
  that provider plus, when enabled, its one explicitly configured fallback (temporary failures only:
  ``ProviderRouter`` never fails over on auth/bad-request errors). Providers disabled here, or
  without an API key in the environment, are never used. An operation without explicit routing
  keeps the deployment routing (``AI_PROVIDER_ORDER`` / ``*_PROVIDER``) minus disabled providers.
  Retries stay bounded (max 3).
* **Limits**: global caps across all LLM requests (customer features + Admin Copilot, whose usage
  rows stay in their own table), per-operation daily/concurrency caps and per-user daily/per-minute
  caps. They are checked under database locks before any credit is charged, ON TOP of the plan
  allowances (which keep their own counting and refund rules). The AI Screener makes no provider
  call, so only availability and request limits apply to it (counted on its ``job_status`` rows).

API keys are read from the environment only; nothing here returns or logs them.
"""
from __future__ import annotations

import copy
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ai.admin_copilot.settings import (
    CONTROL_FEATURE_LABELS,
    LLM_CONTROL_FEATURES,
    AdminAIConfig,
    FeatureControl,
)
from app.services.ai.providers import PROVIDER_REGISTRY, AIRequestRejected, CompletionRequest, ProviderRouter

logger = logging.getLogger("app.ai.control")

# Pending rows older than this no longer count as "running" (a crashed worker must not block AI).
STALE_PENDING = timedelta(minutes=10)
CHARS_PER_TOKEN = 4  # conservative local estimate; providers report real token counts afterwards

# Deployment (environment) kill switch per operation. The AI Screener's env flag is informational
# only (its run route never enforced it), so it is not used as a ceiling here.
DEPLOYMENT_SWITCHES = {
    "backtest_ai_analysis": "backtest_ai_analysis_enabled",
    "support_ai": "support_ai_enabled",
    "admin_copilot": "admin_copilot_enabled",
}
LEGACY_PROVIDER_SETTINGS = {
    "backtest_ai_analysis": "backtest_ai_analysis_provider",
    "support_ai": "support_ai_provider",
}

ErrorFactory = Callable[..., Exception]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _day_start(now: Optional[datetime] = None) -> datetime:
    return (now or _utcnow()).replace(hour=0, minute=0, second=0, microsecond=0)


def _env():
    from app.core.config import settings

    return settings


def _is_postgres(db: AsyncSession) -> bool:
    try:
        return db.get_bind().dialect.name == "postgresql"
    except Exception:
        return False


# ------------------------------------------------------------------ availability

def feature_state(config: AdminAIConfig, feature: str, env: Any = None) -> dict[str, Any]:
    """``{"enabled": bool, "reason": None|deployment_disabled|master_disabled|feature_disabled}``."""
    env = env or _env()
    setting = DEPLOYMENT_SWITCHES.get(feature)
    if setting and not bool(getattr(env, setting, False)):
        return {"enabled": False, "reason": "deployment_disabled"}
    if not config.master_enabled:
        return {"enabled": False, "reason": "master_disabled"}
    control = config.features.get(feature)
    if control is not None and not control.enabled:
        return {"enabled": False, "reason": "feature_disabled"}
    return {"enabled": True, "reason": None}


def runtime_block(config: AdminAIConfig, feature: str) -> Optional[tuple[str, str]]:
    """Runtime (admin) switch blocking ``feature``: ``(code, message)`` or None. Env not checked."""
    label = CONTROL_FEATURE_LABELS.get(feature, "This AI feature")
    if not config.master_enabled:
        return "AI_DISABLED", "AI features are temporarily turned off. Please try again later."
    control = config.features.get(feature)
    if control is not None and not control.enabled:
        return "AI_FEATURE_DISABLED", f"{label} is temporarily unavailable."
    return None


# ------------------------------------------------------------------ routing

def _secret(value: Any) -> str:
    getter = getattr(value, "get_secret_value", None)
    return str(getter() if callable(getter) else (value or "")).strip()


def _adapter_from_env(name: str, env: Any, transport: Any) -> Any:
    cls = PROVIDER_REGISTRY.get(name)
    if cls is None:
        return None
    return cls(
        api_key=_secret(getattr(env, f"{name}_api_key", "")),
        model=str(getattr(env, f"{name}_model", "") or ""),
        base_url=str(getattr(env, f"{name}_base_url", "") or ""),
        timeout=float(getattr(env, "ai_provider_timeout_seconds", 30.0) or 30.0),
        transport=transport,
    )


def _with_overrides(adapter: Any, control: FeatureControl) -> Any:
    """The adapter itself when nothing changes, else a shallow copy with model/timeout overrides."""
    model = control.models.get(adapter.name)
    timeout = control.timeout_seconds
    if (not model or model == getattr(adapter, "model", None)) and (timeout is None or timeout == getattr(adapter, "timeout", None)):
        return adapter
    clone = copy.copy(adapter)
    if model:
        clone.model = model
    if timeout is not None and hasattr(clone, "timeout"):
        clone.timeout = float(timeout)
    return clone


def _share_slot(base: ProviderRouter, routed: ProviderRouter) -> ProviderRouter:
    """The routed router shares the base router's process-wide concurrency semaphore."""
    if base.max_concurrency:
        import asyncio

        if base._semaphore is None:
            base._semaphore = asyncio.Semaphore(int(base.max_concurrency))
        routed.max_concurrency = base.max_concurrency
        routed._semaphore = base._semaphore
        routed.queue_timeout_seconds = base.queue_timeout_seconds
    return routed


def routed_router(base: ProviderRouter, config: AdminAIConfig, feature: str, env: Any = None) -> tuple[ProviderRouter, Optional[str]]:
    """``(router, provider)`` for one operation. ``router.complete(request, provider=provider)``.

    With no runtime routing, no overrides and every provider enabled, this is the deployment
    router unchanged (pre-AC-2 behaviour).
    """
    env = env or _env()
    control = config.features.get(feature) or FeatureControl()
    enabled = lambda name: bool(config.provider_enabled.get(name, True))  # noqa: E731
    legacy_setting = LEGACY_PROVIDER_SETTINGS.get(feature)
    legacy = (str(getattr(env, legacy_setting, "") or "") or None) if legacy_setting else None
    retries = min(int(control.max_retries if control.max_retries is not None else base.max_retries), 3)

    if not control.primary_provider:
        overrides = bool(control.models) or control.timeout_seconds is not None or retries != base.max_retries
        if not overrides and all(enabled(p.name) for p in base.providers):
            return base, legacy
        plan = [p for p in base.plan(legacy) if enabled(p.name)]
        if legacy and plan and plan[0].name != legacy:
            logger.warning("ai.routing_primary_unavailable feature=%s provider=%s", feature, legacy)
        providers = [_with_overrides(p, control) for p in plan]
        fallback = base.fallback_enabled
    else:
        names = [control.primary_provider]
        if control.fallback_enabled and control.fallback_provider:
            names.append(control.fallback_provider)
        transport = next((getattr(p, "_transport", None) for p in base.providers if getattr(p, "_transport", None) is not None), None)
        providers = []
        for name in names:
            if not enabled(name):
                break
            adapter = next((p for p in base.providers if p.name == name), None) or _adapter_from_env(name, env, transport)
            if adapter is None or not adapter.is_configured():
                break
            providers.append(_with_overrides(adapter, control))
        # The explicit primary always serves first. When it is disabled or has no key the operation
        # is unavailable (it does NOT silently move to the fallback: fallback is only for temporary
        # failures of the primary); an unusable fallback simply means no fallback.
        if not providers or providers[0].name != control.primary_provider:
            logger.warning("ai.routing_primary_unavailable feature=%s provider=%s", feature, control.primary_provider)
            providers = []
        fallback = len(providers) > 1
    routed = ProviderRouter(
        providers,
        fallback_enabled=fallback,
        max_retries=retries,
        retry_backoff_seconds=base.retry_backoff_seconds,
        max_input_chars=base.max_input_chars,
        max_output_tokens=base.max_output_tokens,
    )
    return _share_slot(base, routed), None


def apply_request_limits(request: CompletionRequest, control: Optional[FeatureControl]) -> CompletionRequest:
    """Per-operation token limits: output cap, context trimming (oldest turns first), input cap."""
    if control is None:
        return request
    if control.max_output_tokens and request.max_output_tokens > control.max_output_tokens:
        request = replace(request, max_output_tokens=int(control.max_output_tokens))
    messages = list(request.messages)
    if control.max_context_tokens and len(messages) > 1:
        budget = int(control.max_context_tokens) * CHARS_PER_TOKEN
        history = messages[:-1]
        while history and sum(len(m.content or "") for m in history) > budget:
            history.pop(0)
        # Keep the conversation starting with a user turn (providers reject a leading assistant turn).
        while history and history[0].role != "user":
            history.pop(0)
        if len(history) != len(messages) - 1:
            request = replace(request, messages=history + [messages[-1]])
    if control.max_input_tokens:
        size = len(request.system or "") + sum(len(m.content or "") for m in request.messages)
        if size > int(control.max_input_tokens) * CHARS_PER_TOKEN:
            raise AIRequestRejected("AI_INPUT_TOO_LARGE", "The request is too large for the AI assistant.")
    return request


# ------------------------------------------------------------------ limits

async def _scalar(db: AsyncSession, stmt: Any) -> int:
    """Count that never poisons the caller's transaction when a table is missing."""
    try:
        async with db.begin_nested():
            return int((await db.execute(stmt)).scalar() or 0)
    except Exception:
        return 0


def _customer_counted(since: datetime, now: datetime):
    from app.db.models.ai_usage import AIUsageLog, AIUsageStatus

    return and_(
        AIUsageLog.created_at >= since,
        or_(
            AIUsageLog.status == AIUsageStatus.SUCCESS,
            and_(AIUsageLog.status == AIUsageStatus.PENDING, AIUsageLog.created_at >= now - STALE_PENDING),
        ),
    )


def _customer_running(now: datetime):
    from app.db.models.ai_usage import AIUsageLog, AIUsageStatus

    return and_(AIUsageLog.status == AIUsageStatus.PENDING, AIUsageLog.created_at >= now - STALE_PENDING)


def _copilot_counted(since: datetime, now: datetime):
    from app.db.models.admin_copilot import AdminCopilotUsage, CopilotUsageStatus

    return and_(
        AdminCopilotUsage.created_at >= since,
        or_(
            AdminCopilotUsage.status.in_((CopilotUsageStatus.SUCCESS, CopilotUsageStatus.INVALID_OUTPUT)),
            and_(AdminCopilotUsage.status == CopilotUsageStatus.PENDING, AdminCopilotUsage.created_at >= now - STALE_PENDING),
        ),
    )


def _copilot_running(now: datetime):
    from app.db.models.admin_copilot import AdminCopilotUsage, CopilotUsageStatus

    return and_(AdminCopilotUsage.status == CopilotUsageStatus.PENDING, AdminCopilotUsage.created_at >= now - STALE_PENDING)


def needs_wide_lock(config: AdminAIConfig, feature: Optional[str] = None) -> bool:
    """True when a cap counts other users' requests (then requests serialise on one lock)."""
    gl = config.global_limits
    if gl.daily_requests is not None or gl.max_concurrent is not None:
        return True
    control = config.features.get(feature) if feature else None
    return bool(control and (control.daily_global is not None or control.max_concurrent is not None))


_GLOBAL_LOCK_KEY = "ai:global-limits"


@asynccontextmanager
async def global_lock(config: AdminAIConfig, feature: Optional[str] = None):
    """In-process half of the wide lock (the database half is ``lock_wide``)."""
    if not needs_wide_lock(config, feature):
        yield
        return
    from app.services.ai.gateway import _local_lock

    async with _local_lock(_GLOBAL_LOCK_KEY):
        yield


async def lock_wide(db: AsyncSession, config: AdminAIConfig, feature: Optional[str] = None) -> None:
    """Transaction-scoped PostgreSQL lock for wide caps. Always taken BEFORE per-user locks."""
    if needs_wide_lock(config, feature) and _is_postgres(db):
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": _GLOBAL_LOCK_KEY})


async def enforce_global_limits(db: AsyncSession, config: AdminAIConfig, *, error: ErrorFactory) -> None:
    """Platform-wide caps over customer AI and Copilot requests (separate tables, counted once each)."""
    gl = config.global_limits
    if gl.daily_requests is None and gl.max_concurrent is None:
        return
    await lock_wide(db, config)
    from app.db.models.admin_copilot import AdminCopilotUsage
    from app.db.models.ai_usage import AIUsageLog

    now = _utcnow()
    if gl.daily_requests is not None:
        used = await _scalar(db, select(func.count()).select_from(AIUsageLog).where(_customer_counted(_day_start(now), now)))
        used += await _scalar(db, select(func.count()).select_from(AdminCopilotUsage).where(_copilot_counted(_day_start(now), now)))
        if used >= gl.daily_requests:
            raise error(429, "AI_GLOBAL_DAILY_LIMIT", "The daily AI request limit has been reached. Please try again tomorrow.",
                        limit=gl.daily_requests)
    if gl.max_concurrent is not None:
        running = await _scalar(db, select(func.count()).select_from(AIUsageLog).where(_customer_running(now)))
        running += await _scalar(db, select(func.count()).select_from(AdminCopilotUsage).where(_copilot_running(now)))
        if running >= gl.max_concurrent:
            raise error(429, "AI_BUSY", "The AI service is busy. Please try again shortly.", retry_after_seconds=10)


async def enforce_feature_limits(db: AsyncSession, config: AdminAIConfig, feature: str, user_id: Any, *, error: ErrorFactory) -> None:
    """Per-operation and per-user caps for an LLM customer feature (counted on ``ai_usage_logs``)."""
    control = config.features.get(feature)
    if control is None:
        return
    from app.db.models.ai_usage import AIUsageLog

    import uuid as _uuid

    now = _utcnow()
    label = CONTROL_FEATURE_LABELS.get(feature, "This AI feature")
    uid = user_id if isinstance(user_id, _uuid.UUID) else _uuid.UUID(str(user_id))
    mine = AIUsageLog.feature == feature
    if control.daily_global is not None:
        if await _scalar(db, select(func.count()).select_from(AIUsageLog).where(mine, _customer_counted(_day_start(now), now))) >= control.daily_global:
            raise error(429, "AI_OPERATION_DAILY_LIMIT", f"{label} has reached its daily limit. Please try again tomorrow.", limit=control.daily_global)
    if control.max_concurrent is not None:
        if await _scalar(db, select(func.count()).select_from(AIUsageLog).where(mine, _customer_running(now))) >= control.max_concurrent:
            raise error(429, "AI_BUSY", f"{label} is busy. Please try again shortly.", retry_after_seconds=10)
    if control.daily_per_user is not None:
        used = await _scalar(db, select(func.count()).select_from(AIUsageLog).where(mine, AIUsageLog.user_id == uid, _customer_counted(_day_start(now), now)))
        if used >= control.daily_per_user:
            raise error(429, "AI_USER_DAILY_LIMIT", f"You've reached today's {label} request limit. Please try again tomorrow.", limit=control.daily_per_user)
    if control.per_minute_per_user is not None:
        recent = await _scalar(db, select(func.count()).select_from(AIUsageLog).where(mine, AIUsageLog.user_id == uid, AIUsageLog.created_at >= now - timedelta(minutes=1)))
        if recent >= control.per_minute_per_user:
            raise error(429, "AI_RATE_LIMITED", "Too many AI requests. Please wait a minute.", retry_after_seconds=60)


# ------------------------------------------------------------------ AI Screener (no LLM call)

SCREENER_JOB_TYPE = "AI_SCREENER"
SCREENER_RUNNING_STATUSES = ("PENDING", "RUNNING", "pending", "running", "queued", "QUEUED")


async def enforce_screener_controls(db: AsyncSession, user_id: Any, env: Any = None) -> None:
    """Availability and request limits for ``POST /ai-screener/run`` (plan checks stay in the route)."""
    from fastapi import HTTPException

    from app.db.models import JobStatus
    from app.services.ai.admin_copilot.settings import load_config_safe

    config = await load_config_safe(db, env)
    block = runtime_block(config, "ai_screener")
    if block:
        raise HTTPException(status_code=503, detail={"code": block[0], "message": block[1], "feature": "ai_screener"})
    control = config.features.get("ai_screener")
    if control is None or all(
        v is None for v in (control.daily_global, control.daily_per_user, control.per_minute_per_user, control.max_concurrent)
    ):
        return
    now = _utcnow()
    since = _day_start(now)
    jobs = and_(JobStatus.job_type == SCREENER_JOB_TYPE)
    running = and_(jobs, JobStatus.status.in_(SCREENER_RUNNING_STATUSES), JobStatus.created_at >= now - timedelta(hours=1))
    import uuid as _uuid

    user = JobStatus.user_id == (user_id if isinstance(user_id, _uuid.UUID) else _uuid.UUID(str(user_id)))

    def refuse(status: int, code: str, message: str, **extra: Any):
        return HTTPException(status_code=status, detail={"code": code, "message": message, "feature": "ai_screener", **extra})

    if _is_postgres(db):
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "ai:screener-limits"})
    if control.daily_global is not None and await _scalar(db, select(func.count()).select_from(JobStatus).where(jobs, JobStatus.created_at >= since)) >= control.daily_global:
        raise refuse(429, "AI_OPERATION_DAILY_LIMIT", "The AI Screener has reached its daily limit. Please try again tomorrow.", limit=control.daily_global)
    if control.max_concurrent is not None and await _scalar(db, select(func.count()).select_from(JobStatus).where(running)) >= control.max_concurrent:
        raise refuse(429, "AI_BUSY", "The AI Screener is busy. Please try again shortly.", retry_after_seconds=30)
    if control.daily_per_user is not None and await _scalar(db, select(func.count()).select_from(JobStatus).where(jobs, user, JobStatus.created_at >= since)) >= control.daily_per_user:
        raise refuse(429, "AI_USER_DAILY_LIMIT", "You've reached today's AI Screener run limit. Please try again tomorrow.", limit=control.daily_per_user)
    if control.per_minute_per_user is not None and await _scalar(
        db, select(func.count()).select_from(JobStatus).where(jobs, user, JobStatus.created_at >= now - timedelta(minutes=1))
    ) >= control.per_minute_per_user:
        raise refuse(429, "AI_RATE_LIMITED", "Too many AI Screener runs. Please wait a minute.", retry_after_seconds=60)


def build_screener_dependency():
    """FastAPI dependency enforcing the AI Screener runtime controls (defined lazily: avoids an
    import cycle with ``app.core.dependencies``)."""
    from fastapi import Depends

    from app.core.dependencies import get_current_user, get_db

    async def _dependency(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)) -> None:
        await enforce_screener_controls(db, current_user["user_id"])

    return _dependency


__all__ = [
    "LLM_CONTROL_FEATURES",
    "apply_request_limits",
    "build_screener_dependency",
    "enforce_feature_limits",
    "enforce_global_limits",
    "enforce_screener_controls",
    "feature_state",
    "global_lock",
    "lock_wide",
    "needs_wide_lock",
    "routed_router",
    "runtime_block",
]

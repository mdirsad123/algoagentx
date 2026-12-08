"""Shared AI feature gateway: entitlements, daily limits, credits and usage logging (Phase 3).

Every AI feature goes through the same steps, in this order:

1. global kill switch (server settings)            -> 503 ``AI_FEATURE_DISABLED``
2. plan entitlement + period limit (Pricing Master) -> 403 ``AI_FEATURE_NOT_INCLUDED`` /
   429 ``AI_MONTHLY_LIMIT`` (UTC calendar month) or ``AI_DAILY_LIMIT`` (UTC day), per feature
3. idempotency: one request key = one charge        -> 409 ``AI_REQUEST_DUPLICATE``
4. credits - never for a request the plan allowance covers (no double charge, AC-1). Once the
   period allowance is used up, a request is charged only if an admin created an active credit
   rule for the feature's operation type (``billing_credit_expense_rules``); without a rule it is
   refused with 429 as before. No price is hard-coded here. The charge reuses the job-keyed,
   idempotent ``CreditManagementService.consume_credits_for_backtest`` /
   ``restore_consumed_credits`` pair (included credits first, then wallet). -> 402 when short.
   Callers that enforce their own allowance (``enforce_entitlement=False``) are always covered.
5. one provider call through ``ProviderRouter`` (primary + optional fallback for temporary
   failures). A failed call is refunded and does not count toward the daily limit.
6. a content-free ``ai_usage_logs`` row (no prompt/completion text, no keys).

AC-2 (AI Control Center): step 1 also honours the runtime master and per-operation switches;
before step 4 the platform-wide, per-operation and per-user request caps are checked (so a refused
request is never charged), and step 5 uses the operation's routed provider/model, fallback and
token limits (``app.services.ai.control``).

Steps 2-4 run under a per-user, per-feature PostgreSQL advisory lock (plus an in-process lock)
and the ``pending`` usage row is committed before the provider call, so parallel requests cannot
exceed the limit and no transaction is held open across the (slow) provider call. Usage is read
from ``ai_usage_logs`` (pending + success rows in the period); failed requests release their slot.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
import weakref
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.ai_usage import AIUsageLog, AIUsageStatus
from app.services.ai.providers import AIRequestRejected, AllProvidersFailed, CompletionRequest, CompletionResult, ProviderRouter

logger = logging.getLogger("app.ai.gateway")

FEATURE_BACKTEST_AI_ANALYSIS = "backtest_ai_analysis"
FEATURE_SUPPORT_AI = "support_ai"

# Namespace for deterministic request keys (uuid5); changing it would break idempotency.
_REQUEST_NAMESPACE = uuid.UUID("6f1d2c1e-7b0a-4f3e-9a51-0c4b8f7e2d10")


@dataclass(frozen=True)
class AIFeatureSpec:
    key: str
    label: str
    access_entitlement: str
    limit_entitlement: str
    limit_period: str  # "month" (UTC calendar month) or "day" (UTC day)
    credit_operation: str
    enabled_setting: str
    provider_setting: str
    max_output_tokens_setting: str


AI_FEATURES: dict[str, AIFeatureSpec] = {
    FEATURE_BACKTEST_AI_ANALYSIS: AIFeatureSpec(
        key=FEATURE_BACKTEST_AI_ANALYSIS,
        label="Backtest AI analysis",
        access_entitlement="backtest_ai_analysis_access",
        limit_entitlement="monthly_backtest_ai_analyses",
        limit_period="month",
        credit_operation="BACKTEST_AI_ANALYSIS",
        enabled_setting="backtest_ai_analysis_enabled",
        provider_setting="backtest_ai_analysis_provider",
        max_output_tokens_setting="backtest_ai_analysis_max_output_tokens",
    ),
    FEATURE_SUPPORT_AI: AIFeatureSpec(
        key=FEATURE_SUPPORT_AI,
        label="Support assistant",
        access_entitlement="support_ai_access",
        limit_entitlement="support_ai_daily_messages",
        limit_period="day",
        credit_operation="SUPPORT_AI",
        enabled_setting="support_ai_enabled",
        provider_setting="support_ai_provider",
        max_output_tokens_setting="support_ai_max_output_tokens",
    ),
}

# Operation types an admin may price in the existing credit rules (Admin -> Credit Rules).
AI_CREDIT_OPERATIONS: tuple[str, ...] = tuple(spec.credit_operation for spec in AI_FEATURES.values())

EntitlementsLoader = Callable[[AsyncSession, Any], Awaitable[Any]]
CostLookup = Callable[[AsyncSession, str], Awaitable[int]]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def period_bounds(period: str, now: Optional[datetime] = None) -> tuple[datetime, datetime]:
    """``(start, reset_at)`` of the current UTC quota period. Annual plans also use monthly periods."""
    now = now or _utcnow()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "month":
        start = day.replace(day=1)
        reset = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
        return start, reset
    return day, day + timedelta(days=1)


# In-process guard next to the PostgreSQL advisory lock (single-worker deployments, SQLite tests).
# Weak values: a lock disappears once no request holds it, so the map never grows unbounded.
_LOCAL_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


def _local_lock(key: str) -> asyncio.Lock:
    lock = _LOCAL_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCAL_LOCKS[key] = lock
    return lock


def _uid(value: Any) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _is_postgres(db: AsyncSession) -> bool:
    try:
        return db.get_bind().dialect.name == "postgresql"
    except Exception:
        return False


def user_ref(user_id: Any) -> str:
    """Pseudonymous id for logs (raw user ids are not logged with AI usage)."""
    import hashlib

    return hashlib.sha256(f"ai-usage:{user_id}".encode()).hexdigest()[:12]


def request_key(user_id: Any, feature: str, idempotency_key: str) -> str:
    """Deterministic key for (user, feature, client idempotency key); also the credit job id."""
    return str(uuid.uuid5(_REQUEST_NAMESPACE, f"{user_id}:{feature}:{idempotency_key}"))


def get_feature(feature: str) -> AIFeatureSpec:
    spec = AI_FEATURES.get(feature)
    if spec is None:
        raise ValueError(f"Unknown AI feature: {feature}")
    return spec


def _error(status_code: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message, **extra})


async def _default_entitlements(db: AsyncSession, user_id: Any):
    from app.services.subscriptions.entitlements import get_user_entitlements

    return await get_user_entitlements(db, user_id)


async def lookup_credit_cost(db: AsyncSession, operation: str) -> int:
    """Credits per request from the admin's active credit rule for ``operation`` (0 = not charged).

    The rule table belongs to ``CreditCostService`` and is PostgreSQL-only; on any other
    database (unit tests) there are no rules and nothing is charged.
    """
    if not _is_postgres(db):
        return 0
    from app.services.billing.credit_cost_service import CreditCostService

    await CreditCostService.ensure_table(db)
    value = (
        await db.execute(
            text(
                "SELECT base_credits FROM billing_credit_expense_rules "
                "WHERE is_active = TRUE AND UPPER(operation_type) = :op "
                "ORDER BY priority ASC, updated_at DESC LIMIT 1"
            ),
            {"op": operation.upper()},
        )
    ).scalar()
    return max(int(value or 0), 0)


@dataclass
class AIReservation:
    """A reserved AI request: pending usage row (and credits, when charged)."""

    usage_id: uuid.UUID
    request_key: str
    feature: str
    user_id: str
    credits_charged: int
    # AC-2: the operation's routed router/provider and its token limits for this request.
    router: Any = None
    provider: Optional[str] = None
    control: Any = None


@dataclass(frozen=True)
class AIRunResult:
    text: str
    usage: dict[str, Any]
    credits_charged: int
    usage_id: str


class AIGateway:
    def __init__(
        self,
        db: AsyncSession,
        router: ProviderRouter,
        *,
        config: Any = None,
        entitlements_loader: Optional[EntitlementsLoader] = None,
        cost_lookup: Optional[CostLookup] = None,
        credits: Any = None,
    ):
        if config is None:
            from app.core.config import settings as config
        if credits is None:
            from app.services.credits.management import CreditManagementService as credits
        self.db = db
        self.router = router
        self.cfg = config
        self._entitlements = entitlements_loader or _default_entitlements
        self._cost_lookup = cost_lookup or lookup_credit_cost
        self._credits = credits
        self._control_config: Any = None

    # ---- AI Control Center (AC-2) -------------------------------------------

    async def control_config(self) -> Any:
        """Runtime AI Control Center settings (cached per gateway, i.e. per request)."""
        if self._control_config is None:
            from app.services.ai.admin_copilot.settings import load_config_safe

            self._control_config = await load_config_safe(self.db, self.cfg)
        return self._control_config

    async def ensure_runtime_enabled(self, spec: AIFeatureSpec) -> Any:
        """Deployment switch, then the runtime master/operation switches. Returns the config."""
        from app.services.ai.control import runtime_block

        self.ensure_enabled(spec)
        config = await self.control_config()
        block = runtime_block(config, spec.key)
        if block:
            raise _error(503, block[0], block[1], feature=spec.key)
        return config

    async def routed(self, spec: AIFeatureSpec) -> tuple[ProviderRouter, Optional[str]]:
        from app.services.ai.control import routed_router

        return routed_router(self.router, await self.control_config(), spec.key, self.cfg)

    async def call(self, reservation: AIReservation, request: CompletionRequest) -> CompletionResult:
        """The single provider call for a reservation: routed provider + operation token limits.

        Raises ``AIRequestRejected`` / ``AllProvidersFailed`` exactly like ``ProviderRouter``.
        """
        from app.services.ai.control import apply_request_limits

        request = apply_request_limits(request, reservation.control)
        router = reservation.router or self.router
        return await router.complete(request, provider=reservation.provider)

    # ---- checks ------------------------------------------------------------

    def is_enabled(self, spec: AIFeatureSpec) -> bool:
        return bool(getattr(self.cfg, spec.enabled_setting, False))

    def ensure_enabled(self, spec: AIFeatureSpec) -> None:
        if not self.is_enabled(spec):
            raise _error(503, "AI_FEATURE_DISABLED", f"{spec.label} is currently unavailable.", feature=spec.key)

    async def allowances(self, spec: AIFeatureSpec) -> list[dict[str, Any]]:
        from app.services.subscriptions.entitlements import plan_allowances

        try:
            return await plan_allowances(self.db, spec.access_entitlement, spec.limit_entitlement)
        except Exception:  # messaging only: never block a request on it
            return []

    async def _lapse(self, user_id: Any) -> Optional[str]:
        from app.services.subscriptions.entitlements import subscription_lapse

        try:
            return await subscription_lapse(self.db, user_id)
        except Exception:
            return None

    async def usage_limit(self, spec: AIFeatureSpec, user_id: Any) -> tuple[Any, int]:
        """``(entitlements, limit)`` from the authenticated user's real subscription.

        Raises 403 ``AI_FEATURE_NOT_INCLUDED`` when the plan (FREE, expired, cancelled, or a plan
        without the feature) does not include it, with the recommended upgrade tier.
        """
        from app.services.subscriptions.entitlements import recommend_upgrade

        ent = await self._entitlements(self.db, user_id)
        features = getattr(ent, "features", None) or {}
        limit = int(features.get(spec.limit_entitlement) or 0)
        if bool(features.get(spec.access_entitlement)) and limit > 0:
            return ent, limit
        plan = str(getattr(ent, "plan_code", None) or "FREE").upper()
        lapse = None if getattr(ent, "subscription_active", False) else await self._lapse(user_id)
        if lapse == "EXPIRED":
            reason, message = "SUBSCRIPTION_EXPIRED", f"Your subscription has expired, so {spec.label} is no longer included. Renew or upgrade to continue."
        elif lapse == "CANCELLED":
            reason, message = "SUBSCRIPTION_CANCELLED", f"Your subscription was cancelled, so {spec.label} is no longer included. Choose a plan to continue."
        elif lapse == "INACTIVE":
            reason, message = "SUBSCRIPTION_INACTIVE", f"Your subscription is not active, so {spec.label} is not available. Choose a plan to continue."
        else:
            reason, message = "PLAN_NOT_ELIGIBLE", f"{spec.label} is not included in the {plan.title()} plan. It is available on paid plans."
        raise _error(
            403, "AI_FEATURE_NOT_INCLUDED", message, feature=spec.key, reason=reason, current_plan=plan,
            subscription_status=lapse or str(getattr(ent, "subscription_status", "") or "NONE"),
            recommended_upgrade=recommend_upgrade(await self.allowances(spec), plan, 0), upgrade_url="/pricing",
        )

    async def used_in_period(self, spec: AIFeatureSpec, user_id: Any) -> int:
        """Requests counted in the current period (pending + successful; failures are free)."""
        start, _ = period_bounds(spec.limit_period)
        return int(
            (
                await self.db.execute(
                    select(func.count()).select_from(AIUsageLog).where(
                        AIUsageLog.user_id == _uid(user_id),
                        AIUsageLog.feature == spec.key,
                        AIUsageLog.status.in_((AIUsageStatus.PENDING, AIUsageStatus.SUCCESS)),
                        AIUsageLog.created_at >= start,
                    )
                )
            ).scalar()
            or 0
        )

    def _quota(self, spec: AIFeatureSpec, ent: Any, limit: int, used: int) -> dict[str, Any]:
        start, reset = period_bounds(spec.limit_period)
        return {
            "current_plan": str(getattr(ent, "plan_code", None) or "FREE").upper(),
            "billing_period": getattr(ent, "billing_period", None),
            "limit_period": spec.limit_period,
            "limit": limit,
            "used": used,
            "remaining": max(limit - used, 0),
            "period_start": start.isoformat(),
            "resets_at": reset.isoformat(),
        }

    async def credit_cost(self, spec: AIFeatureSpec) -> int:
        return int(await self._cost_lookup(self.db, spec.credit_operation) or 0)

    async def status(self, feature: str, user_id: Any) -> dict[str, Any]:
        """Read-only availability for the UI. Never calls a provider; never exposes keys."""
        spec = get_feature(feature)
        start, reset = period_bounds(spec.limit_period)
        from app.services.ai.control import runtime_block

        config = await self.control_config()
        block = runtime_block(config, spec.key)
        routed, _ = await self.routed(spec)
        data: dict[str, Any] = {
            "feature": spec.key,
            "label": spec.label,
            "enabled": self.is_enabled(spec) and block is None,
            "disabled_reason": None if self.is_enabled(spec) and block is None else (block[0] if block else "AI_FEATURE_DISABLED"),
            "provider_available": routed.available,
            "access": False,
            "reason": None,
            "current_plan": None,
            "subscription_status": None,
            "limit_period": spec.limit_period,
            "limit": 0,
            "used": 0,
            "remaining": 0,
            "period_start": start.isoformat(),
            "resets_at": reset.isoformat(),
            "recommended_upgrade": None,
            "credits_per_request": 0,
            "charging_enabled": False,
            "charged_after_allowance": True,
            "overage_available": False,
        }
        try:
            ent, limit = await self.usage_limit(spec, user_id)
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            data.update(reason=detail.get("reason"), current_plan=detail.get("current_plan"),
                        subscription_status=detail.get("subscription_status"), recommended_upgrade=detail.get("recommended_upgrade"))
            return data
        from app.services.subscriptions.entitlements import recommend_upgrade

        used = await self.used_in_period(spec, user_id)
        cost = await self.credit_cost(spec)
        data.update(self._quota(spec, ent, limit, used))
        # Credits are only ever charged after the plan allowance for the period is used up.
        data.update(access=True, subscription_status=str(getattr(ent, "subscription_status", "") or "") or None,
                    credits_per_request=cost, charging_enabled=cost > 0, charged_after_allowance=True,
                    overage_available=cost > 0)
        if data["remaining"] <= 0:
            data["recommended_upgrade"] = recommend_upgrade(await self.allowances(spec), data["current_plan"], limit)
        return data

    # ---- lifecycle -----------------------------------------------------------

    async def reserve(
        self,
        feature: str,
        user_id: Any,
        *,
        idempotency_key: str,
        input_chars: int = 0,
        enforce_entitlement: bool = True,
    ) -> AIReservation:
        """Check limits, charge credits (if priced) and commit a ``pending`` usage row.

        ``enforce_entitlement=False`` is for callers that already enforce their own quota on
        durable rows (Support AI counts its messages); credits and logging still apply.
        """
        from app.services.ai.control import global_lock

        spec = get_feature(feature)
        config = await self.ensure_runtime_enabled(spec)
        router, provider = await self.routed(spec)
        if not router.available:
            raise _error(503, "AI_UNAVAILABLE", f"{spec.label} is temporarily unavailable.", feature=spec.key)
        uid = str(user_id)
        key = request_key(uid, spec.key, idempotency_key)
        ent, limit = await self.usage_limit(spec, uid) if enforce_entitlement else (None, None)
        async with global_lock(config, spec.key), _local_lock(f"{spec.key}:{uid}"):
            reservation = await self._reserve_locked(spec, uid, key, ent, limit, input_chars, config)
        reservation.router, reservation.provider = router, provider
        reservation.control = config.features.get(spec.key)
        return reservation

    async def _reserve_locked(self, spec: AIFeatureSpec, uid: str, key: str, ent: Any, limit: Optional[int], input_chars: int,
                              config: Any = None) -> AIReservation:
        from app.services.ai.control import enforce_feature_limits, enforce_global_limits, lock_wide

        try:
            if config is not None:
                await lock_wide(self.db, config, spec.key)  # wide lock first, then the per-user lock
            if _is_postgres(self.db):
                await self.db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"ai:{spec.key}:{uid}"})
            duplicate = (
                await self.db.execute(
                    select(AIUsageLog.id).where(
                        AIUsageLog.request_key == key,
                        AIUsageLog.status.in_((AIUsageStatus.PENDING, AIUsageStatus.SUCCESS)),
                    ).limit(1)
                )
            ).scalar()
            if duplicate is not None:
                raise _error(409, "AI_REQUEST_DUPLICATE", "This request was already submitted.", feature=spec.key)
            if config is not None:  # AC-2 caps: before any credit is charged
                err = lambda status, code, message, **extra: _error(status, code, message, feature=spec.key, **extra)  # noqa: E731
                await enforce_global_limits(self.db, config, error=err)
                await enforce_feature_limits(self.db, config, spec.key, uid, error=err)
            # A request inside the plan allowance is covered by the subscription: never charged.
            # Callers that enforce their own allowance (limit is None) only get here when covered.
            cost = 0
            if limit is not None:
                used = await self.used_in_period(spec, uid)
                if used >= limit:
                    cost = await self.credit_cost(spec)
                if used >= limit and cost <= 0:
                    from app.services.subscriptions.entitlements import recommend_upgrade

                    quota = self._quota(spec, ent, limit, used)
                    monthly = spec.limit_period == "month"
                    raise _error(
                        429, "AI_MONTHLY_LIMIT" if monthly else "AI_DAILY_LIMIT",
                        f"You've used all {limit} {spec.label} requests included in your {quota['current_plan'].title()} plan "
                        f"{'this month' if monthly else 'today'}.",
                        feature=spec.key, **quota,
                        recommended_upgrade=recommend_upgrade(await self.allowances(spec), quota["current_plan"], limit),
                        upgrade_url="/pricing",
                    )

            if cost > 0:  # paid overage beyond the allowance (admin credit rule)
                await self._ensure_credit_job(key, uid, spec)
                try:
                    await self._credits.consume_credits_for_backtest(
                        self.db, uid, cost, description=f"{spec.label} request", job_id=key, auto_commit=False,
                    )
                except ValueError:
                    raise _error(402, "INSUFFICIENT_CREDITS", f"Not enough credits for {spec.label}.",
                                 feature=spec.key, credits_required=cost) from None

            usage_id = uuid.uuid4()  # assigned up front: never read ORM attributes after commit
            row = AIUsageLog(
                id=usage_id, user_id=_uid(uid), feature=spec.key, status=AIUsageStatus.PENDING, request_key=key,
                input_chars=int(input_chars or 0), credits_charged=cost, created_at=_utcnow(),
            )
            self.db.add(row)
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise
        return AIReservation(usage_id=usage_id, request_key=key, feature=spec.key, user_id=uid, credits_charged=cost)

    async def _ensure_credit_job(self, key: str, uid: str, spec: AIFeatureSpec) -> None:
        """``credit_transactions.job_id`` references ``job_status``: one row per charged request."""
        from app.db.models import JobStatus

        job = await self.db.get(JobStatus, key)
        if job is None:
            self.db.add(JobStatus(
                id=key, user_id=_uid(uid), job_type=f"ai_{spec.key}", status="running", progress=0,
                job_data=json.dumps({"feature": spec.key}), started_at=_utcnow(),
            ))
            await self.db.flush()
        else:
            job.status = "running"

    async def complete(self, reservation: AIReservation, result: CompletionResult) -> None:
        row = await self.db.get(AIUsageLog, reservation.usage_id)
        usage = result.usage()
        if row is not None:
            row.status = AIUsageStatus.SUCCESS
            row.provider = usage["provider"]
            row.model = (usage["model"] or "")[:120]
            row.input_tokens = usage["input_tokens"]
            row.output_tokens = usage["output_tokens"]
            row.latency_ms = usage["latency_ms"]
            row.attempts = usage["attempts"]
            row.fallback_used = bool(usage["fallback_from"])
            row.output_chars = len(result.text or "")
            row.completed_at = _utcnow()
        await self._finish_job(reservation, "completed")
        await self.db.commit()
        logger.info(
            "ai.usage feature=%s user=%s status=success provider=%s model=%s tokens_in=%d tokens_out=%d latency_ms=%d attempts=%d fallback=%s credits=%d",
            reservation.feature, user_ref(reservation.user_id), usage["provider"], usage["model"], usage["input_tokens"],
            usage["output_tokens"], usage["latency_ms"], usage["attempts"], usage["fallback_from"] or "-", reservation.credits_charged,
        )

    async def fail(self, reservation: AIReservation, error_kind: str, *, attempts: int = 0) -> None:
        """Mark failed, refund any credits (idempotent) and free the daily-limit slot."""
        try:
            if reservation.credits_charged > 0:
                await self._credits.restore_consumed_credits(
                    self.db, reservation.user_id, job_id=reservation.request_key,
                    description="Refund for failed AI request", auto_commit=False,
                )
            row = await self.db.get(AIUsageLog, reservation.usage_id)
            if row is not None:
                row.status = AIUsageStatus.FAILED
                row.error_kind = (error_kind or "unknown")[:60]
                row.attempts = int(attempts or 0)
                row.completed_at = _utcnow()
            await self._finish_job(reservation, "failed")
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception("ai.usage_fail_bookkeeping feature=%s user=%s", reservation.feature, user_ref(reservation.user_id))
            raise
        logger.warning("ai.usage feature=%s user=%s status=failed error=%s refunded=%d",
                       reservation.feature, user_ref(reservation.user_id), error_kind, reservation.credits_charged)

    async def _finish_job(self, reservation: AIReservation, status: str) -> None:
        if reservation.credits_charged <= 0:
            return
        from app.db.models import JobStatus

        job = await self.db.get(JobStatus, reservation.request_key)
        if job is not None:
            job.status = status
            job.progress = 100
            job.completed_at = _utcnow()

    # ---- one-shot helper ---------------------------------------------------------

    async def run(self, feature: str, user_id: Any, request: CompletionRequest, *, idempotency_key: str) -> AIRunResult:
        """Gate, charge, call exactly one provider (with optional fallback), log, refund on failure."""
        spec = get_feature(feature)
        await self.ensure_runtime_enabled(spec)
        if not self.router.available:
            raise _error(503, "AI_UNAVAILABLE", f"{spec.label} is temporarily unavailable.", feature=spec.key)
        cap = int(getattr(self.cfg, spec.max_output_tokens_setting, 0) or 0)
        if cap and request.max_output_tokens > cap:
            request = replace(request, max_output_tokens=cap)
        input_chars = len(request.system or "") + sum(len(m.content or "") for m in request.messages)
        reservation = await self.reserve(feature, user_id, idempotency_key=idempotency_key, input_chars=input_chars)
        try:
            result = await self.call(reservation, request)
        except AIRequestRejected as exc:
            await self.fail(reservation, exc.code.lower())
            status_code = 413 if exc.code == "AI_INPUT_TOO_LARGE" else 503
            raise _error(status_code, exc.code, str(exc), feature=spec.key) from None
        except AllProvidersFailed as exc:
            await self.fail(reservation, exc.error_kind, attempts=len(exc.errors))
            raise _error(503, "AI_PROVIDER_UNAVAILABLE", f"{spec.label} is temporarily unavailable. You were not charged.",
                         feature=spec.key) from None
        except BaseException:
            await self.fail(reservation, "internal_error")
            raise
        await self.complete(reservation, result)
        return AIRunResult(text=result.text, usage=result.usage(), credits_charged=reservation.credits_charged,
                           usage_id=str(reservation.usage_id))

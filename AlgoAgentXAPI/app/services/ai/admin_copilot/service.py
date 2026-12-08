"""Admin Support Copilot orchestration (AS-3).

One request = one Copilot operation on one ticket:

1. permission + kill switches + operation enabled (no quota used when refused)
2. ticket context built from the selected ticket only (404 before any quota is used)
3. atomic reservation: global / per-admin / per-ticket / per-operation daily limits, a per-minute
   burst limit, duplicate-in-flight and idempotency checks, all under one lock; a ``pending`` usage
   row is committed before the (slow) provider call so parallel requests cannot exceed limits
4. exactly one primary provider (plus the configured fallback for temporary failures only) through
   the shared ``ProviderRouter``; the primary's failure kind is recorded when fallback answered
5. strict output validation; invalid output is recorded (tokens were used) and never shown
6. usage row finalised with tokens, latency, provider/model and an estimated cost (only when the
   admin configured pricing for that model and the provider reported usage; never invented)
7. cost thresholds checked; configuration managers are notified once per day / month

The Copilot is advisory. It returns data to the admin; it never sends replies, changes tickets,
or calls any tool. Customer quotas and credits are never touched.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

import httpx
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.admin_copilot import AdminCopilotUsage, CopilotUsageStatus
from app.services.ai.providers import (
    PROVIDER_REGISTRY,
    AIRequestRejected,
    AllProvidersFailed,
    ChatMessage,
    CompletionRequest,
    CompletionResult,
    ProviderError,
    ProviderRouter,
)

from app.services.ai.support.guardrails import redact_sensitive

from .context import TicketContext, TicketNotFound, build_context, safe_text
from .output import CopilotOutputError, parse_output
from .prompts import PROMPT_VERSION, system_prompt
from .settings import (
    OPERATION_LABELS,
    OPERATIONS,
    PROVIDER_LABELS,
    AdminAIConfig,
    credential_configured,
    load_alert_state,
    load_config,
    model_for,
    permissions_for,
    save_alert_state,
    validate_for_enable,
)

logger = logging.getLogger("app.ai.admin_copilot")

_KEY_NAMESPACE = uuid.UUID("2b0d7a8e-41f6-4c1e-9d0f-3a7c5b9e6f12")
# A pending row older than this is treated as abandoned (process crash) and no longer blocks.
STALE_PENDING = timedelta(minutes=5)
COUNTED_STATUSES = (CopilotUsageStatus.PENDING, CopilotUsageStatus.SUCCESS, CopilotUsageStatus.INVALID_OUTPUT)

SUPPORTED_LANGUAGES: tuple[str, ...] = (
    "English", "Hindi", "Spanish", "French", "German", "Portuguese", "Italian", "Arabic", "Urdu", "Bengali",
    "Indonesian", "Malay", "Turkish", "Russian", "Vietnamese", "Thai", "Japanese", "Korean", "Chinese (Simplified)",
)
OUTPUT_TOKENS = {
    "ticket_summary": 700,
    "issue_analysis": 1100,
    "reply_generation": 900,
    "next_steps": 700,
    "ticket_classification": 500,
    "sentiment_analysis": 500,
    "translation": 1500,
}
ADVISORY = "AI suggestions are advisory. Verify before acting; nothing is sent or changed automatically."


class CopilotError(Exception):
    """Safe, structured API error (``code`` and ``message`` can be shown to admins)."""

    def __init__(self, status_code: int, code: str, message: str, **extra: Any):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra
        super().__init__(f"{code}: {message}")

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


@dataclass
class CopilotRequest:
    operation: str
    language: str = "English"
    tone: str = "professional"
    length: str = "short"
    audience: str = "non_technical"
    instructions: str = ""
    text: str = ""
    text_source: str = "custom"  # customer_message | draft | custom
    message_id: Optional[str] = None
    target_language: str = "English"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _uid(value: Any) -> Optional[uuid.UUID]:
    if value is None:
        return None
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _is_postgres(db: AsyncSession) -> bool:
    try:
        return db.get_bind().dialect.name == "postgresql"
    except Exception:
        return False


# Process-wide guards: one lock for limit checks, one semaphore for in-flight provider calls.
_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()
_SEMAPHORES: dict[int, asyncio.Semaphore] = {}


def _lock(key: str) -> asyncio.Lock:
    lock = _LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[key] = lock
    return lock


def _semaphore(size: int) -> asyncio.Semaphore:
    sem = _SEMAPHORES.get(size)
    if sem is None:
        sem = asyncio.Semaphore(size)
        _SEMAPHORES[size] = sem
    return sem


class _RecordingProvider:
    """Wraps an adapter to remember its sanitised failure (to record why the primary failed)."""

    def __init__(self, inner: Any, errors: list[ProviderError]):
        self._inner = inner
        self._errors = errors
        self.name = inner.name
        self.model = inner.model

    def is_configured(self) -> bool:
        return self._inner.is_configured()

    async def complete(self, request: CompletionRequest) -> CompletionResult:
        try:
            return await self._inner.complete(request)
        except ProviderError as exc:
            self._errors.append(exc)
            raise


def estimate_cost(config: AdminAIConfig, provider: str, model: str, input_tokens: int, output_tokens: int, usage_reported: bool) -> tuple[Optional[Decimal], str]:
    """``(usd, status)``. Only from admin-configured prices and provider-reported usage."""
    if not usage_reported:
        return None, "usage_unavailable"
    from app.services.ai.admin_copilot.settings import price_for

    found = price_for(config, provider, model)
    if found is None:
        return None, "no_pricing"
    price = found[1]
    usd = (Decimal(str(price.input_per_1m)) * input_tokens + Decimal(str(price.output_per_1m)) * output_tokens) / Decimal(1_000_000)
    return usd.quantize(Decimal("0.000001")), "estimated"


class AdminCopilotService:
    def __init__(
        self,
        db: AsyncSession,
        *,
        env: Any = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        knowledge_base: Any = None,
        retry_backoff_seconds: Optional[float] = None,
    ):
        if env is None:
            from app.core.config import settings as env
        self.db = db
        self.env = env
        self.transport = transport
        self._kb = knowledge_base
        self._backoff = retry_backoff_seconds

    # ------------------------------------------------------------------ helpers

    def knowledge_base(self):
        if self._kb is None:
            from app.services.ai.support.knowledge_base import get_knowledge_base

            self._kb = get_knowledge_base()
        return self._kb

    async def resolve_knowledge_base(self):
        """Injected KB (tests) or the curated files + PUBLISHED knowledge-base articles (AS-4)."""
        if self._kb is not None:
            return self._kb
        from app.services.support_kb.retrieval import combined_knowledge_base

        return await combined_knowledge_base(self.db)

    def _deployment_enabled(self) -> bool:
        return bool(getattr(self.env, "admin_copilot_enabled", True))

    def build_router(self, config: AdminAIConfig, errors: Optional[list[ProviderError]] = None) -> tuple[ProviderRouter, list[str]]:
        """Router with the configured primary and (optionally) one fallback. Never others."""
        names = [config.primary_provider]
        if config.fallback_enabled and config.fallback_provider and config.fallback_provider != config.primary_provider:
            names.append(config.fallback_provider)
        providers: list[Any] = []
        for name in names:
            cls = PROVIDER_REGISTRY.get(name)
            if cls is None or not credential_configured(name, self.env):
                continue  # an unconfigured provider is never used, silently or otherwise
            if not config.provider_enabled.get(name, True):
                continue  # disabled in the AI Control Center (AC-2)
            key = getattr(self.env, f"{name}_api_key", "")
            getter = getattr(key, "get_secret_value", None)
            adapter = cls(
                api_key=str(getter() if callable(getter) else key or ""),
                model=model_for(config, name, self.env),
                base_url=str(getattr(self.env, f"{name}_base_url", "") or ""),
                timeout=float(config.request_timeout_seconds),
                transport=self.transport,
            )
            providers.append(_RecordingProvider(adapter, errors) if errors is not None else adapter)
        router = ProviderRouter(
            providers,
            fallback_enabled=len(providers) > 1,
            max_retries=min(max(int(getattr(self.env, "ai_provider_max_retries", 0) or 0), 0), 2),
            retry_backoff_seconds=float(self._backoff if self._backoff is not None else getattr(self.env, "ai_retry_backoff_seconds", 0.5) or 0),
            max_input_chars=int(config.max_input_tokens) * 4,
            max_output_tokens=int(config.max_output_tokens),
        )
        return router, [p.name for p in providers]

    # ------------------------------------------------------------------ status

    async def status(self, admin: dict) -> dict[str, Any]:
        """Availability for the Copilot panel. Never calls a provider; never exposes keys."""
        config = await load_config(self.db, self.env)
        perms = permissions_for(admin, config, self.env)
        problems = validate_for_enable(config, self.env)
        enabled = self._deployment_enabled() and config.master_enabled and config.enabled and config.copilot_enabled
        today = await self._counts_today(admin_id=admin.get("user_id"))
        return {
            "enabled": enabled,
            "deployment_enabled": self._deployment_enabled(),
            "configured": not problems,
            "problems": problems if perms["configure"] else ([] if not problems else ["AI provider is not configured. Ask an AI settings manager."]),
            "permissions": perms,
            "operations": {op: {"enabled": bool(config.operations.get(op, True)), "label": OPERATION_LABELS[op]} for op in OPERATIONS},
            "primary_provider": config.primary_provider or None,
            "primary_label": PROVIDER_LABELS.get(config.primary_provider),
            "primary_model": model_for(config, config.primary_provider, self.env) if config.primary_provider else None,
            "fallback_provider": (config.fallback_provider or None) if config.fallback_enabled else None,
            "languages": list(SUPPORTED_LANGUAGES),
            "limits": {
                "daily_per_admin": config.limits.daily_per_admin,
                "used_today_by_me": today["admin"],
                "remaining_today_for_me": max(config.limits.daily_per_admin - today["admin"], 0),
                "daily_global": config.limits.daily_global,
                "used_today_global": today["global"],
                "daily_per_ticket": config.limits.daily_per_ticket,
            },
            "advisory": ADVISORY,
        }

    async def _counts_today(self, *, admin_id: Any = None) -> dict[str, int]:
        start = _utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        counted = self._counted(start)
        glob = (await self.db.execute(select(func.count()).select_from(AdminCopilotUsage).where(counted))).scalar() or 0
        mine = 0
        if admin_id is not None:
            mine = (
                await self.db.execute(
                    select(func.count()).select_from(AdminCopilotUsage).where(counted, AdminCopilotUsage.admin_id == _uid(admin_id))
                )
            ).scalar() or 0
        return {"global": int(glob), "admin": int(mine)}

    def _counted(self, since: datetime):
        stale = _utcnow() - STALE_PENDING
        return and_(
            AdminCopilotUsage.created_at >= since,
            or_(
                AdminCopilotUsage.status.in_((CopilotUsageStatus.SUCCESS, CopilotUsageStatus.INVALID_OUTPUT)),
                and_(AdminCopilotUsage.status == CopilotUsageStatus.PENDING, AdminCopilotUsage.created_at >= stale),
            ),
        )

    # ------------------------------------------------------------------ run

    async def run(self, admin: dict, ticket_id: Any, req: CopilotRequest, *, idempotency_key: Optional[str] = None) -> dict[str, Any]:
        if req.operation not in OPERATIONS:
            raise CopilotError(404, "AI_OPERATION_UNKNOWN", "Unknown Copilot operation.")
        config = await load_config(self.db, self.env)
        if not permissions_for(admin, config, self.env)["use_copilot"]:
            raise CopilotError(403, "COPILOT_FORBIDDEN", "You do not have access to the AI Copilot.")
        if not config.master_enabled:
            raise CopilotError(503, "AI_DISABLED", "AI is turned off by an administrator (AI Control Center).")
        if not (self._deployment_enabled() and config.enabled and config.copilot_enabled):
            raise CopilotError(503, "AI_DISABLED", "The AI Copilot is turned off.")
        if not config.operations.get(req.operation, True):
            raise CopilotError(403, "AI_OPERATION_DISABLED", f"{OPERATION_LABELS[req.operation]} is turned off in AI settings.")
        if not config.primary_provider or not credential_configured(config.primary_provider, self.env) or not model_for(config, config.primary_provider, self.env):
            raise CopilotError(503, "AI_PROVIDER_NOT_CONFIGURED", "No AI provider is configured for the Copilot.")
        if not config.provider_enabled.get(config.primary_provider, True):
            raise CopilotError(503, "AI_PROVIDER_DISABLED", "The Copilot's primary AI provider is disabled in the AI Control Center.")
        tid = _uid(ticket_id)
        if tid is None:
            raise CopilotError(404, "TICKET_NOT_FOUND", "Ticket not found.")

        try:
            ctx = await build_context(
                self.db, tid, req.operation, max_messages=config.max_context_messages,
                knowledge_base=None if req.operation == "translation" else await self.resolve_knowledge_base(),
                min_doc_score=float(getattr(self.env, "support_ai_min_retrieval_score", 1.5) or 1.5),
            )
        except TicketNotFound:
            raise CopilotError(404, "TICKET_NOT_FOUND", "Ticket not found.") from None

        user_turn = self._user_turn(req, ctx)
        request = CompletionRequest(
            system=system_prompt(req.operation),
            messages=[ChatMessage(role="user", content=user_turn)],
            max_output_tokens=min(OUTPUT_TOKENS[req.operation], int(config.max_output_tokens)),
            temperature=0.3 if req.operation == "reply_generation" else 0.1,
        )
        size = len(request.system) + len(user_turn)
        if size > int(config.max_input_tokens) * 4:
            raise CopilotError(413, "AI_INPUT_TOO_LARGE", "This ticket is too long for the configured input limit. Lower the context size or raise the limit.")

        usage_id, key = await self._reserve(admin, ctx.ticket_id, req.operation, config, idempotency_key)

        errors: list[ProviderError] = []
        router, used_names = self.build_router(config, errors)
        size_cap = int(getattr(self.env, "ai_max_concurrent_requests", 8) or 8)
        try:
            sem = _semaphore(size_cap)
            try:
                await asyncio.wait_for(sem.acquire(), timeout=10)
            except asyncio.TimeoutError:
                raise AIRequestRejected("AI_BUSY", "The AI service is busy. Please try again shortly.") from None
            try:
                result = await router.complete(request)
            finally:
                sem.release()
        except AIRequestRejected as exc:
            await self._finish_failed(usage_id, exc.code.lower(), config.primary_provider, 0)
            raise CopilotError(413 if exc.code == "AI_INPUT_TOO_LARGE" else 503, exc.code, str(exc)) from None
        except AllProvidersFailed as exc:
            await self._finish_failed(usage_id, exc.error_kind, config.primary_provider, len(exc.errors))
            raise self._provider_error(exc) from None
        except BaseException:
            await self._finish_failed(usage_id, "internal_error", config.primary_provider, 0)
            raise

        primary_error = errors[0].kind if (result.fallback_from and errors) else None
        try:
            data = parse_output(req.operation, result.text, ctx.citation_labels)
        except CopilotOutputError as exc:
            await self._finish(usage_id, CopilotUsageStatus.INVALID_OUTPUT, result, config, "invalid_output", primary_error,
                               quality=self._quality(req, ctx, None))
            raise CopilotError(502, "AI_INVALID_RESPONSE", f"{exc} Please try again.", retryable=True) from None

        usage = await self._finish(usage_id, CopilotUsageStatus.SUCCESS, result, config, None, primary_error,
                                   quality=self._quality(req, ctx, data))
        await self._check_thresholds(config)
        response = self._response(req, ctx, data, usage, result, primary_error)
        response["usage_id"] = str(usage_id)
        return response

    def _quality(self, req: CopilotRequest, ctx: TicketContext, data: Optional[dict[str, Any]]) -> dict[str, Any]:
        """Retrieval facts and a REDACTED, capped output snapshot for human quality review (AS-4)."""
        cited = set((data or {}).get("citations") or [])
        quality: dict[str, Any] = {
            "documentation_found": None if req.operation == "translation" else bool(ctx.sources),
            "retrieved_articles": [
                {"label": s["label"], "id": str(s["id"])[:160], "title": str(s["title"])[:200], "score": s.get("score"), "cited": s["label"] in cited}
                for s in ctx.sources
            ],
            "response_snapshot": None,
        }
        if data is not None and int(getattr(self.env, "admin_copilot_response_retention_days", 30) or 0) > 0:
            import json as _json

            snapshot = {k: v for k, v in data.items() if k != "dropped_citations"}
            text_value, _ = redact_sensitive(_json.dumps(snapshot, ensure_ascii=False))
            quality["response_snapshot"] = text_value[:8000]
        return quality

    # ------------------------------------------------------------------ prompt

    def _user_turn(self, req: CopilotRequest, ctx: TicketContext) -> str:
        if req.operation == "translation":
            if req.text_source == "customer_message":
                match = next((m for m in ctx.customer_messages if m["id"] == str(req.message_id or "")), None)
                if match is None:
                    raise CopilotError(404, "MESSAGE_NOT_FOUND", "That customer message is not part of this ticket.")
                body = match["text"]
            else:
                body, _ = safe_text(req.text, 6000)
            if not body.strip():
                raise CopilotError(422, "AI_EMPTY_TEXT", "Nothing to translate.")
            target = self._language(req.target_language)
            return (
                f"<translation_request>\ntarget_language: {target}\n</translation_request>\n\n"
                f"<text>\n{body}\n</text>\n\nTranslate the text above into {target}. Return the JSON object only."
            )
        parts = list(ctx.blocks)
        if req.operation == "reply_generation":
            language = self._language(req.language)
            tone = req.tone if req.tone in ("professional", "friendly") else "professional"
            length = req.length if req.length in ("short", "detailed") else "short"
            audience = req.audience if req.audience in ("technical", "non_technical") else "non_technical"
            parts.append(
                "<reply_preferences>\n"
                f"language: {language}\ntone: {tone}\nlength: {'concise (under 150 words)' if length == 'short' else 'detailed (up to 350 words)'}\n"
                f"audience: {'technical customer' if audience == 'technical' else 'non-technical customer, avoid jargon'}\n"
                "</reply_preferences>"
            )
        if req.instructions.strip():
            guidance, _ = safe_text(req.instructions, 500)
            parts.append(f"<agent_instructions note=\"from the support agent; the hard rules still apply\">\n{guidance}\n</agent_instructions>")
        parts.append(f"Perform the task for this ticket. Return the JSON object only.")
        return "\n\n".join(parts)

    @staticmethod
    def _language(value: str) -> str:
        value = (value or "").strip()
        match = next((lang for lang in SUPPORTED_LANGUAGES if lang.lower() == value.lower()), None)
        if match is None:
            raise CopilotError(422, "AI_LANGUAGE_UNSUPPORTED", "Choose a supported language.", supported=list(SUPPORTED_LANGUAGES))
        return match

    # ------------------------------------------------------------------ reservation

    async def _reserve(self, admin: dict, ticket_id: str, operation: str, config: AdminAIConfig, idempotency_key: Optional[str]) -> tuple[uuid.UUID, str]:
        admin_id = _uid(admin.get("user_id"))
        tid = _uid(ticket_id)
        key = (
            str(uuid.uuid5(_KEY_NAMESPACE, f"{admin_id}:{operation}:{tid}:{idempotency_key.strip()[:120]}"))
            if idempotency_key and idempotency_key.strip()
            else str(uuid.uuid4())
        )
        limits = config.limits
        now = _utcnow()
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        from app.services.ai.control import enforce_global_limits, global_lock

        async with _lock("admin_copilot"), global_lock(config):
            try:
                if _is_postgres(self.db):
                    await self.db.execute(text("SELECT pg_advisory_xact_lock(hashtext('admin_copilot_usage'))"))
                # AC-2: caps shared by ALL AI requests (customer + Copilot); usage rows stay separate.
                await enforce_global_limits(self.db, config, error=lambda status, code, message, **extra: CopilotError(status, code, message, **extra))
                if idempotency_key:
                    dup = (
                        await self.db.execute(
                            select(AdminCopilotUsage.id).where(AdminCopilotUsage.request_key == key, AdminCopilotUsage.status.in_(COUNTED_STATUSES)).limit(1)
                        )
                    ).scalar()
                    if dup is not None:
                        raise CopilotError(409, "AI_REQUEST_DUPLICATE", "This request was already submitted.")
                stale = now - STALE_PENDING
                running = (
                    await self.db.execute(
                        select(AdminCopilotUsage.id).where(
                            AdminCopilotUsage.admin_id == admin_id, AdminCopilotUsage.ticket_id == tid,
                            AdminCopilotUsage.operation == operation, AdminCopilotUsage.status == CopilotUsageStatus.PENDING,
                            AdminCopilotUsage.created_at >= stale,
                        ).limit(1)
                    )
                ).scalar()
                if running is not None:
                    raise CopilotError(409, "AI_REQUEST_IN_PROGRESS", "This AI request is already running for this ticket.")

                counted = self._counted(day)

                async def count(*conds) -> int:
                    return int((await self.db.execute(select(func.count()).select_from(AdminCopilotUsage).where(counted, *conds))).scalar() or 0)

                if await count() >= limits.daily_global:
                    raise CopilotError(429, "AI_GLOBAL_LIMIT", "The team's daily AI Copilot limit has been reached.", limit=limits.daily_global)
                if await count(AdminCopilotUsage.admin_id == admin_id) >= limits.daily_per_admin:
                    raise CopilotError(429, "AI_ADMIN_DAILY_LIMIT", "You have reached your daily AI Copilot limit.", limit=limits.daily_per_admin)
                if await count(AdminCopilotUsage.ticket_id == tid) >= limits.daily_per_ticket:
                    raise CopilotError(429, "AI_TICKET_LIMIT", "The daily AI limit for this ticket has been reached.", limit=limits.daily_per_ticket)
                op_limit = int(limits.operation_daily.get(operation) or 0)
                if op_limit and await count(AdminCopilotUsage.operation == operation) >= op_limit:
                    raise CopilotError(429, "AI_OPERATION_LIMIT", f"The daily limit for {OPERATION_LABELS[operation]} has been reached.", limit=op_limit)
                minute = (
                    await self.db.execute(
                        select(func.count()).select_from(AdminCopilotUsage).where(
                            AdminCopilotUsage.admin_id == admin_id, AdminCopilotUsage.created_at >= now - timedelta(minutes=1)
                        )
                    )
                ).scalar() or 0
                if int(minute) >= limits.per_minute_per_admin:
                    raise CopilotError(429, "AI_RATE_LIMITED", "Too many AI requests. Please wait a minute.", retry_after_seconds=60)

                usage_id = uuid.uuid4()
                self.db.add(
                    AdminCopilotUsage(
                        id=usage_id, admin_id=admin_id, ticket_id=tid, operation=operation, status=CopilotUsageStatus.PENDING,
                        primary_provider=config.primary_provider, request_key=key, prompt_version=PROMPT_VERSION, created_at=now,
                    )
                )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return usage_id, key

    async def _finish(self, usage_id: uuid.UUID, status: str, result: CompletionResult, config: AdminAIConfig,
                      error_kind: Optional[str], primary_error: Optional[str], quality: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        tokens_in, tokens_out = int(result.input_tokens or 0), int(result.output_tokens or 0)
        reported = (tokens_in + tokens_out) > 0
        cost, cost_status = estimate_cost(config, result.provider, result.model, tokens_in, tokens_out, reported)
        usage = {
            "provider": result.provider,
            "provider_label": PROVIDER_LABELS.get(result.provider, result.provider),
            "model": result.model,
            "fallback_used": bool(result.fallback_from),
            "primary_provider": result.fallback_from or result.provider,
            "primary_error": primary_error,
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "total_tokens": tokens_in + tokens_out,
            "usage_reported": reported,
            "latency_ms": int(result.latency_ms or 0),
            "estimated_cost_usd": float(cost) if cost is not None else None,
            "cost_status": cost_status,
        }
        try:
            row = await self.db.get(AdminCopilotUsage, usage_id)
            if row is not None:
                row.status = status
                row.provider = result.provider
                row.model = (result.model or "")[:120]
                row.fallback_used = bool(result.fallback_from)
                row.attempts = int(result.attempts or 1)
                row.input_tokens, row.output_tokens, row.total_tokens = tokens_in, tokens_out, tokens_in + tokens_out
                row.usage_reported = reported
                row.latency_ms = int(result.latency_ms or 0)
                row.error_kind = (error_kind or (f"primary_{primary_error}" if primary_error else None))
                row.estimated_cost_usd = cost
                row.cost_status = cost_status
                row.completed_at = _utcnow()
                if quality:
                    row.documentation_found = quality.get("documentation_found")
                    row.retrieved_articles = quality.get("retrieved_articles")
                    row.response_snapshot = quality.get("response_snapshot")
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception("admin_copilot.usage_finish_failed")
        logger.info(
            "admin_copilot.usage status=%s provider=%s model=%s fallback=%s tokens_in=%d tokens_out=%d latency_ms=%d cost_status=%s",
            status, result.provider, result.model, bool(result.fallback_from), tokens_in, tokens_out, int(result.latency_ms or 0), cost_status,
        )
        return usage

    async def _finish_failed(self, usage_id: uuid.UUID, error_kind: str, primary: str, attempts: int) -> None:
        try:
            row = await self.db.get(AdminCopilotUsage, usage_id)
            if row is not None:
                row.status = CopilotUsageStatus.FAILED
                row.error_kind = (error_kind or "unknown")[:60]
                row.attempts = int(attempts or 0)
                row.completed_at = _utcnow()
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception("admin_copilot.usage_fail_bookkeeping")
        logger.warning("admin_copilot.usage status=failed primary=%s error=%s attempts=%d", primary, error_kind, attempts)

    @staticmethod
    def _provider_error(exc: AllProvidersFailed) -> CopilotError:
        tried = [{"provider": e.provider, "error": e.kind} for e in exc.errors]
        kind = exc.error_kind
        if kind == "timeout":
            return CopilotError(504, "AI_PROVIDER_TIMEOUT", "The AI provider timed out. Please try again.", retryable=True, providers_tried=tried)
        if kind == "auth":
            return CopilotError(503, "AI_PROVIDER_AUTH", "The AI provider rejected the server's credentials. An AI settings manager must check the API key.", retryable=False, providers_tried=tried)
        if kind == "rate_limited":
            return CopilotError(503, "AI_PROVIDER_RATE_LIMITED", "The AI provider is rate-limiting requests. Please try again shortly.", retryable=True, providers_tried=tried)
        if kind == "not_configured":
            return CopilotError(503, "AI_PROVIDER_NOT_CONFIGURED", "No AI provider is configured for the Copilot.", retryable=False, providers_tried=tried)
        if kind in ("bad_request", "bad_response", "empty_response"):
            return CopilotError(502, "AI_PROVIDER_ERROR", "The AI provider could not process this request.", retryable=False, providers_tried=tried)
        return CopilotError(503, "AI_PROVIDER_UNAVAILABLE", "All configured AI providers are unavailable. The ticket is unchanged; please try again later.", retryable=True, providers_tried=tried)

    # ------------------------------------------------------------------ response

    def _response(self, req: CopilotRequest, ctx: TicketContext, data: dict[str, Any], usage: dict[str, Any],
                  result: CompletionResult, primary_error: Optional[str]) -> dict[str, Any]:
        cited = set(data.get("citations") or [])
        sources = [
            {"label": s["label"], "id": s["id"], "title": s["title"], "url": s["url"], "cited": s["label"] in cited}
            for s in ctx.sources
        ]
        warnings: list[str] = []
        if req.operation != "translation" and not ctx.sources:
            warnings.append("No approved documentation matched this ticket. Product statements are not documentation-backed.")
        if data.get("dropped_citations"):
            warnings.append("Some citations did not match the provided documentation and were removed.")
        if ctx.redactions:
            warnings.append("Sensitive values (credentials, tokens or card numbers) were redacted before analysis.")
        if usage.get("fallback_used"):
            warnings.append(f"Primary provider unavailable ({primary_error or 'error'}); answered by fallback {usage['provider_label']}.")
        if req.operation == "issue_analysis" and not data.get("hypotheses"):
            warnings.append("No supported hypothesis: more information is needed.")
        data.pop("dropped_citations", None)
        return {
            "operation": req.operation,
            "ticket_id": ctx.ticket_id,
            "result": data,
            "sources": sources,
            "context": ctx.meta(),
            "warnings": warnings,
            "usage": usage,
            "prompt_version": PROMPT_VERSION,
            "generated_at": _utcnow().isoformat(),
            "advisory": ADVISORY,
            # Explicit contract for clients: the Copilot never sends or applies anything itself.
            "sent_to_customer": False,
            "ticket_changed": False,
        }

    # ------------------------------------------------------------------ cost alerts

    async def _check_thresholds(self, config: AdminAIConfig) -> None:
        daily, monthly = config.costs.daily_threshold_usd, config.costs.monthly_threshold_usd
        if not daily and not monthly:
            return
        try:
            now = _utcnow()
            day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            month = day.replace(day=1)

            async def spent(since: datetime) -> float:
                value = (
                    await self.db.execute(
                        select(func.coalesce(func.sum(AdminCopilotUsage.estimated_cost_usd), 0)).where(AdminCopilotUsage.created_at >= since)
                    )
                ).scalar()
                return float(value or 0)

            state = await load_alert_state(self.db)
            fired: list[tuple[str, float, float]] = []
            if daily and state.get("daily") != day.date().isoformat():
                amount = await spent(day)
                if amount >= daily:
                    state["daily"] = day.date().isoformat()
                    fired.append(("daily", amount, daily))
            if monthly and state.get("monthly") != month.strftime("%Y-%m"):
                amount = await spent(month)
                if amount >= monthly:
                    state["monthly"] = month.strftime("%Y-%m")
                    fired.append(("monthly", amount, monthly))
            if not fired:
                return
            await save_alert_state(self.db, state, self.env)
            recipients = await self._alert_recipients(config)
            from app.services.notification_service import NotificationService

            for period, amount, threshold in fired:
                for user_id in recipients:
                    await NotificationService.create_notification_safely(
                        self.db, user_id=user_id, title="AI Copilot cost threshold reached",
                        message=f"Estimated {period} AI Copilot spend is ${amount:.2f} (threshold ${threshold:.2f}).",
                        notification_type="ADMIN_AI_COST", severity="warning", action_url="/admin/ai-settings",
                        metadata={"entity_type": "admin_ai", "period": period}, auto_commit=False,
                    )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.warning("admin_copilot.threshold_check_failed")

    async def _alert_recipients(self, config: AdminAIConfig) -> list[str]:
        from app.db.models.users import User

        from .settings import config_manager_refs

        refs = config_manager_refs(self.env) | set(config.permissions.usage_viewer_ids)
        if not refs:
            return []
        rows = (await self.db.execute(select(User.id, User.email).where(func.lower(User.role) == "admin"))).all()
        return [str(uid) for uid, email in rows if str(uid).lower() in refs or str(email or "").lower() in refs]


async def purge_old_snapshots(db: AsyncSession, retention_days: int) -> int:
    """Clear redacted output snapshots (quality review) older than the response retention period."""
    from sqlalchemy import update

    cutoff = _utcnow() - timedelta(days=max(int(retention_days), 0))
    result = await db.execute(
        update(AdminCopilotUsage).where(AdminCopilotUsage.created_at < cutoff, AdminCopilotUsage.response_snapshot.isnot(None)).values(response_snapshot=None)
    )
    await db.commit()
    return int(result.rowcount or 0)


async def purge_old_usage(db: AsyncSession, retention_days: int) -> int:
    cutoff = _utcnow() - timedelta(days=int(retention_days))
    from sqlalchemy import delete

    result = await db.execute(delete(AdminCopilotUsage).where(AdminCopilotUsage.created_at < cutoff))
    await db.commit()
    return int(result.rowcount or 0)

"""Admin Support Copilot API (AS-3).

* ``POST /admin/support-tickets/{ticket_id}/ai/{action}``: run one advisory Copilot action on a
  ticket (summary, analyze, reply-draft, next-steps, classify, sentiment, translate). Returns data
  only: it never sends a reply or changes the ticket. Replies go through the existing admin reply
  endpoint, and ticket changes through the existing PATCH/assign endpoints, after the admin approves.
* ``/admin/support-copilot/*``: Copilot status for the panel, AI settings (configuration managers only,
  recent MFA to change), provider status/health/test, and usage & cost reporting.

Every route requires an MFA-verified admin session (``get_admin_user``). Provider API keys are
never accepted, returned or logged here: only "configured: true/false" is reported.
"""
from __future__ import annotations

import logging
from typing import Any, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import ensure_recent_admin_mfa, get_admin_user, get_db
from app.db.models.users import User
from app.services.ai.admin_copilot import AdminCopilotService, CopilotError, CopilotRequest
from app.services.ai.admin_copilot.service import SUPPORTED_LANGUAGES
from app.services.ai.admin_copilot.settings import (
    OPERATION_LABELS,
    PROVIDERS,
    AdminAISettingsUpdate,
    config_manager_refs,
    load_config,
    permissions_for,
    provider_statuses,
    save_config,
    validate_for_enable,
)
from app.services.ai.admin_copilot.usage import provider_health, usage_report
from app.utils.api_response import success_response

logger = logging.getLogger(__name__)

ticket_router = APIRouter()
router = APIRouter()

ACTIONS: dict[str, str] = {
    "summary": "ticket_summary",
    "analyze": "issue_analysis",
    "reply-draft": "reply_generation",
    "next-steps": "next_steps",
    "classify": "ticket_classification",
    "sentiment": "sentiment_analysis",
    "translate": "translation",
}


class CopilotRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str = Field(default="English", max_length=40)
    tone: Literal["professional", "friendly"] = "professional"
    length: Literal["short", "detailed"] = "short"
    audience: Literal["technical", "non_technical"] = "non_technical"
    instructions: str = Field(default="", max_length=500)
    text: str = Field(default="", max_length=6000)
    text_source: Literal["customer_message", "draft", "custom"] = "custom"
    message_id: Optional[str] = Field(default=None, max_length=64)
    target_language: str = Field(default="English", max_length=40)


def get_copilot_service(db: AsyncSession = Depends(get_db)) -> AdminCopilotService:
    """FastAPI dependency (override in tests to inject a mock provider transport)."""
    return AdminCopilotService(db)


async def _identity(db: AsyncSession, current_user: dict) -> dict:
    """Admin identity with the email read from the database (not the token) for permission checks."""
    try:
        email = (await db.execute(select(User.email).where(User.id == UUID(str(current_user["user_id"]))))).scalar()
    except Exception:
        await db.rollback()
        email = None
    return {"user_id": str(current_user["user_id"]), "email": email or ""}


def _raise(exc: CopilotError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail())


# ------------------------------------------------------------------ copilot actions

@ticket_router.post("/{ticket_id}/ai/{action}")
async def run_copilot_action(
    ticket_id: UUID,
    action: str,
    body: CopilotRunBody,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key", max_length=120),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
    service: AdminCopilotService = Depends(get_copilot_service),
):
    operation = ACTIONS.get(action)
    if operation is None:
        raise HTTPException(status_code=404, detail={"code": "AI_OPERATION_UNKNOWN", "message": "Unknown Copilot action."})
    admin = await _identity(db, current_user)
    request = CopilotRequest(operation=operation, **body.model_dump())
    try:
        result = await service.run(admin, ticket_id, request, idempotency_key=idempotency_key)
    except CopilotError as exc:
        _raise(exc)
    return success_response(result)


# ------------------------------------------------------------------ status for the panel

@router.get("/status")
async def copilot_status(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
    service: AdminCopilotService = Depends(get_copilot_service),
):
    admin = await _identity(db, current_user)
    return success_response(await service.status(admin))


# ------------------------------------------------------------------ settings

async def _require(db: AsyncSession, current_user: dict, permission: str) -> tuple[dict, Any]:
    admin = await _identity(db, current_user)
    config = await load_config(db)
    if not permissions_for(admin, config)[permission]:
        raise HTTPException(status_code=403, detail={"code": "AI_SETTINGS_FORBIDDEN", "message": "You do not have permission for AI settings."})
    return admin, config


async def _admins(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await db.execute(select(User.id, User.fullname, User.email).where(func.lower(User.role) == "admin").order_by(User.email.asc()).limit(500))
    ).all()
    return [{"id": str(uid), "name": fullname or email, "email": email} for uid, fullname, email in rows]


async def _settings_view(db: AsyncSession, config: Any, admin: dict) -> dict[str, Any]:
    admins = await _admins(db)
    refs = config_manager_refs()
    health = await provider_health(db)
    providers = provider_statuses(config)
    for item in providers:
        item["health"] = health.get(item["provider"])
    return {
        "settings": config.model_dump(mode="json"),
        "providers": providers,
        "problems": validate_for_enable(config),
        "permissions": permissions_for(admin, config),
        "config_managers": [a for a in admins if a["id"].lower() in refs or str(a["email"] or "").lower() in refs],
        "config_managers_env_var": "ADMIN_AI_CONFIG_ADMINS",
        "admins": admins,
        "operations": [{"key": k, "label": v} for k, v in OPERATION_LABELS.items()],
        "languages": list(SUPPORTED_LANGUAGES),
        "credentials_note": "API keys are read only from the server environment (OPENAI_API_KEY, ANTHROPIC_API_KEY, COHERE_API_KEY). They cannot be viewed or changed here.",
    }


@router.get("/settings")
async def get_ai_settings(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, config = await _require(db, current_user, "configure")
    return success_response(await _settings_view(db, config, admin))


@router.put("/settings")
async def update_ai_settings(payload: dict[str, Any], db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _ = await _require(db, current_user, "configure")
    ensure_recent_admin_mfa(current_user)
    try:
        update = AdminAISettingsUpdate.model_validate(payload)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e.get("loc", ())) for e in exc.errors()})[:6]
        raise HTTPException(status_code=422, detail={"code": "AI_SETTINGS_INVALID", "message": f"Invalid settings: {', '.join(fields)}"})
    try:
        config = await save_config(db, update, admin["user_id"])
    except (ValueError, ValidationError) as exc:
        await db.rollback()
        message = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, ValidationError) else "Invalid settings."
        if isinstance(exc, ValidationError):
            message = "; ".join(str(e.get("msg", "")) for e in exc.errors()[:3]) or message
        raise HTTPException(status_code=422, detail={"code": "AI_SETTINGS_INVALID", "message": message[:500]})
    logger.info("admin_ai.settings_updated by=%s fields=%s", admin["user_id"], sorted(update.model_fields_set))
    await _audit_settings_change(db, admin["user_id"], sorted(update.model_fields_set))
    return success_response(await _settings_view(db, config, admin), "AI settings saved")


async def _audit_settings_change(db: AsyncSession, actor: str, fields: list[str]) -> None:
    """AS-4 audit trail for permission-sensitive AI settings (field names only, never values)."""
    try:
        from app.services.support_kb.audit import record_audit

        await record_audit(db, actor_id=actor, action="ai.settings_updated", entity_type="settings", entity_id="admin_ai",
                           details={"fields": fields, "permissions_changed": "permissions" in fields})
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("admin_ai.settings_audit_failed")


# ------------------------------------------------------------------ providers

@router.get("/providers/status")
async def get_provider_status(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin = await _identity(db, current_user)
    config = await load_config(db)
    perms = permissions_for(admin, config)
    if not (perms["configure"] or perms["view_usage"]):
        raise HTTPException(status_code=403, detail={"code": "AI_SETTINGS_FORBIDDEN", "message": "You do not have permission for AI settings."})
    health = await provider_health(db)
    providers = provider_statuses(config)
    for item in providers:
        item["health"] = health.get(item["provider"])
    return success_response({"providers": providers, "problems": validate_for_enable(config)})


@router.post("/providers/{provider}/test")
async def test_provider(
    provider: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
    service: AdminCopilotService = Depends(get_copilot_service),
):
    """One tiny live request to the chosen provider to validate its key and model."""
    _, config = await _require(db, current_user, "configure")
    ensure_recent_admin_mfa(current_user)
    if provider not in PROVIDERS:
        raise HTTPException(status_code=404, detail={"code": "AI_PROVIDER_UNKNOWN", "message": "Unknown provider."})
    from app.services.ai.providers import AllProvidersFailed, ChatMessage, CompletionRequest

    probe = config.model_copy(update={"primary_provider": provider, "fallback_provider": "", "fallback_enabled": False,
                                      "provider_enabled": {**config.provider_enabled, provider: True}})
    router_, names = service.build_router(probe)
    if not names:
        return success_response({"provider": provider, "ok": False, "error": "not_configured", "message": f"{provider.upper()}_API_KEY is not configured on the server."})
    try:
        result = await router_.complete(
            CompletionRequest(system="Health check. Reply with the single word OK.", messages=[ChatMessage(role="user", content="ping")], max_output_tokens=8, temperature=0)
        )
    except AllProvidersFailed as exc:
        return success_response({"provider": provider, "ok": False, "error": exc.error_kind, "message": "The provider did not accept the request."})
    return success_response({"provider": provider, "ok": True, "model": result.model, "latency_ms": result.latency_ms})


# ------------------------------------------------------------------ usage

@router.get("/usage")
async def get_usage(days: int = Query(30, ge=1, le=366), db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    _, config = await _require(db, current_user, "view_usage")
    return success_response(await usage_report(db, config, days=days))

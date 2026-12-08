"""AI Control Center admin API (AC-2), mounted at ``/admin/ai-control``.

Extends the existing AI settings (same ``admin_ai_settings`` row, same permission model as the
Admin Copilot settings): reading needs the AI "view usage" or "configure" permission; changing
settings needs a configuration manager (``ADMIN_AI_CONFIG_ADMINS``) with a recent MFA check.

* ``GET  /overview`` - master switch, per-operation availability and routing, provider status
  (credential configured: true/false only), today's request counts and budget warnings.
* ``GET  /settings`` / ``PUT /settings`` - runtime switches, provider enablement, per-operation
  routing/models/token limits/request limits, global limits, dated model prices and budget.
* ``GET  /usage?days=N`` - aggregated usage and ESTIMATED costs (no user or ticket identities).

API keys are never accepted or returned: the update schema has no field that could carry one.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import ensure_recent_admin_mfa, get_admin_user, get_db
from app.services.ai.admin_copilot.settings import (
    CONTROL_FEATURE_LABELS,
    CONTROL_FEATURES,
    LLM_CONTROL_FEATURES,
    PROVIDER_LABELS,
    PROVIDERS,
    AdminAISettingsUpdate,
    credential_configured,
    load_config,
    model_for,
    permissions_for,
    provider_statuses,
    save_config,
)
from app.services.ai.admin_copilot.usage import provider_health
from app.services.ai.control import DEPLOYMENT_SWITCHES, LEGACY_PROVIDER_SETTINGS, feature_state
from app.services.ai.control_usage import control_usage_report, today_counts
from app.api.v1.admin_support_ai import _audit_settings_change, _identity
from app.utils.api_response import success_response

logger = logging.getLogger(__name__)
router = APIRouter()

# Only these settings are changed from the AI Control Center (Copilot-specific settings stay on
# the AI Settings page; credentials are not settings at all).
CONTROL_FIELDS = frozenset({"master_enabled", "provider_enabled", "features", "global_limits", "budget", "pricing"})
CREDENTIALS_NOTE = (
    "API keys are read only from the server environment (OPENAI_API_KEY, ANTHROPIC_API_KEY, COHERE_API_KEY) "
    "or the deployment's secrets manager. They cannot be viewed or changed here."
)


def _forbidden() -> HTTPException:
    return HTTPException(status_code=403, detail={"code": "AI_SETTINGS_FORBIDDEN", "message": "You do not have permission for the AI Control Center."})


async def _access(db: AsyncSession, current_user: dict, *, configure: bool = False) -> tuple[dict, Any, dict]:
    admin = await _identity(db, current_user)
    config = await load_config(db)
    perms = permissions_for(admin, config)
    if not (perms["configure"] if configure else (perms["configure"] or perms["view_usage"])):
        raise _forbidden()
    return admin, config, perms


def _env():
    from app.services.ai.admin_copilot import settings as ai_settings

    return ai_settings._env()  # one source for environment reads (tests patch it)


def _routing(config: Any, feature: str, env: Any) -> dict[str, Any]:
    """Effective routing for display: explicit runtime routing, else the deployment default."""
    control = config.features[feature]
    if feature not in LLM_CONTROL_FEATURES:
        return {"uses_provider": False}
    if control.primary_provider:
        primary, source = control.primary_provider, "runtime"
        fallback = control.fallback_provider if control.fallback_enabled and control.fallback_provider else None
    else:
        source = "deployment"
        order = [p.strip().lower() for p in str(getattr(env, "ai_provider_order", "") or "").split(",") if p.strip()]
        legacy = str(getattr(env, LEGACY_PROVIDER_SETTINGS[feature], "") or "").lower()
        usable = [p for p in order if p in PROVIDERS and credential_configured(p, env) and config.provider_enabled.get(p, True)]
        primary = legacy if legacy in usable else (usable[0] if usable else None)
        fallback = next((p for p in usable if p != primary), None) if bool(getattr(env, "ai_fallback_enabled", True)) else None
    problems = []
    for role, name in (("Primary", primary), ("Fallback", fallback)):
        if not name:
            continue
        if not config.provider_enabled.get(name, True):
            problems.append(f"{role} provider {PROVIDER_LABELS[name]} is disabled.")
        elif not credential_configured(name, env):
            problems.append(f"{role} provider {name.upper()}_API_KEY is not configured on the server.")
    if not primary:
        problems.append("No usable AI provider for this operation.")
    model = lambda name: (control.models.get(name) or model_for(config, name, env)) if name else None  # noqa: E731
    return {
        "uses_provider": True, "source": source, "primary_provider": primary, "primary_model": model(primary),
        "fallback_provider": fallback, "fallback_model": model(fallback), "problems": problems,
    }


def _settings_payload(config: Any) -> dict[str, Any]:
    data = config.model_dump(mode="json")
    return {key: data[key] for key in sorted(CONTROL_FIELDS)}


@router.get("/overview")
async def overview(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    _, config, perms = await _access(db, current_user)
    env = _env()
    health = await provider_health(db)
    providers = provider_statuses(config, env)  # credential_configured booleans only, never key values
    for item in providers:
        item["health"] = health.get(item["provider"])
        item["used_by"] = []
    operations = []
    for key in CONTROL_FEATURES:
        state = feature_state(config, key, env)
        routing = _routing(config, key, env)
        for item in providers:
            if routing.get("primary_provider") == item["provider"] or routing.get("fallback_provider") == item["provider"]:
                item["used_by"].append(key)
        operations.append({
            "key": key, "label": CONTROL_FEATURE_LABELS[key], "uses_llm": key in LLM_CONTROL_FEATURES,
            "deployment_enabled": bool(getattr(env, DEPLOYMENT_SWITCHES[key], False)) if key in DEPLOYMENT_SWITCHES else None,
            "runtime_enabled": bool(config.features[key].enabled), "effective_enabled": state["enabled"], "reason": state["reason"],
            "routing": routing, "limits": config.features[key].model_dump(mode="json"),
        })
    copilot_state = feature_state(config, "admin_copilot", env)
    copilot_enabled = copilot_state["enabled"] and config.enabled and config.copilot_enabled
    operations.append({
        "key": "admin_copilot", "label": "Admin Support Copilot", "uses_llm": True,
        "deployment_enabled": bool(getattr(env, "admin_copilot_enabled", True)), "runtime_enabled": bool(config.enabled and config.copilot_enabled),
        "effective_enabled": copilot_enabled,
        "reason": copilot_state["reason"] or (None if copilot_enabled else "feature_disabled"),
        "routing": {"uses_provider": True, "source": "copilot_settings", "primary_provider": config.primary_provider or None,
                    "primary_model": model_for(config, config.primary_provider, env) if config.primary_provider else None,
                    "fallback_provider": (config.fallback_provider or None) if config.fallback_enabled else None,
                    "fallback_model": model_for(config, config.fallback_provider, env) if config.fallback_enabled and config.fallback_provider else None,
                    "problems": []},
        "limits": {"daily_global": config.limits.daily_global, "daily_per_admin": config.limits.daily_per_admin,
                   "per_minute_per_admin": config.limits.per_minute_per_admin},
        "settings_page": "/admin/ai-settings",
    })
    report = await control_usage_report(db, config, days=1)
    return success_response({
        "master_enabled": config.master_enabled,
        "operations": operations,
        "providers": providers,
        "global_limits": config.global_limits.model_dump(mode="json"),
        "today": await today_counts(db),
        "today_totals": report["totals"],
        "budget": report["budget"],
        "estimate_note": report["estimate_note"],
        "permissions": {"configure": perms["configure"], "view_usage": perms["configure"] or perms["view_usage"]},
        "credentials_note": CREDENTIALS_NOTE,
    })


@router.get("/settings")
async def get_settings(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    _, config, perms = await _access(db, current_user)
    return success_response({
        "settings": _settings_payload(config),
        "providers": [{"key": p, "label": PROVIDER_LABELS[p], "default_model": model_for(config, p, _env()),
                       "credential_configured": credential_configured(p, _env())} for p in PROVIDERS],
        "operations": [{"key": k, "label": CONTROL_FEATURE_LABELS[k], "uses_llm": k in LLM_CONTROL_FEATURES} for k in CONTROL_FEATURES],
        "can_edit": perms["configure"],
        "credentials_note": CREDENTIALS_NOTE,
    })


@router.put("/settings")
async def update_settings(payload: dict[str, Any], db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    admin, _, _ = await _access(db, current_user, configure=True)
    ensure_recent_admin_mfa(current_user)
    extra = sorted(set(payload) - CONTROL_FIELDS)
    if extra:
        raise HTTPException(status_code=422, detail={"code": "AI_SETTINGS_INVALID", "message": f"Not editable here: {', '.join(extra[:6])}"})
    try:
        update = AdminAISettingsUpdate.model_validate(payload)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e.get("loc", ())) for e in exc.errors()})[:6]
        msgs = "; ".join(str(e.get("msg", "")) for e in exc.errors()[:3])
        raise HTTPException(status_code=422, detail={"code": "AI_SETTINGS_INVALID", "message": f"Invalid settings: {', '.join(fields)}. {msgs}"[:500]})
    try:
        config = await save_config(db, update, admin["user_id"])
    except (ValueError, ValidationError) as exc:
        await db.rollback()
        if isinstance(exc, ValidationError):
            message = "; ".join(str(e.get("msg", "")) for e in exc.errors()[:3]) or "Invalid settings."
        else:
            message = str(exc)
        raise HTTPException(status_code=422, detail={"code": "AI_SETTINGS_INVALID", "message": message[:500]})
    fields = sorted(update.model_fields_set)
    logger.info("ai_control.settings_updated by=%s fields=%s", admin["user_id"], fields)
    await _audit_settings_change(db, admin["user_id"], [f"ai_control.{f}" for f in fields])
    return success_response({"settings": _settings_payload(config)}, "AI Control Center settings saved")


@router.get("/usage")
async def usage(days: int = Query(30, ge=1, le=366), db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    _, config, _ = await _access(db, current_user)
    return success_response(await control_usage_report(db, config, days=days))

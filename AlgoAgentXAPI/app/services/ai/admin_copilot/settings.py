"""Admin Copilot configuration: non-secret settings, permissions and provider status.

Secrets: provider API keys come ONLY from the backend environment (``settings.<name>_api_key``,
a ``SecretStr``). This module reports whether a key is configured (a boolean) and never returns,
logs or stores the key itself. The settings row holds provider/model choice, limits, pricing and
permissions only, and ``AdminAISettingsUpdate`` has no field that could carry a credential.

Permissions (there is a single ``admin`` role in this product):

* **Configuration managers** are listed by the deployment in ``ADMIN_AI_CONFIG_ADMINS`` (emails or
  user ids). Only they can change AI settings or permissions, and only from an admin session that
  completed MFA recently. An empty list means nobody can change configuration from the UI.
* **Copilot users**: every admin, or only listed admins (configurable). Managers always qualify.
* **Usage viewers** and **knowledge managers**: listed admins, plus managers.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.admin_copilot import AdminAISettings
from app.services.ai.providers import PROVIDER_REGISTRY

SETTINGS_ROW_ID = "global"
PROVIDERS: tuple[str, ...] = ("openai", "anthropic", "cohere")
PROVIDER_LABELS = {"openai": "OpenAI", "anthropic": "Anthropic Claude", "cohere": "Cohere"}

OPERATIONS: tuple[str, ...] = (
    "ticket_summary",
    "issue_analysis",
    "reply_generation",
    "next_steps",
    "ticket_classification",
    "sentiment_analysis",
    "translation",
)
OPERATION_LABELS = {
    "ticket_summary": "Ticket summary",
    "issue_analysis": "Issue analysis",
    "reply_generation": "Reply draft",
    "next_steps": "Next steps",
    "ticket_classification": "Classification",
    "sentiment_analysis": "Sentiment & urgency",
    "translation": "Translation",
}
# Operations whose output is shown to the customer (after the admin edits and sends it).
CUSTOMER_FACING_OPERATIONS = frozenset({"reply_generation", "translation"})

_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,119}$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelPrice(_Strict):
    """USD per one million tokens, entered by an admin from the provider's price list.

    AC-2: prices are dated. ``effective_date`` is the first UTC day the price applies to (None =
    applies to every date, the pre-AC-2 behaviour) and ``source`` records where the admin took it
    from. Several dated prices for one model use keys ``provider:model@YYYY-MM-DD``. The system
    never invents a price: a model without a configured price has no cost estimate.
    """

    input_per_1m: float = Field(ge=0, le=10_000)
    output_per_1m: float = Field(ge=0, le=10_000)
    effective_date: Optional[date] = None
    source: str = Field(default="", max_length=200)


class UsageLimits(_Strict):
    daily_global: int = Field(default=500, ge=0, le=1_000_000, description="All admins, per UTC day (0 = no requests)")
    daily_per_admin: int = Field(default=100, ge=0, le=100_000)
    daily_per_ticket: int = Field(default=30, ge=0, le=10_000)
    per_minute_per_admin: int = Field(default=10, ge=1, le=600)
    # Optional per-operation daily caps across all admins (missing/0 = only the limits above apply).
    operation_daily: dict[str, int] = Field(default_factory=dict)

    @field_validator("operation_daily")
    @classmethod
    def _ops(cls, value: dict[str, int]) -> dict[str, int]:
        for key, limit in value.items():
            if key not in OPERATIONS:
                raise ValueError(f"Unknown operation: {key}")
            if not isinstance(limit, int) or limit < 0 or limit > 1_000_000:
                raise ValueError(f"Invalid limit for {key}")
        return value


class CostControls(_Strict):
    daily_threshold_usd: float = Field(default=0, ge=0, le=1_000_000, description="0 = no alert")
    monthly_threshold_usd: float = Field(default=0, ge=0, le=10_000_000, description="0 = no alert")


# ---------------------------------------------------------------- AC-2: AI Control Center

# Customer-facing AI operations governed by the AI Control Center (the Admin Copilot keeps its own
# settings above). The AI Screener is keyword/sentiment based and makes NO LLM provider call, so
# provider routing, tokens and costs do not apply to it: only availability and request limits.
CONTROL_FEATURES: tuple[str, ...] = ("backtest_ai_analysis", "support_ai", "ai_screener")
CONTROL_FEATURE_LABELS = {
    "backtest_ai_analysis": "Backtest AI Analysis",
    "support_ai": "User Support AI",
    "ai_screener": "AI Screener",
}
LLM_CONTROL_FEATURES: tuple[str, ...] = ("backtest_ai_analysis", "support_ai")


class FeatureControl(_Strict):
    """Runtime routing and limits for one customer AI operation.

    Every optional field means "deployment default" when None (the environment settings that
    applied before AC-2), so an empty configuration changes nothing. Limits are request counts:
    0 blocks the operation, None means no extra cap. They apply ON TOP of the plan allowances.
    """

    enabled: bool = True
    primary_provider: str = ""
    fallback_provider: str = ""
    fallback_enabled: bool = False
    models: dict[str, str] = Field(default_factory=dict)
    max_input_tokens: Optional[int] = Field(default=None, ge=100, le=200_000)
    max_output_tokens: Optional[int] = Field(default=None, ge=16, le=16_000)
    max_context_tokens: Optional[int] = Field(default=None, ge=100, le=200_000)
    timeout_seconds: Optional[float] = Field(default=None, ge=5, le=120)
    max_retries: Optional[int] = Field(default=None, ge=0, le=3)
    daily_global: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    daily_per_user: Optional[int] = Field(default=None, ge=0, le=100_000)
    per_minute_per_user: Optional[int] = Field(default=None, ge=1, le=600)
    max_concurrent: Optional[int] = Field(default=None, ge=1, le=1_000)

    @field_validator("primary_provider", "fallback_provider")
    @classmethod
    def _provider(cls, value: str) -> str:
        value = (value or "").strip().lower()
        if value and value not in PROVIDERS:
            raise ValueError(f"Unknown provider: {value}")
        return value

    @field_validator("models")
    @classmethod
    def _models(cls, value: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for provider, model in value.items():
            if provider not in PROVIDERS:
                raise ValueError(f"Unknown provider: {provider}")
            model = (model or "").strip()
            if model and not _MODEL_RE.match(model):
                raise ValueError(f"Invalid model name for {provider}")
            if model:
                out[provider] = model
        return out

    @model_validator(mode="after")
    def _routing(self) -> "FeatureControl":
        if self.fallback_provider and self.fallback_provider == self.primary_provider:
            raise ValueError("Fallback provider must differ from the primary provider")
        if self.fallback_enabled and self.fallback_provider and not self.primary_provider:
            raise ValueError("Choose a primary provider before a fallback provider")
        if self.max_context_tokens and self.max_input_tokens and self.max_context_tokens > self.max_input_tokens:
            raise ValueError("Max context size cannot exceed max input tokens")
        return self


class GlobalAILimits(_Strict):
    """Caps across ALL LLM requests (customer features and the Admin Copilot). None = no cap."""

    daily_requests: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    max_concurrent: Optional[int] = Field(default=None, ge=1, le=10_000)


def _default_features() -> dict[str, FeatureControl]:
    return {key: FeatureControl() for key in CONTROL_FEATURES}


class Permissions(_Strict):
    copilot_users: Literal["all_admins", "listed"] = "all_admins"
    copilot_user_ids: list[str] = Field(default_factory=list, max_length=500)
    usage_viewer_ids: list[str] = Field(default_factory=list, max_length=500)
    knowledge_manager_ids: list[str] = Field(default_factory=list, max_length=500)
    # AS-4 (separate from editing: publishing makes content visible to AI and customers).
    kb_publisher_ids: list[str] = Field(default_factory=list, max_length=500)
    analytics_viewer_ids: list[str] = Field(default_factory=list, max_length=500)
    performance_viewer_ids: list[str] = Field(default_factory=list, max_length=500)
    ai_reviewer_ids: list[str] = Field(default_factory=list, max_length=500)

    @field_validator(
        "copilot_user_ids", "usage_viewer_ids", "knowledge_manager_ids",
        "kb_publisher_ids", "analytics_viewer_ids", "performance_viewer_ids", "ai_reviewer_ids",
    )
    @classmethod
    def _ids(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for item in value:
            text = str(item).strip().lower()
            if not re.fullmatch(r"[0-9a-f-]{32,36}", text):
                raise ValueError("Admin ids must be user UUIDs")
            if text not in out:
                out.append(text)
        return out


class AdminAIConfig(_Strict):
    """Effective, validated, NON-SECRET configuration."""

    enabled: bool = True
    copilot_enabled: bool = True
    primary_provider: str = ""
    fallback_provider: str = ""
    fallback_enabled: bool = True
    models: dict[str, str] = Field(default_factory=dict)
    max_input_tokens: int = Field(default=6000, ge=500, le=50_000)
    max_output_tokens: int = Field(default=900, ge=100, le=4000)
    max_context_messages: int = Field(default=20, ge=2, le=100)
    request_timeout_seconds: float = Field(default=30, ge=5, le=120)
    operations: dict[str, bool] = Field(default_factory=lambda: {op: True for op in OPERATIONS})
    limits: UsageLimits = Field(default_factory=UsageLimits)
    pricing: dict[str, ModelPrice] = Field(default_factory=dict)
    costs: CostControls = Field(default_factory=CostControls)
    permissions: Permissions = Field(default_factory=Permissions)
    # AC-2 AI Control Center. ``master_enabled`` is the emergency switch for ALL AI requests
    # (customer features and Copilot); it blocks new requests and never deletes history.
    master_enabled: bool = True
    provider_enabled: dict[str, bool] = Field(default_factory=lambda: {p: True for p in PROVIDERS})
    features: dict[str, FeatureControl] = Field(default_factory=_default_features)
    global_limits: GlobalAILimits = Field(default_factory=GlobalAILimits)
    # Estimated spend warnings for all AI (customer + Copilot); 0 = no warning.
    budget: CostControls = Field(default_factory=CostControls)

    @field_validator("provider_enabled")
    @classmethod
    def _provider_enabled(cls, value: dict[str, bool]) -> dict[str, bool]:
        unknown = [key for key in value if key not in PROVIDERS]
        if unknown:
            raise ValueError(f"Unknown provider: {unknown[0]}")
        return {p: bool(value.get(p, True)) for p in PROVIDERS}

    @field_validator("features")
    @classmethod
    def _features(cls, value: dict[str, FeatureControl]) -> dict[str, FeatureControl]:
        unknown = [key for key in value if key not in CONTROL_FEATURES]
        if unknown:
            raise ValueError(f"Unknown AI operation: {unknown[0]}")
        out = {key: value.get(key) or FeatureControl() for key in CONTROL_FEATURES}
        screener = out["ai_screener"]
        if screener.primary_provider or screener.fallback_provider or screener.models or screener.max_input_tokens \
                or screener.max_output_tokens or screener.max_context_tokens or screener.timeout_seconds or screener.max_retries is not None:
            raise ValueError("The AI Screener does not call an AI provider: only availability and request limits apply")
        return out

    @field_validator("primary_provider", "fallback_provider")
    @classmethod
    def _provider(cls, value: str) -> str:
        value = (value or "").strip().lower()
        if value and value not in PROVIDERS:
            raise ValueError(f"Unknown provider: {value}")
        return value

    @field_validator("models")
    @classmethod
    def _models(cls, value: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for provider, model in value.items():
            if provider not in PROVIDERS:
                raise ValueError(f"Unknown provider: {provider}")
            model = (model or "").strip()
            if model and not _MODEL_RE.match(model):
                raise ValueError(f"Invalid model name for {provider}")
            out[provider] = model
        return out

    @field_validator("operations")
    @classmethod
    def _operations(cls, value: dict[str, bool]) -> dict[str, bool]:
        unknown = [key for key in value if key not in OPERATIONS]
        if unknown:
            raise ValueError(f"Unknown operation: {unknown[0]}")
        return {op: bool(value.get(op, True)) for op in OPERATIONS}

    @field_validator("pricing")
    @classmethod
    def _pricing(cls, value: dict[str, ModelPrice]) -> dict[str, ModelPrice]:
        out: dict[str, ModelPrice] = {}
        for key, price in value.items():
            provider, model, dated = parse_price_key(key)
            if provider not in PROVIDERS or not model or not _MODEL_RE.match(model):
                raise ValueError("Pricing keys must look like 'provider:model' or 'provider:model@YYYY-MM-DD'")
            if dated is not None:
                if price.effective_date is not None and price.effective_date != dated:
                    raise ValueError(f"Effective date of {key} does not match its key")
                price = price.model_copy(update={"effective_date": dated})
            out[key] = price
        if len(out) > 100:
            raise ValueError("Too many pricing entries")
        return out

    @model_validator(mode="after")
    def _distinct(self) -> "AdminAIConfig":
        if self.fallback_provider and self.fallback_provider == self.primary_provider:
            raise ValueError("Fallback provider must differ from the primary provider")
        return self


_PRICE_DATE_RE = re.compile(r"^(.*)@(\d{4}-\d{2}-\d{2})$")


def parse_price_key(key: str) -> tuple[str, str, Optional[date]]:
    """``provider:model[@YYYY-MM-DD]`` -> (provider, model, date or None)."""
    provider, _, model = str(key).partition(":")
    match = _PRICE_DATE_RE.match(model)
    if match:
        try:
            return provider, match.group(1), date.fromisoformat(match.group(2))
        except ValueError:
            return provider, "", None
    return provider, model, None


def price_for(config: "AdminAIConfig", provider: str, model: str, on: Optional[date] = None) -> Optional[tuple[str, ModelPrice]]:
    """Configured price for a model on a UTC day: the latest dated price whose effective date is
    on or before ``on``, else an undated price. None when no admin-entered price applies."""
    on = on or datetime.now(timezone.utc).date()
    undated: Optional[tuple[str, ModelPrice]] = None
    best: Optional[tuple[str, ModelPrice]] = None
    for key, price in (config.pricing or {}).items():
        p, m, _ = parse_price_key(key)
        if p != provider or m != model:
            continue
        effective = price.effective_date
        if effective is None:
            undated = (key, price)
        elif effective <= on and (best is None or effective > best[1].effective_date):
            best = (key, price)
    return best or undated


class AdminAISettingsUpdate(BaseModel):
    """Partial update. Only fields that were sent are changed. Contains no credential fields."""

    model_config = ConfigDict(extra="forbid")

    enabled: Optional[bool] = None
    copilot_enabled: Optional[bool] = None
    primary_provider: Optional[str] = None
    fallback_provider: Optional[str] = None
    fallback_enabled: Optional[bool] = None
    models: Optional[dict[str, str]] = None
    max_input_tokens: Optional[int] = None
    max_output_tokens: Optional[int] = None
    max_context_messages: Optional[int] = None
    request_timeout_seconds: Optional[float] = None
    operations: Optional[dict[str, bool]] = None
    limits: Optional[UsageLimits] = None
    pricing: Optional[dict[str, ModelPrice]] = None
    costs: Optional[CostControls] = None
    permissions: Optional[Permissions] = None
    master_enabled: Optional[bool] = None
    provider_enabled: Optional[dict[str, bool]] = None
    features: Optional[dict[str, FeatureControl]] = None
    global_limits: Optional[GlobalAILimits] = None
    budget: Optional[CostControls] = None


# Fields whose change must leave an enabled Copilot runnable (validate_for_enable). Emergency
# controls (master switch, provider enablement) are never blocked: they may make the Copilot
# unavailable, which its status/problems then report.
COPILOT_RUNTIME_FIELDS = frozenset({"enabled", "copilot_enabled", "primary_provider", "fallback_provider", "fallback_enabled", "models"})


# ---------------------------------------------------------------- environment / provider status

def _env():
    from app.core.config import settings

    return settings


def credential_configured(provider: str, env: Any = None) -> bool:
    """True when a non-empty API key is present in the environment. The key is never returned."""
    env = env or _env()
    value = getattr(env, f"{provider}_api_key", None)
    getter = getattr(value, "get_secret_value", None)
    secret = getter() if callable(getter) else (value or "")
    return bool(str(secret or "").strip())


def env_default_model(provider: str, env: Any = None) -> str:
    env = env or _env()
    return str(getattr(env, f"{provider}_model", "") or "")


def default_config(env: Any = None) -> AdminAIConfig:
    env = env or _env()
    order = [p.strip().lower() for p in str(getattr(env, "ai_provider_order", "") or "").split(",") if p.strip()]
    primary = next((p for p in order if p in PROVIDERS and credential_configured(p, env)), "")
    return AdminAIConfig(
        primary_provider=primary,
        models={p: env_default_model(p, env) for p in PROVIDERS},
        request_timeout_seconds=float(min(max(float(getattr(env, "ai_provider_timeout_seconds", 30) or 30), 5), 120)),
    )


def model_for(config: AdminAIConfig, provider: str, env: Any = None) -> str:
    return (config.models.get(provider) or env_default_model(provider, env)).strip()


def provider_statuses(config: AdminAIConfig, env: Any = None) -> list[dict[str, Any]]:
    """Per-provider status for the settings UI. Never includes the API key or its length."""
    env = env or _env()
    rows = []
    for name in PROVIDERS:
        configured = credential_configured(name, env)
        model = model_for(config, name, env)
        rows.append(
            {
                "provider": name,
                "label": PROVIDER_LABELS[name],
                "credential_configured": configured,
                "credential_env_var": f"{name.upper()}_API_KEY",
                "model": model,
                "default_model": env_default_model(name, env),
                "adapter_available": name in PROVIDER_REGISTRY,
                "enabled": bool(config.provider_enabled.get(name, True)),
                "ready": bool(configured and model and name in PROVIDER_REGISTRY and config.provider_enabled.get(name, True)),
                "role": "primary" if name == config.primary_provider else ("fallback" if name == config.fallback_provider else None),
            }
        )
    return rows


def validate_for_enable(config: AdminAIConfig, env: Any = None) -> list[str]:
    """Problems that must be fixed before the Copilot can run (empty list = ready)."""
    env = env or _env()
    problems: list[str] = []
    if not config.primary_provider:
        problems.append("Choose a primary provider.")
    elif not config.provider_enabled.get(config.primary_provider, True):
        problems.append(f"{PROVIDER_LABELS[config.primary_provider]} is disabled in the AI Control Center.")
    else:
        if not credential_configured(config.primary_provider, env):
            problems.append(f"{config.primary_provider.upper()}_API_KEY is not configured on the server.")
        if not model_for(config, config.primary_provider, env):
            problems.append(f"Set a model for {PROVIDER_LABELS[config.primary_provider]}.")
    if config.fallback_enabled and config.fallback_provider:
        if not credential_configured(config.fallback_provider, env):
            problems.append(f"Fallback {config.fallback_provider.upper()}_API_KEY is not configured on the server.")
        if not model_for(config, config.fallback_provider, env):
            problems.append(f"Set a model for fallback {PROVIDER_LABELS[config.fallback_provider]}.")
    return problems


# ---------------------------------------------------------------- persistence

_INTERNAL_KEYS = ("_alerts",)


async def _row(db: AsyncSession) -> Optional[AdminAISettings]:
    return (await db.execute(select(AdminAISettings).where(AdminAISettings.id == SETTINGS_ROW_ID))).scalar_one_or_none()


def _merge(base: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in (stored or {}).items():
        if key in _INTERNAL_KEYS or key not in AdminAIConfig.model_fields:
            continue
        if key == "features" and isinstance(value, dict):
            merged[key] = {**merged[key], **{k: {**(merged[key].get(k) or {}), **(v or {})} for k, v in value.items() if isinstance(v, dict)}}
        elif isinstance(value, dict) and isinstance(merged.get(key), dict) and key in (
            "models", "operations", "limits", "costs", "permissions", "provider_enabled", "global_limits", "budget",
        ):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


async def load_config(db: AsyncSession, env: Any = None) -> AdminAIConfig:
    """Effective config: environment defaults overlaid with the stored admin settings.

    A stored row that no longer validates (e.g. after a code change) falls back to defaults for
    the whole config rather than running with a half-valid one.
    """
    base = default_config(env)
    try:
        row = await _row(db)
    except Exception:
        return base
    return _from_row(base, row)


async def load_config_safe(db: AsyncSession, env: Any = None) -> AdminAIConfig:
    """``load_config`` inside a SAVEPOINT, for request paths that must not lose their transaction
    when the settings table is unavailable (it then returns the environment defaults)."""
    base = default_config(env)
    try:
        async with db.begin_nested():
            row = await _row(db)
    except Exception:
        return base
    return _from_row(base, row)


def _from_row(base: AdminAIConfig, row: Optional[AdminAISettings]) -> AdminAIConfig:
    if row is None:
        return base
    try:
        return AdminAIConfig.model_validate(_merge(base.model_dump(), dict(row.data or {})))
    except Exception:
        return base


async def load_alert_state(db: AsyncSession) -> dict[str, Any]:
    row = await _row(db)
    return dict((row.data or {}).get("_alerts") or {}) if row is not None else {}


async def save_config(db: AsyncSession, update: AdminAISettingsUpdate, updated_by: Any, env: Any = None) -> AdminAIConfig:
    """Validate and persist a partial update. Raises ``ValueError`` with a safe message."""
    current = await load_config(db, env)
    changes = update.model_dump(exclude_unset=True)
    merged = current.model_dump()
    for key, value in changes.items():
        if value is None:
            continue
        if key == "features":  # partial per-operation update; an explicit null resets a field to default
            merged[key] = {**merged[key], **{k: {**merged[key].get(k, {}), **v} for k, v in value.items()}}
        else:
            merged[key] = {**merged[key], **value} if key in ("models", "operations", "provider_enabled") else value
    config = AdminAIConfig.model_validate(merged)
    if config.enabled and config.copilot_enabled and COPILOT_RUNTIME_FIELDS & set(changes):
        problems = validate_for_enable(config, env)
        if problems:
            raise ValueError(" ".join(problems))
    row = await _row(db)
    data = config.model_dump(mode="json")
    if row is None:
        row = AdminAISettings(id=SETTINGS_ROW_ID, data=data)
        db.add(row)
    else:
        data["_alerts"] = (row.data or {}).get("_alerts") or {}
        row.data = data
    row.updated_by_id = _as_uuid(updated_by)
    row.updated_at = datetime.now(timezone.utc)
    await db.commit()
    return config


async def save_alert_state(db: AsyncSession, alerts: dict[str, Any], env: Any = None) -> None:
    row = await _row(db)
    if row is None:
        row = AdminAISettings(id=SETTINGS_ROW_ID, data={**default_config(env).model_dump(mode="json"), "_alerts": alerts})
        db.add(row)
    else:
        row.data = {**(row.data or {}), "_alerts": alerts}
    await db.commit()


def _as_uuid(value: Any):
    import uuid

    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except Exception:
        return None


# ---------------------------------------------------------------- permissions

def config_manager_refs(env: Any = None) -> set[str]:
    env = env or _env()
    return {item.strip().lower() for item in str(getattr(env, "admin_ai_config_admins", "") or "").split(",") if item.strip()}


def is_config_manager(admin: dict, env: Any = None) -> bool:
    refs = config_manager_refs(env)
    if not refs:
        return False
    uid = str(admin.get("user_id") or "").lower()
    email = str(admin.get("email") or "").lower()
    return bool((uid and uid in refs) or (email and email in refs))


def permissions_for(admin: dict, config: AdminAIConfig, env: Any = None) -> dict[str, bool]:
    manager = is_config_manager(admin, env)
    uid = str(admin.get("user_id") or "").lower()
    perms = config.permissions
    return {
        "use_copilot": manager or perms.copilot_users == "all_admins" or uid in perms.copilot_user_ids,
        "configure": manager,
        "view_usage": manager or uid in perms.usage_viewer_ids,
        "manage_knowledge": manager or uid in perms.knowledge_manager_ids,
        # AS-4. Configuration managers (ADMIN_AI_CONFIG_ADMINS) hold every permission.
        "publish_knowledge": manager or uid in perms.kb_publisher_ids,
        "view_analytics": manager or uid in perms.analytics_viewer_ids or uid in perms.performance_viewer_ids,
        "view_performance": manager or uid in perms.performance_viewer_ids,
        "review_ai_quality": manager or uid in perms.ai_reviewer_ids,
    }

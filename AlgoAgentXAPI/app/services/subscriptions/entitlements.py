"""Centralized plan entitlements (single source of truth for plan limits and plan features).

Layering (every layer must pass; none can override another):

1. Global feature mode            -> app.services.feature_access (admin, platform-wide)
2. Individual user allow / block  -> app.services.feature_access (admin, per user)
3. Plan entitlement               -> THIS MODULE (active subscription's plan, else FREE)
4. Operational safety / approvals -> live safety, approvals, risk, kill switch (unchanged)

Plan values come from ``plans.features`` (editable in Admin Pricing Master). Any key missing
from a stored plan falls back to the code-level default for that plan code below, so existing
plan rows keep working without a data backfill. An inactive/expired/cancelled subscription
resolves to the FREE plan's entitlements; wallet credits are never touched here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...db.models import Plan, UserSubscription

PLAN_FREE = "FREE"
PLAN_BASIC = "BASIC"
PLAN_PRO = "PRO"
PLAN_PREMIUM = "PREMIUM"
PLAN_ULTIMATE = "ULTIMATE"

# Display / upgrade order. Unknown (admin-created) codes rank after FREE.
PLAN_ORDER: tuple[str, ...] = (PLAN_FREE, PLAN_BASIC, PLAN_PRO, PLAN_PREMIUM, PLAN_ULTIMATE)

ENT_BROKERS = "brokers_access"
ENT_ALERTS = "alerts_access"
ENT_LIVE_TRADING = "live_trading_access"
ENT_STRATEGY_REQUESTS = "strategy_requests_access"
ENT_FUNDED_BACKTESTS = "funded_backtest_access"

# feature_access keys -> plan entitlement flag. ``None`` = the feature matrix applies no plan
# check of its own: the feature is either on every plan, or its plan rules (and richer error
# messages) are enforced inside its endpoint/service, e.g. AI Screener modes and daily runs,
# Backtest AI / Support AI allowances in the AI gateway, strategy count limits.
FEATURE_TO_ENTITLEMENT: dict[str, Optional[str]] = {
    "brokers": ENT_BROKERS,
    "alerts": ENT_ALERTS,
    "live_trading": ENT_LIVE_TRADING,
    "funded_backtesting": ENT_FUNDED_BACKTESTS,
    "backtest_ai_analysis": "backtest_ai_analysis_access",
    "support_ai": "support_ai_access",
    "backtesting": None,
    "ai_screener": None,
    "strategy_builder": None,
    "strategy_publishing": None,
    # AC-3: exports (Excel/PDF/CSV) follow the plan's export_results flag. Report VIEWING is not
    # gated by this, so saved reports stay viewable after a subscription ends.
    "advanced_exports": "export_results",
    "community_strategies": None,
}

REPORT_LEVELS: tuple[str, ...] = ("basic", "standard", "advanced")

INT_KEYS: tuple[str, ...] = (
    "daily_backtests",
    "daily_ai_screener_runs",
    "max_date_range_days",
    "max_custom_strategies",
    "monthly_strategy_requests",
    "max_broker_connections",
    "max_active_alerts",
    "max_concurrent_backtests",
    "support_ai_daily_messages",
    "monthly_support_ai_messages",
    "monthly_backtest_ai_analyses",
    # AC-3 funded-backtest limits. 0 = no funded-specific limit (pre-AC-3 behaviour).
    "daily_funded_backtests",
    "max_concurrent_funded_backtests",
    "max_funded_date_range_days",
)
FUNDED_LIMIT_KEYS: tuple[str, ...] = ("daily_funded_backtests", "max_concurrent_funded_backtests", "max_funded_date_range_days")
# Support entitlements reuse the existing Support Tickets system (no response-time promises).
SUPPORT_LEVELS: tuple[str, ...] = ("standard", "priority", "dedicated")
BOOL_KEYS: tuple[str, ...] = (
    ENT_BROKERS,
    ENT_ALERTS,
    ENT_LIVE_TRADING,
    ENT_STRATEGY_REQUESTS,
    "export_results",
    "advanced_strategies",
    "ai_screener_access",
    "priority_support",
    "dedicated_account_manager",
    "support_ai_access",
    "backtest_ai_analysis_access",
    ENT_FUNDED_BACKTESTS,
)
# Legacy feature-key aliases still read by older modules.
LEGACY_ALIASES: dict[str, str] = {
    "backtests_per_day": "daily_backtests",
    "ai_runs_per_day": "daily_ai_screener_runs",
}
# Integer limits where a stored 0 historically meant "not configured" (the old Admin Pricing
# form wrote 0 for untouched fields). Treat <= 0 as "use the plan default" for these only.
ZERO_MEANS_DEFAULT: frozenset[str] = frozenset({"daily_backtests", "max_date_range_days", "max_custom_strategies", "max_concurrent_backtests"})

PLAN_DEFAULTS: dict[str, dict[str, Any]] = {
    PLAN_FREE: {
        "max_broker_connections": 0,
        "max_active_alerts": 0,
        "max_concurrent_backtests": 1,
        "support_level": "standard",
        "daily_backtests": 5,
        "daily_ai_screener_runs": 3,
        "max_date_range_days": 30,
        "max_custom_strategies": 3,
        "monthly_strategy_requests": 0,
        ENT_STRATEGY_REQUESTS: False,
        ENT_BROKERS: False,
        ENT_ALERTS: False,
        ENT_LIVE_TRADING: False,
        "report_level": "basic",
        "export_results": False,
        "advanced_strategies": False,
        "ai_screener_access": False,
        "priority_support": False,
        "dedicated_account_manager": False,
        "support_ai_access": True,
        "support_ai_daily_messages": 10,
        # Monthly cap on top of the daily cap; 30 x daily, so it never binds before the daily cap
        # for existing users until an admin lowers it in Pricing Master.
        "monthly_support_ai_messages": 300,
        # Funded backtesting was available on every plan before AC-1.
        ENT_FUNDED_BACKTESTS: True,
        "backtest_ai_analysis_access": False,
        "monthly_backtest_ai_analyses": 0,
        "max_parallel_jobs": 1,
    },
    PLAN_BASIC: {
        "max_broker_connections": 1,
        "max_active_alerts": 5,
        "max_concurrent_backtests": 1,
        "support_level": "standard",
        "daily_backtests": 10,
        "daily_ai_screener_runs": 5,
        "max_date_range_days": 90,
        "max_custom_strategies": 10,
        "monthly_strategy_requests": 2,
        ENT_STRATEGY_REQUESTS: True,
        ENT_BROKERS: True,
        ENT_ALERTS: True,
        ENT_LIVE_TRADING: False,
        "report_level": "standard",
        "export_results": False,
        "advanced_strategies": False,
        "ai_screener_access": False,
        "priority_support": False,
        "dedicated_account_manager": False,
        "support_ai_access": True,
        "support_ai_daily_messages": 30,
        # Monthly cap on top of the daily cap; 30 x daily, so it never binds before the daily cap
        # for existing users until an admin lowers it in Pricing Master.
        "monthly_support_ai_messages": 900,
        # Funded backtesting was available on every plan before AC-1.
        ENT_FUNDED_BACKTESTS: True,
        "backtest_ai_analysis_access": True,
        "monthly_backtest_ai_analyses": 3,
        "max_parallel_jobs": 1,
    },
    PLAN_PRO: {
        "max_broker_connections": 3,
        "max_active_alerts": 15,
        "max_concurrent_backtests": 2,
        "support_level": "standard",
        "daily_backtests": 50,
        "daily_ai_screener_runs": 20,
        "max_date_range_days": 180,
        "max_custom_strategies": 50,
        "monthly_strategy_requests": 5,
        ENT_STRATEGY_REQUESTS: True,
        ENT_BROKERS: True,
        ENT_ALERTS: True,
        ENT_LIVE_TRADING: True,
        "report_level": "advanced",
        "export_results": True,
        "advanced_strategies": True,
        "ai_screener_access": True,
        "priority_support": False,
        "dedicated_account_manager": False,
        "support_ai_access": True,
        "support_ai_daily_messages": 60,
        # Monthly cap on top of the daily cap; 30 x daily, so it never binds before the daily cap
        # for existing users until an admin lowers it in Pricing Master.
        "monthly_support_ai_messages": 1800,
        # Funded backtesting was available on every plan before AC-1.
        ENT_FUNDED_BACKTESTS: True,
        "backtest_ai_analysis_access": True,
        "monthly_backtest_ai_analyses": 15,
        "max_parallel_jobs": 3,
    },
    PLAN_PREMIUM: {
        "max_broker_connections": 5,
        "max_active_alerts": 50,
        "max_concurrent_backtests": 3,
        "support_level": "priority",
        "daily_backtests": 200,
        "daily_ai_screener_runs": 100,
        "max_date_range_days": 365,
        "max_custom_strategies": 100,
        "monthly_strategy_requests": 10,
        ENT_STRATEGY_REQUESTS: True,
        ENT_BROKERS: True,
        ENT_ALERTS: True,
        ENT_LIVE_TRADING: True,
        "report_level": "advanced",
        "export_results": True,
        "advanced_strategies": True,
        "ai_screener_access": True,
        "priority_support": True,
        "dedicated_account_manager": False,
        "support_ai_access": True,
        "support_ai_daily_messages": 150,
        # Monthly cap on top of the daily cap; 30 x daily, so it never binds before the daily cap
        # for existing users until an admin lowers it in Pricing Master.
        "monthly_support_ai_messages": 4500,
        # Funded backtesting was available on every plan before AC-1.
        ENT_FUNDED_BACKTESTS: True,
        "backtest_ai_analysis_access": True,
        "monthly_backtest_ai_analyses": 40,
        "max_parallel_jobs": 5,
    },
    PLAN_ULTIMATE: {
        "max_broker_connections": 10,
        "max_active_alerts": 200,
        "max_concurrent_backtests": 5,
        "support_level": "dedicated",
        "daily_backtests": 500,
        "daily_ai_screener_runs": 300,
        "max_date_range_days": 730,
        "max_custom_strategies": 200,
        "monthly_strategy_requests": 20,
        ENT_STRATEGY_REQUESTS: True,
        ENT_BROKERS: True,
        ENT_ALERTS: True,
        ENT_LIVE_TRADING: True,
        "report_level": "advanced",
        "export_results": True,
        "advanced_strategies": True,
        "ai_screener_access": True,
        "priority_support": True,
        "dedicated_account_manager": True,
        "support_ai_access": True,
        "support_ai_daily_messages": 300,
        # Monthly cap on top of the daily cap; 30 x daily, so it never binds before the daily cap
        # for existing users until an admin lowers it in Pricing Master.
        "monthly_support_ai_messages": 9000,
        # Funded backtesting was available on every plan before AC-1.
        ENT_FUNDED_BACKTESTS: True,
        "backtest_ai_analysis_access": True,
        "monthly_backtest_ai_analyses": 100,
        "max_parallel_jobs": 10,
    },
}

# Admin-created plan codes that are not in PLAN_DEFAULTS inherit the most restrictive defaults.
UNKNOWN_PLAN_DEFAULTS = PLAN_DEFAULTS[PLAN_FREE]

ACTIVE_STATUSES = ("ACTIVE", "TRIAL", "TRIALING")


def normalize_code(value: Any) -> str:
    return str(value or "").strip().upper()


def plan_rank(code: Any) -> int:
    code = normalize_code(code)
    return PLAN_ORDER.index(code) if code in PLAN_ORDER else 0


def _to_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None if value is None else int(value)
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _to_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return value > 0
    raw = str(value).strip().lower()
    if raw in {"1", "true", "yes", "on", "enabled", "included"}:
        return True
    if raw in {"0", "false", "no", "off", "disabled", "not_included"}:
        return False
    return None


def resolve_plan_features(plan_code: Any, stored: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Merge a plan's stored ``features`` JSON over the code-level defaults for that plan code.

    Returns the canonical entitlement dict plus legacy aliases, and keeps any extra stored keys
    (e.g. ``summary``) untouched.
    """
    code = normalize_code(plan_code)
    defaults = dict(PLAN_DEFAULTS.get(code, UNKNOWN_PLAN_DEFAULTS))
    source = dict(stored or {})
    for legacy, canonical in LEGACY_ALIASES.items():
        if canonical not in source and legacy in source:
            source[canonical] = source[legacy]

    result: dict[str, Any] = {**source}
    for key in INT_KEYS:
        value = _to_int(source.get(key))
        if value is None or value < 0 or (value == 0 and key in ZERO_MEANS_DEFAULT):
            value = int(defaults.get(key, 0))
        result[key] = value
    for key in BOOL_KEYS:
        value = _to_bool(source.get(key))
        result[key] = bool(defaults.get(key, False)) if value is None else value
    level = str(source.get("report_level") or "").strip().lower()
    result["report_level"] = level if level in REPORT_LEVELS else defaults.get("report_level", "basic")
    support = str(source.get("support_level") or "").strip().lower()
    if support not in SUPPORT_LEVELS:
        support = (
            "dedicated" if result["dedicated_account_manager"]
            else "priority" if result["priority_support"]
            else defaults.get("support_level", "standard")
        )
    result["support_level"] = support
    result["priority_support"] = support in {"priority", "dedicated"}
    result["dedicated_account_manager"] = support == "dedicated"
    parallel = _to_int(source.get("max_parallel_jobs"))
    result["max_parallel_jobs"] = parallel if parallel and parallel > 0 else int(defaults.get("max_parallel_jobs", 1))
    # Feature flags and count limits stay consistent: no access means a limit of 0.
    if not result[ENT_BROKERS]:
        result["max_broker_connections"] = 0
    if not result[ENT_ALERTS]:
        result["max_active_alerts"] = 0
    # A strategy request quota of 0 means the plan does not include strategy requests.
    if result["monthly_strategy_requests"] <= 0:
        result[ENT_STRATEGY_REQUESTS] = False
    if not result["support_ai_access"]:
        result["support_ai_daily_messages"] = 0
        result["monthly_support_ai_messages"] = 0
    # AI features are controlled independently: no access means a monthly allowance of 0.
    if not result["backtest_ai_analysis_access"]:
        result["monthly_backtest_ai_analyses"] = 0
    for legacy, canonical in LEGACY_ALIASES.items():
        result[legacy] = result[canonical]
    result["summary"] = str(source.get("summary") or "").strip()
    return result


@dataclass
class PlanEntitlements:
    plan_code: str
    billing_period: str
    plan_id: Optional[str]
    subscription_id: Optional[str]
    subscription_active: bool
    subscription_status: str
    end_at: Optional[datetime]
    features: dict[str, Any] = field(default_factory=dict)

    @property
    def is_paid(self) -> bool:
        return self.subscription_active and self.plan_code != PLAN_FREE

    def allows(self, entitlement_key: str) -> bool:
        return bool(self.features.get(entitlement_key))

    def limit(self, key: str) -> int:
        return int(self.features.get(key) or 0)

    def as_dict(self) -> dict[str, Any]:
        return {
            "plan_code": self.plan_code,
            "billing_period": self.billing_period,
            "plan_id": self.plan_id,
            "subscription_id": self.subscription_id,
            "subscription_active": self.subscription_active,
            "subscription_status": self.subscription_status,
            "end_at": self.end_at.isoformat() if self.end_at else None,
            "is_paid": self.is_paid,
            "features": self.features,
        }


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _free_plan(db: AsyncSession) -> Optional[Plan]:
    return (
        await db.execute(
            select(Plan)
            .where(func.upper(Plan.code) == PLAN_FREE)
            .order_by(Plan.is_active.desc(), Plan.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def get_active_subscription_with_plan(db: AsyncSession, user_id: Any) -> tuple[Optional[UserSubscription], Optional[Plan]]:
    """Currently valid subscription (server-side expiry check: status + end_at), read-only."""
    now = _now()
    row = (
        await db.execute(
            select(UserSubscription, Plan)
            .outerjoin(Plan, Plan.id == UserSubscription.plan_id)
            .where(cast(UserSubscription.user_id, String) == str(user_id))
            .where(func.upper(UserSubscription.status).in_(ACTIVE_STATUSES))
            .where(UserSubscription.end_at > now)
            .order_by(UserSubscription.end_at.desc(), UserSubscription.created_at.desc())
        )
    ).all()
    if not row:
        return None, None
    # Several valid rows (legacy data): the highest-ranked plan wins, so nobody is downgraded.
    best = max(
        row,
        key=lambda r: plan_rank(getattr(r[0], "plan_code_snapshot", None) or getattr(r[1], "code", None)),
    )
    return best[0], best[1]


async def get_user_entitlements(db: AsyncSession, user_id: Any) -> PlanEntitlements:
    """Effective plan entitlements for a user. Read-only (never writes, never commits)."""
    sub, plan = await get_active_subscription_with_plan(db, user_id)
    if sub is not None:
        code = normalize_code(getattr(sub, "plan_code_snapshot", None) or getattr(plan, "code", None) or PLAN_FREE)
        period = normalize_code(getattr(sub, "billing_period_snapshot", None) or getattr(plan, "billing_period", None) or "NONE")
        stored = getattr(plan, "features", None) or {}
        return PlanEntitlements(
            plan_code=code,
            billing_period=period,
            plan_id=str(plan.id) if plan is not None else None,
            subscription_id=str(sub.id),
            subscription_active=True,
            subscription_status=normalize_code(sub.status) or "ACTIVE",
            end_at=sub.end_at,
            features=resolve_plan_features(code, stored),
        )
    free = await _free_plan(db)
    return PlanEntitlements(
        plan_code=PLAN_FREE,
        billing_period="NONE",
        plan_id=str(free.id) if free is not None else None,
        subscription_id=None,
        subscription_active=False,
        subscription_status="NONE",
        end_at=None,
        features=resolve_plan_features(PLAN_FREE, getattr(free, "features", None) or {}),
    )


async def minimum_plan_for(db: AsyncSession, entitlement_key: str) -> str:
    """Lowest active plan code that includes ``entitlement_key`` (used for upgrade messaging)."""
    try:
        rows = (await db.execute(select(Plan.code, Plan.features).where(Plan.is_active.is_(True)))).all()
    except Exception:
        rows = []
    candidates = sorted(
        {normalize_code(code) for code, features in rows if resolve_plan_features(code, features or {}).get(entitlement_key)},
        key=plan_rank,
    )
    if candidates:
        return candidates[0]
    for code in PLAN_ORDER:
        if PLAN_DEFAULTS[code].get(entitlement_key):
            return code
    return PLAN_PRO


async def plan_allowances(db: AsyncSession, access_key: str, limit_key: str) -> list[dict[str, Any]]:
    """Per-plan access + limit for one feature, from Admin Pricing Master (defaults when no row).

    One entry per standard plan code in upgrade order. When a code has several active rows
    (monthly / yearly), the most generous configuration is shown.
    """
    try:
        rows = (await db.execute(select(Plan.code, Plan.features).where(Plan.is_active.is_(True)))).all()
    except Exception:
        rows = []
    configured: dict[str, dict[str, Any]] = {}
    for code, features in rows:
        code = normalize_code(code)
        if code not in PLAN_ORDER:
            continue
        resolved = resolve_plan_features(code, features or {})
        entry = {"access": bool(resolved.get(access_key)), "limit": int(resolved.get(limit_key) or 0)}
        best = configured.get(code)
        if best is None or (entry["access"], entry["limit"]) > (best["access"], best["limit"]):
            configured[code] = entry
    out = []
    for code in PLAN_ORDER:
        entry = configured.get(code)
        if entry is None:
            defaults = resolve_plan_features(code, {})
            entry = {"access": bool(defaults.get(access_key)), "limit": int(defaults.get(limit_key) or 0)}
        out.append({"plan_code": code, **entry, "configured": code in configured})
    return out


async def plan_access_matrix(db: AsyncSession, entitlement_keys: list[str]) -> dict[str, dict[str, bool]]:
    """``{entitlement_key: {plan_code: included}}`` for the standard plans, from Pricing Master.

    Read-only, for the admin feature matrix. Monthly/yearly rows of one code are merged (any
    active row including the feature counts); codes without a row use the code defaults.
    """
    try:
        rows = (await db.execute(select(Plan.code, Plan.features).where(Plan.is_active.is_(True)))).all()
    except Exception:
        rows = []
    resolved: dict[str, list[dict[str, Any]]] = {}
    for code, features in rows:
        code = normalize_code(code)
        if code in PLAN_ORDER:
            resolved.setdefault(code, []).append(resolve_plan_features(code, features or {}))
    out: dict[str, dict[str, bool]] = {}
    for key in entitlement_keys:
        out[key] = {}
        for code in PLAN_ORDER:
            candidates = resolved.get(code) or [resolve_plan_features(code, {})]
            out[key][code] = any(bool(c.get(key)) for c in candidates)
    return out


def recommend_upgrade(allowances: list[dict[str, Any]], current_plan: str, current_limit: int = 0) -> Optional[dict[str, Any]]:
    """Next higher plan that includes the feature with a larger allowance (None at the top)."""
    rank = plan_rank(current_plan)
    for entry in allowances:
        if plan_rank(entry["plan_code"]) > rank and entry["access"] and entry["limit"] > current_limit:
            return {"plan_code": entry["plan_code"], "limit": entry["limit"], "upgrade_url": "/pricing"}
    return None


async def subscription_lapse(db: AsyncSession, user_id: Any) -> Optional[str]:
    """Why a user without an active subscription has none: ``EXPIRED``, ``CANCELLED`` or None (never subscribed).

    Read-only; only used for messaging. Entitlements are always resolved by
    ``get_user_entitlements`` (an inactive subscription already resolves to FREE).
    """
    latest = (
        await db.execute(
            select(UserSubscription.status, UserSubscription.end_at)
            .where(cast(UserSubscription.user_id, String) == str(user_id))
            .order_by(UserSubscription.end_at.desc(), UserSubscription.created_at.desc())
            .limit(1)
        )
    ).first()
    if latest is None:
        return None
    status = normalize_code(latest[0])
    if status in {"CANCELLED", "CANCELED"}:
        return "CANCELLED"
    if status in ACTIVE_STATUSES or status == "EXPIRED":
        return "EXPIRED"  # active-looking row whose end_at has passed, or explicitly expired
    return "INACTIVE"


def upgrade_required_detail(*, feature: str, label: str, plan_code: str, required_plan: str, message: Optional[str] = None) -> dict[str, Any]:
    return {
        "code": "UPGRADE_REQUIRED",
        "feature": feature,
        "current_plan": plan_code,
        "required_plan": required_plan,
        "upgrade_url": "/pricing",
        "message": message or f"{label} is not included in your {plan_code.title()} plan. Upgrade to {required_plan.title()} or higher.",
    }


# --- Count-based resource limits (broker connections, active alerts) ----------------------
RESOURCE_LIMITS: dict[str, dict[str, str]] = {
    "max_broker_connections": {
        "label": "broker connections",
        "code": "PLAN_BROKER_LIMIT",
        "sql": "SELECT COUNT(*) FROM broker_accounts WHERE CAST(user_id AS TEXT) = :uid",
    },
    "max_active_alerts": {
        "label": "active alerts",
        "code": "PLAN_ALERT_LIMIT",
        "sql": "SELECT COUNT(*) FROM price_alerts WHERE CAST(user_id AS TEXT) = :uid AND UPPER(status) = 'ACTIVE'",
    },
}


async def resource_usage(db: AsyncSession, user_id: Any, limit_key: str) -> dict[str, Any]:
    from sqlalchemy import text

    spec = RESOURCE_LIMITS[limit_key]
    entitlements = await get_user_entitlements(db, user_id)
    used = int((await db.execute(text(spec["sql"]), {"uid": str(user_id)})).scalar() or 0)
    limit = entitlements.limit(limit_key)
    return {"plan_code": entitlements.plan_code, "limit": limit, "used": used, "remaining": max(0, limit - used)}


async def enforce_resource_limit(db: AsyncSession, user_id: Any, limit_key: str, *, adding: int = 1) -> None:
    """Raise 402 when adding ``adding`` more resources would exceed the plan limit.

    Serialised per user with a transaction advisory lock (released at commit/rollback), so
    concurrent requests cannot both pass. Existing resources above a lowered limit are kept.
    """
    from fastapi import HTTPException
    from sqlalchemy import text

    spec = RESOURCE_LIMITS[limit_key]
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"{limit_key}:{user_id}"})
    usage = await resource_usage(db, user_id, limit_key)
    if usage["used"] + adding > usage["limit"]:
        raise HTTPException(status_code=402, detail={
            "code": spec["code"],
            "plan_code": usage["plan_code"],
            "limit": usage["limit"],
            "used": usage["used"],
            "upgrade_url": "/pricing",
            "message": (
                f"Your {usage['plan_code'].title()} plan allows {usage['limit']} {spec['label']} "
                f"and you are using {usage['used']}. Remove one or upgrade your plan."
            ),
        })


async def classify_plan_change(db: AsyncSession, user_id: Any, plan_code: str, billing_period: str) -> dict[str, Any]:
    """Describe what buying ``plan_code``/``billing_period`` does to the user's current plan.

    Payments are one-time gateway orders (no stored mandate), so there is no proration:
    * new / renewal (same plan + period): time is added to the current period end;
    * upgrade (higher plan, or same plan monthly -> yearly): starts immediately and replaces the
      current period; unused time on the old plan is not credited;
    * downgrade: not purchasable while a higher paid plan is active; it takes effect at renewal,
      i.e. the user buys the lower plan after the current one ends.
    """
    sub, plan = await get_active_subscription_with_plan(db, user_id)
    target = normalize_code(plan_code)
    period = normalize_code(billing_period)
    if sub is None:
        return {"type": "new", "allowed": True}
    current = normalize_code(getattr(sub, "plan_code_snapshot", None) or getattr(plan, "code", None))
    current_period = normalize_code(getattr(sub, "billing_period_snapshot", None) or getattr(plan, "billing_period", None))
    info = {
        "current_plan": current,
        "current_billing_period": current_period,
        "current_period_end": sub.end_at.isoformat() if sub.end_at else None,
    }
    if current == PLAN_FREE:
        return {"type": "new", "allowed": True, **info}
    if target == current and period == current_period:
        return {"type": "renewal", "allowed": True, **info,
                "message": f"Renewal: the new period is added after your current period ends on {info['current_period_end'][:10]}."}
    higher = plan_rank(target) > plan_rank(current) or (target == current and period == "YEARLY" and current_period == "MONTHLY")
    if higher:
        return {"type": "upgrade", "allowed": True, **info,
                "message": (f"Upgrade from {current.title()} starts immediately and replaces your current period "
                            f"(ends {info['current_period_end'][:10]}). Unused time on {current.title()} is not credited.")}
    return {"type": "downgrade", "allowed": False, **info,
            "message": (f"Downgrades take effect at renewal. Your {current.title()} plan stays active until "
                        f"{info['current_period_end'][:10]}; turn off renewal now and choose {target.title()} after it ends.")}

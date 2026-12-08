from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_admin_user, get_db
from ...db.models import Plan, User
from ...services.subscriptions.entitlements import plan_rank, resolve_plan_features
from ...utils.api_response import success_response

router = APIRouter()

# Annual discount policy: yearly price = 10 x monthly ("two months free").
ANNUAL_PRICE_MONTHS = 10

# Every structured plan setting editable in Admin Pricing Master. Values missing from a stored
# plan fall back to the central plan defaults (services/subscriptions/entitlements.py).
STRUCTURED_FEATURE_KEYS = {
    "summary",
    "daily_backtests",
    "daily_ai_screener_runs",
    "max_date_range_days",
    "max_custom_strategies",
    "monthly_strategy_requests",
    "strategy_requests_access",
    "brokers_access",
    "alerts_access",
    "live_trading_access",
    "report_level",
    "max_broker_connections",
    "max_active_alerts",
    "max_concurrent_backtests",
    "support_level",
    "export_results",
    "advanced_strategies",
    "ai_screener_access",
    "priority_support",
    "dedicated_account_manager",
    # AI features are controlled independently of each other and of AI Screener.
    "support_ai_access",
    "support_ai_daily_messages",
    "backtest_ai_analysis_access",
    "monthly_backtest_ai_analyses",
    "monthly_support_ai_messages",
    "funded_backtest_access",
    # AC-3 funded-backtest limits (0 = no funded-specific limit).
    "daily_funded_backtests",
    "max_concurrent_funded_backtests",
    "max_funded_date_range_days",
}


def _normalize_billing_period(value: str) -> str:
    normalized = str(value or "").strip().upper()
    if normalized == "ANNUAL":
        return "YEARLY"
    return normalized


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except Exception:
            return default
    return default


def _to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except Exception:
            return default
    return default


def _price_usd_from_plan(plan: Plan) -> float:
    price_usd = _to_float(getattr(plan, "price_usd", None), default=0.0)
    if price_usd > 0 or int(getattr(plan, "price_inr", 0) or 0) <= 0:
        return round(price_usd, 2)
    return round(int(getattr(plan, "price_inr", 0) or 0) / 83, 2)


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "included", "enabled"}:
            return True
        if normalized in {"0", "false", "no", "disabled", "not_included"}:
            return False
    return default


def _extract_structured_features(features: dict[str, Any] | None, plan_code: str = "FREE") -> dict[str, Any]:
    resolved = resolve_plan_features(plan_code, features or {})
    return {key: resolved.get(key) for key in STRUCTURED_FEATURE_KEYS}


class PlanCreateRequest(BaseModel):
    code: str = Field(..., min_length=2, max_length=50)
    billing_period: str = Field(..., min_length=2, max_length=20)
    price_usd: float = Field(default=0, ge=0)
    price_inr: int = Field(default=0, ge=0)
    included_credits: int = Field(..., ge=0)

    summary: str = Field(default="", max_length=500)
    daily_backtests: int = Field(default=0, ge=0)
    daily_ai_screener_runs: int = Field(default=0, ge=0)
    max_date_range_days: int = Field(default=0, ge=0)
    export_results: bool = False
    advanced_strategies: bool = False
    ai_screener_access: bool = False
    priority_support: bool = False
    dedicated_account_manager: bool = False

    max_custom_strategies: Optional[int] = Field(default=None, ge=0, le=10000)
    monthly_strategy_requests: Optional[int] = Field(default=None, ge=0, le=1000)
    strategy_requests_access: Optional[bool] = None
    brokers_access: Optional[bool] = None
    alerts_access: Optional[bool] = None
    live_trading_access: Optional[bool] = None
    report_level: Optional[str] = Field(default=None, pattern="^(basic|standard|advanced)$")
    max_broker_connections: Optional[int] = Field(default=None, ge=0, le=1000)
    max_active_alerts: Optional[int] = Field(default=None, ge=0, le=10000)
    max_concurrent_backtests: Optional[int] = Field(default=None, ge=1, le=50)
    support_level: Optional[str] = Field(default=None, pattern="^(standard|priority|dedicated)$")
    support_ai_access: Optional[bool] = None
    support_ai_daily_messages: Optional[int] = Field(default=None, ge=0, le=10000)
    backtest_ai_analysis_access: Optional[bool] = None
    monthly_backtest_ai_analyses: Optional[int] = Field(default=None, ge=0, le=10000)
    monthly_support_ai_messages: Optional[int] = Field(default=None, ge=0, le=100000)
    funded_backtest_access: Optional[bool] = None
    daily_funded_backtests: Optional[int] = Field(default=None, ge=0, le=10000)
    max_concurrent_funded_backtests: Optional[int] = Field(default=None, ge=0, le=50)
    max_funded_date_range_days: Optional[int] = Field(default=None, ge=0, le=36500)

    features: Optional[dict[str, Any]] = None
    is_active: bool = True

    @field_validator("code")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        return str(value or "").strip().upper()

    @field_validator("billing_period")
    @classmethod
    def normalize_period(cls, value: str) -> str:
        return _normalize_billing_period(value)


class PlanUpdateRequest(BaseModel):
    code: Optional[str] = Field(default=None, min_length=2, max_length=50)
    billing_period: Optional[str] = Field(default=None, min_length=2, max_length=20)
    price_usd: Optional[float] = Field(default=None, ge=0)
    price_inr: Optional[int] = Field(default=None, ge=0)
    included_credits: Optional[int] = Field(default=None, ge=0)

    summary: Optional[str] = Field(default=None, max_length=500)
    daily_backtests: Optional[int] = Field(default=None, ge=0)
    daily_ai_screener_runs: Optional[int] = Field(default=None, ge=0)
    max_date_range_days: Optional[int] = Field(default=None, ge=0)
    export_results: Optional[bool] = None
    advanced_strategies: Optional[bool] = None
    ai_screener_access: Optional[bool] = None
    priority_support: Optional[bool] = None
    dedicated_account_manager: Optional[bool] = None

    max_custom_strategies: Optional[int] = Field(default=None, ge=0, le=10000)
    monthly_strategy_requests: Optional[int] = Field(default=None, ge=0, le=1000)
    strategy_requests_access: Optional[bool] = None
    brokers_access: Optional[bool] = None
    alerts_access: Optional[bool] = None
    live_trading_access: Optional[bool] = None
    report_level: Optional[str] = Field(default=None, pattern="^(basic|standard|advanced)$")
    max_broker_connections: Optional[int] = Field(default=None, ge=0, le=1000)
    max_active_alerts: Optional[int] = Field(default=None, ge=0, le=10000)
    max_concurrent_backtests: Optional[int] = Field(default=None, ge=1, le=50)
    support_level: Optional[str] = Field(default=None, pattern="^(standard|priority|dedicated)$")
    support_ai_access: Optional[bool] = None
    support_ai_daily_messages: Optional[int] = Field(default=None, ge=0, le=10000)
    backtest_ai_analysis_access: Optional[bool] = None
    monthly_backtest_ai_analyses: Optional[int] = Field(default=None, ge=0, le=10000)
    monthly_support_ai_messages: Optional[int] = Field(default=None, ge=0, le=100000)
    funded_backtest_access: Optional[bool] = None
    daily_funded_backtests: Optional[int] = Field(default=None, ge=0, le=10000)
    max_concurrent_funded_backtests: Optional[int] = Field(default=None, ge=0, le=50)
    max_funded_date_range_days: Optional[int] = Field(default=None, ge=0, le=36500)

    features: Optional[dict[str, Any]] = None
    is_active: Optional[bool] = None

    @field_validator("code")
    @classmethod
    def normalize_code(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return str(value or "").strip().upper()

    @field_validator("billing_period")
    @classmethod
    def normalize_period(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return _normalize_billing_period(value)


def _build_features_payload(
    *,
    request_payload: PlanCreateRequest | PlanUpdateRequest,
    fields_set: set[str],
    existing_features: dict[str, Any] | None,
    plan_code: str,
) -> dict[str, Any]:
    """Apply only the fields the admin actually sent; never invent values for untouched keys.

    Untouched keys keep their stored value (or stay absent and fall back to the central plan
    defaults when read), so editing one field cannot silently change another entitlement.
    """
    features: dict[str, Any] = dict(existing_features or {})
    if request_payload.features is not None:
        features.update(request_payload.features)
    for key in STRUCTURED_FEATURE_KEYS:
        if key in fields_set:
            value = getattr(request_payload, key, None)
            if value is not None:
                features[key] = value.strip() if isinstance(value, str) else value
    # Keep the legacy aliases in step so older readers see the same limits.
    if "daily_backtests" in features:
        features["backtests_per_day"] = features["daily_backtests"]
    if "daily_ai_screener_runs" in features:
        features["ai_runs_per_day"] = features["daily_ai_screener_runs"]
    return features


def _serialize_plan(plan: Plan) -> dict[str, Any]:
    features = plan.features or {}
    code = str(plan.code or "").upper()
    structured = _extract_structured_features(features, code)
    return {
        "id": str(plan.id),
        "code": code,
        "billing_period": _normalize_billing_period(str(plan.billing_period or "")),
        "price_usd": _price_usd_from_plan(plan),
        "price_inr": int(plan.price_inr or 0),
        "included_credits": int(plan.included_credits or 0),
        **structured,
        "features": features,
        "is_active": bool(plan.is_active),
        "created_at": plan.created_at.isoformat() if getattr(plan, "created_at", None) else None,
    }


def _annual_pricing_checks(items: list[dict[str, Any]]) -> None:
    """Annotate YEARLY plans with their discount versus 12 monthly payments (read-only check).

    Pricing policy: yearly = 10 x monthly ("two months free"). Prices are never changed here;
    a yearly price at or above 12 monthly payments is flagged for an admin to correct.
    """
    monthly = {item["code"]: item for item in items if item["billing_period"] == "MONTHLY"}
    for item in items:
        if item["billing_period"] != "YEARLY":
            continue
        month = monthly.get(item["code"])
        if not month or float(month.get("price_usd") or 0) <= 0:
            item["annual_pricing"] = None
            continue
        twelve = round(float(month["price_usd"]) * 12, 2)
        yearly = float(item.get("price_usd") or 0)
        discount_pct = round((1 - yearly / twelve) * 100, 1) if twelve else 0.0
        item["annual_pricing"] = {
            "monthly_price_usd": float(month["price_usd"]),
            "twelve_month_total_usd": twelve,
            "recommended_yearly_usd": round(float(month["price_usd"]) * ANNUAL_PRICE_MONTHS, 2),
            "discount_pct": discount_pct,
            "is_consistent": yearly > 0 and yearly < twelve,
            "warning": None if yearly < twelve else (
                f"Yearly price ${yearly:.2f} is not cheaper than 12 monthly payments (${twelve:.2f}). "
                f"Policy is {ANNUAL_PRICE_MONTHS} x monthly = ${float(month['price_usd']) * ANNUAL_PRICE_MONTHS:.2f}."
            ),
        }


def _validate_plan_combo(code: str, billing_period: str) -> None:
    if code == "FREE" and billing_period != "NONE":
        raise HTTPException(status_code=400, detail="FREE plan must use billing_period NONE")
    if code != "FREE" and billing_period not in {"MONTHLY", "YEARLY"}:
        raise HTTPException(status_code=400, detail="Paid plans must use MONTHLY or YEARLY billing period")


@router.get("/plans")
@router.get("/pricing/plans")
async def list_pricing_plans(
    _current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Plan).order_by(func.upper(Plan.code).asc(), func.upper(Plan.billing_period).asc()))
    items = [_serialize_plan(plan) for plan in result.scalars().all()]
    _annual_pricing_checks(items)
    items.sort(key=lambda item: (plan_rank(item["code"]), item["billing_period"]))
    return success_response(items)


@router.post("/plans")
@router.post("/pricing/plans")
async def create_pricing_plan(
    payload: PlanCreateRequest,
    _current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    _validate_plan_combo(payload.code, payload.billing_period)

    existing = (
        await db.execute(
            select(Plan)
            .where(
                func.upper(Plan.code) == payload.code,
                func.upper(Plan.billing_period) == payload.billing_period,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Plan with this code and billing period already exists")

    features = _build_features_payload(
        request_payload=payload,
        fields_set=set(payload.model_fields_set),
        existing_features=None,
        plan_code=payload.code,
    )

    plan = Plan(
        code=payload.code,
        billing_period=payload.billing_period,
        price_usd=round(float(payload.price_usd or 0), 2),
        price_inr=int(payload.price_inr or 0),
        included_credits=int(payload.included_credits),
        features=features,
        is_active=bool(payload.is_active),
    )
    db.add(plan)
    await db.commit()
    await db.refresh(plan)
    return success_response(_serialize_plan(plan), message="Plan created successfully")


@router.patch("/plans/{plan_id}")
@router.patch("/pricing/plans/{plan_id}")
async def update_pricing_plan(
    plan_id: str,
    payload: PlanUpdateRequest,
    _current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    plan = (await db.execute(select(Plan).where(Plan.id == plan_id).limit(1))).scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")

    next_code = payload.code if payload.code is not None else str(plan.code or "").upper()
    next_period = payload.billing_period if payload.billing_period is not None else _normalize_billing_period(str(plan.billing_period or ""))
    _validate_plan_combo(next_code, next_period)

    duplicate = (
        await db.execute(
            select(Plan)
            .where(
                Plan.id != plan.id,
                func.upper(Plan.code) == next_code,
                func.upper(Plan.billing_period) == next_period,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if duplicate:
        raise HTTPException(status_code=409, detail="Another plan already exists with this code and billing period")

    if payload.code is not None:
        plan.code = next_code
    if payload.billing_period is not None:
        plan.billing_period = next_period
    if payload.price_usd is not None:
        plan.price_usd = round(float(payload.price_usd or 0), 2)
    if payload.price_inr is not None:
        plan.price_inr = int(payload.price_inr)
    if payload.included_credits is not None:
        plan.included_credits = int(payload.included_credits)

    fields_set = set(payload.model_fields_set)
    has_structured_update = any(field in fields_set for field in STRUCTURED_FEATURE_KEYS)
    if payload.features is not None or has_structured_update:
        plan.features = _build_features_payload(
            request_payload=payload,
            fields_set=fields_set,
            existing_features=plan.features,
            plan_code=next_code,
        )

    if payload.is_active is not None:
        plan.is_active = bool(payload.is_active)

    await db.commit()
    await db.refresh(plan)
    return success_response(_serialize_plan(plan), message="Plan updated successfully")


@router.post("/subscriptions/lifecycle-sweep")
async def run_lifecycle_sweep(
    dry_run: bool = True,
    _current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Run the subscription expiry/reminder/entitlement sweep now. Defaults to a dry run."""
    from ...services.subscriptions.expiry import run_subscription_lifecycle_sweep

    return success_response(await run_subscription_lifecycle_sweep(db, dry_run=dry_run))

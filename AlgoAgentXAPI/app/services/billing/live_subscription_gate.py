from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import String, cast, text, select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Plan, UserSubscription


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _as_bool(value: Any, default: bool = True) -> bool:
    raw = str(value if value is not None else "").strip().lower()
    if raw in {"1", "true", "yes", "on", "enabled"}:
        return True
    if raw in {"0", "false", "no", "off", "disabled"}:
        return False
    return default


async def ensure_live_subscription_gate_settings(db: AsyncSession) -> None:
    await db.execute(text("""
        CREATE TABLE IF NOT EXISTS app_settings (
            key VARCHAR(120) PRIMARY KEY,
            value TEXT NOT NULL DEFAULT '',
            description TEXT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """))
    await db.execute(text("""
        INSERT INTO app_settings (key, value, description)
        VALUES ('billing_live_trading_requires_subscription', 'true', 'Require active paid subscription for live trading deployment and start actions')
        ON CONFLICT (key) DO NOTHING
    """))


async def live_trading_requires_subscription(db: AsyncSession) -> bool:
    await ensure_live_subscription_gate_settings(db)
    value = (await db.execute(text("""
        SELECT value FROM app_settings WHERE key = 'billing_live_trading_requires_subscription' LIMIT 1
    """))).scalar()
    return _as_bool(value, True)


async def get_recommended_coupon_code(db: AsyncSession) -> str | None:
    await ensure_live_subscription_gate_settings(db)
    rows = (await db.execute(text("""
        SELECT key, value FROM app_settings
        WHERE key IN ('coupon_bar_enabled', 'coupon_bar_code')
    """))).mappings().all()
    saved = {row["key"]: row["value"] for row in rows}
    if _as_bool(saved.get("coupon_bar_enabled"), False):
        code = str(saved.get("coupon_bar_code") or "").strip().upper()
        if code:
            return code

    try:
        row = (await db.execute(text("""
            SELECT code FROM billing_coupons
            WHERE is_active = TRUE
              AND applies_to IN ('ALL', 'SUBSCRIPTION')
              AND (starts_at IS NULL OR starts_at <= NOW())
              AND (expires_at IS NULL OR expires_at >= NOW())
            ORDER BY created_at DESC
            LIMIT 1
        """))).scalar()
        code = str(row or "").strip().upper()
        return code or None
    except Exception:
        return None


async def get_active_paid_subscription(db: AsyncSession, user_id: str) -> tuple[UserSubscription | None, Plan | None]:
    now = _now_utc()
    row = (await db.execute(
        select(UserSubscription, Plan)
        .join(Plan, Plan.id == UserSubscription.plan_id)
        .where(cast(UserSubscription.user_id, String) == str(user_id))
        .where(func.upper(UserSubscription.status) == "ACTIVE")
        .where(UserSubscription.end_at > now)
        .where(func.upper(Plan.code) != "FREE")
        .order_by(UserSubscription.end_at.desc(), UserSubscription.created_at.desc())
        .limit(1)
    )).first()
    if not row:
        return None, None
    return row[0], row[1]


async def _live_plan_state(db: AsyncSession, user_id: str) -> dict[str, Any]:
    """Whether the user's active plan includes Live Trading (central plan entitlements)."""
    from app.services.subscriptions.entitlements import (
        ENT_LIVE_TRADING,
        get_user_entitlements,
        minimum_plan_for,
    )

    entitlements = await get_user_entitlements(db, user_id)
    return {
        "plan_code": entitlements.plan_code,
        "subscription_active": entitlements.subscription_active,
        "plan_includes_live": bool(entitlements.subscription_active and entitlements.allows(ENT_LIVE_TRADING)),
        "required_plan": await minimum_plan_for(db, ENT_LIVE_TRADING),
    }


def _plan_title(code: str | None) -> str:
    return str(code or "").strip().title() or "Pro"


async def build_live_trading_access_status(db: AsyncSession, user_id: str) -> dict[str, Any]:
    requires_subscription = await live_trading_requires_subscription(db)
    recommended_coupon = await get_recommended_coupon_code(db)
    # Always resolve paid-subscription state because Funded / Prop Live Trading
    # is subscriber-only even if an admin later relaxes the generic live gate.
    sub, plan = await get_active_paid_subscription(db, user_id)
    plan_state = await _live_plan_state(db, user_id)
    # An active paid plan is not enough: the plan itself must include Live Trading
    # (e.g. BASIC includes Brokers and Alerts, but not Live Trading).
    eligible = bool(sub) and plan_state["plan_includes_live"]
    allowed = (not requires_subscription) or eligible
    funded_allowed = eligible
    required_plan = plan_state["required_plan"]
    if allowed:
        code = None
        message = "Live trading access enabled"
    elif sub:
        code = "UPGRADE_REQUIRED"
        message = (
            f"Your {_plan_title(plan_state['plan_code'])} plan does not include Live Trading. "
            f"Upgrade to {_plan_title(required_plan)} or higher to deploy live strategies."
        )
    else:
        code = "SUBSCRIPTION_REQUIRED"
        message = f"An active {_plan_title(required_plan)}, Premium or Ultimate subscription is required to deploy live strategies."
    subscription_payload = None if not sub else {
        "id": str(sub.id),
        "status": sub.status,
        "plan_code": getattr(plan, "code", None),
        "billing_period": getattr(plan, "billing_period", None),
        "end_at": sub.end_at.isoformat() if sub.end_at else None,
    }
    funded_message = (
        "Funded / Prop Live Trading access enabled"
        if funded_allowed
        else f"An active {_plan_title(required_plan)} or higher subscription is required for Funded / Prop Live Trading."
    )
    return {
        "allowed": allowed,
        "requires_subscription": requires_subscription,
        "code": code,
        "message": message,
        "current_plan": plan_state["plan_code"],
        "required_plan": required_plan,
        "upgrade_url": "/pricing",
        "recommended_coupon": recommended_coupon,
        "subscription": subscription_payload,
        "funded_live": {
            "allowed": funded_allowed,
            "requires_subscription": True,
            "code": None if funded_allowed else ("FUNDED_LIVE_UPGRADE_REQUIRED" if sub else "FUNDED_LIVE_SUBSCRIPTION_REQUIRED"),
            "message": funded_message,
            "subscription": subscription_payload,
        },
    }


async def require_active_paid_subscription_for_funded_live_trading(db: AsyncSession, user_id: str) -> None:
    status = await build_live_trading_access_status(db, user_id)
    funded = status.get("funded_live") or {}
    if funded.get("allowed"):
        return
    raise HTTPException(status_code=402, detail={
        "code": funded.get("code") or "FUNDED_LIVE_SUBSCRIPTION_REQUIRED",
        "message": funded.get("message") or "Active paid subscription required for Funded / Prop Live Trading.",
        "required_plan": status.get("required_plan"),
        "upgrade_url": "/pricing",
        "recommended_coupon": status.get("recommended_coupon"),
    })


async def require_active_subscription_for_live_trading(db: AsyncSession, user_id: str) -> None:
    status = await build_live_trading_access_status(db, user_id)
    if status.get("allowed"):
        return
    raise HTTPException(status_code=402, detail={
        "code": status.get("code") or "SUBSCRIPTION_REQUIRED",
        "message": status.get("message") or "Active subscription required to deploy live strategies.",
        "current_plan": status.get("current_plan"),
        "required_plan": status.get("required_plan"),
        "upgrade_url": "/pricing",
        "recommended_coupon": status.get("recommended_coupon"),
    })

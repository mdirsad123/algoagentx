"""Admin customer overview (AC-5): one read-only view of a single user.

Composes EXISTING services and counters (entitlements, credit balance, backtest quota counters,
funded plan limits, AI gateway status, feature-access decisions); it adds no new rules. A fixed
number of bounded queries per call, so no N+1. Financial data is read-only here: credits and
subscriptions change only through their existing audited admin workflows. Payment gateway ids,
password data and broker credentials are never returned.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import CreditTransaction, FundedBacktestRun, PerformanceMetric, SupportTicket, User, UserSubscription
from ..db.models.backtest_ai_analysis import BacktestAIAnalysis

RECENT_LIMIT = 10
CREDIT_TX_LIMIT = 20


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _num(value: Any) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


async def _account(db: AsyncSession, user: User) -> dict[str, Any]:
    from ..api.v1.admin import _user_is_active_value

    return {
        "id": str(user.id),
        "email": user.email,
        "fullname": user.fullname,
        "mobile": user.mobile,
        "role": user.role,
        "is_active": await _user_is_active_value(db, user),
        "email_verified": bool(getattr(user, "email_verified", False)),
        "auth_provider": getattr(user, "auth_provider", None),
        "created_at": _iso(user.created_at),
        "last_login_at": _iso(getattr(user, "last_login_at", None)),
        "last_login_provider": getattr(user, "last_login_provider", None),
        "failed_login_count": int(getattr(user, "failed_login_count", 0) or 0),
    }


async def _subscription(db: AsyncSession, user: User) -> dict[str, Any]:
    from .subscriptions.entitlements import get_active_subscription_with_plan, get_user_entitlements, subscription_lapse

    ent = await get_user_entitlements(db, user.id)
    sub, plan = await get_active_subscription_with_plan(db, user.id)
    lapse = None if ent.subscription_active else await subscription_lapse(db, user.id)
    history = (await db.execute(
        select(UserSubscription).where(UserSubscription.user_id == user.id)
        .order_by(UserSubscription.created_at.desc()).limit(RECENT_LIMIT)
    )).scalars().all()
    return {
        "plan_code": ent.plan_code,
        "billing_period": ent.billing_period,
        "status": ent.subscription_status,
        "active": bool(ent.subscription_active),
        "lapse": lapse,
        "start_at": _iso(getattr(sub, "start_at", None)),
        "end_at": _iso(ent.end_at),
        "renews": bool(getattr(sub, "renews", False)) if sub is not None else None,
        "included_credits_remaining": getattr(sub, "included_credits_remaining", None) if sub is not None else None,
        "history": [{
            "id": str(row.id),
            "plan_code": row.plan_code_snapshot,
            "billing_period": row.billing_period_snapshot,
            "status": row.status,
            "start_at": _iso(row.start_at),
            "end_at": _iso(row.end_at),
            "price_inr": row.plan_price_inr,
            "created_at": _iso(row.created_at),
        } for row in history],
    }


async def _credits(db: AsyncSession, user: User) -> dict[str, Any]:
    from ..api.v1.admin import _get_credit_balance_map

    balance = (await _get_credit_balance_map(db, [str(user.id)])).get(str(user.id), 0)
    rows = (await db.execute(
        select(CreditTransaction).where(CreditTransaction.user_id == user.id)
        .order_by(CreditTransaction.created_at.desc()).limit(CREDIT_TX_LIMIT)
    )).scalars().all()
    return {
        "balance": balance,
        "transactions": [{
            "id": row.id,
            "type": getattr(row.transaction_type, "value", str(row.transaction_type)),
            "amount": _num(row.amount),
            "balance_after": _num(row.balance_after),
            "description": row.description,
            "source": getattr(row, "source", None),
            "created_at": _iso(row.created_at),
        } for row in rows],
    }


async def _backtests(db: AsyncSession, user: User, features: dict[str, Any]) -> dict[str, Any]:
    from ..api.v1.funded_backtests import funded_limit_state
    from ..core.dependencies import backtest_limits_from_features, count_active_backtests, count_backtests_today

    limits = backtest_limits_from_features(features)
    standard_total = int((await db.execute(
        select(func.count()).select_from(PerformanceMetric).where(PerformanceMetric.user_id == user.id))).scalar() or 0)
    standard_recent = (await db.execute(
        select(PerformanceMetric.id, PerformanceMetric.strategy_id, PerformanceMetric.instrument_id, PerformanceMetric.timeframe,
               PerformanceMetric.status, PerformanceMetric.net_profit, PerformanceMetric.total_trades, PerformanceMetric.created_at)
        .where(PerformanceMetric.user_id == user.id).order_by(PerformanceMetric.created_at.desc()).limit(RECENT_LIMIT)
    )).all()
    funded_total = int((await db.execute(
        select(func.count()).select_from(FundedBacktestRun).where(FundedBacktestRun.user_id == user.id))).scalar() or 0)
    funded_recent = (await db.execute(
        select(FundedBacktestRun.id, FundedBacktestRun.strategy_id, FundedBacktestRun.instrument_id, FundedBacktestRun.timeframe,
               FundedBacktestRun.status, FundedBacktestRun.initial_capital, FundedBacktestRun.final_equity, FundedBacktestRun.created_at)
        .where(FundedBacktestRun.user_id == user.id).order_by(FundedBacktestRun.created_at.desc()).limit(RECENT_LIMIT)
    )).all()
    funded_state = await funded_limit_state(db, user.id)
    return {
        "standard": {
            "used_today": await count_backtests_today(db, str(user.id)),
            "daily_limit": limits["max_backtests_per_day"],
            "active": await count_active_backtests(db, str(user.id)),
            "max_concurrent": limits["max_concurrent_backtests"],
            "total": standard_total,
            "recent": [{
                "id": str(r.id), "strategy_id": r.strategy_id, "instrument_id": r.instrument_id, "timeframe": r.timeframe,
                "status": r.status, "net_profit": _num(r.net_profit), "total_trades": r.total_trades, "created_at": _iso(r.created_at),
            } for r in standard_recent],
        },
        "funded": {
            "used_today": funded_state.get("used_today"),
            "daily_limit": funded_state.get("daily_funded_backtests"),
            "active": funded_state.get("active_runs"),
            "max_concurrent": funded_state.get("max_concurrent_funded_backtests"),
            "total": funded_total,
            "recent": [{
                "id": str(r.id), "strategy_id": r.strategy_id, "instrument_id": r.instrument_id, "timeframe": r.timeframe,
                "status": r.status, "initial_capital": _num(r.initial_capital), "final_equity": _num(r.final_equity),
                "created_at": _iso(r.created_at),
            } for r in funded_recent],
        },
    }


async def _ai(db: AsyncSession, user: User, provider_router: Any) -> dict[str, Any]:
    from .ai.gateway import AI_FEATURES, AIGateway

    usage: dict[str, Any] = {}
    gateway = AIGateway(db, provider_router)
    for key in AI_FEATURES:
        try:
            usage[key] = await gateway.status(key, str(user.id))  # read-only; never calls a provider
        except Exception as exc:  # noqa: BLE001 - shown as unavailable, never guessed
            usage[key] = {"feature": key, "unavailable": True, "reason": type(exc).__name__}
    analyses = (await db.execute(
        select(BacktestAIAnalysis.id, BacktestAIAnalysis.backtest_id, BacktestAIAnalysis.status, BacktestAIAnalysis.created_at)
        .where(BacktestAIAnalysis.user_id == user.id).order_by(BacktestAIAnalysis.created_at.desc()).limit(RECENT_LIMIT)
    )).all()
    return {
        "usage": usage,
        "recent_analyses": [
            {"id": str(r.id), "backtest_id": str(r.backtest_id), "status": r.status, "created_at": _iso(r.created_at)}
            for r in analyses
        ],
    }


async def _support(db: AsyncSession, user: User) -> dict[str, Any]:
    counts = {status: int(count) for status, count in (await db.execute(
        select(SupportTicket.status, func.count()).where(SupportTicket.user_id == user.id).group_by(SupportTicket.status)
    )).all()}
    recent = (await db.execute(
        select(SupportTicket.id, SupportTicket.subject, SupportTicket.category, SupportTicket.priority, SupportTicket.status,
               SupportTicket.created_at, SupportTicket.updated_at)
        .where(SupportTicket.user_id == user.id).order_by(SupportTicket.created_at.desc()).limit(RECENT_LIMIT)
    )).all()
    return {
        "total": sum(counts.values()),
        "by_status": counts,
        "recent": [{
            "id": str(r.id), "subject": r.subject, "category": r.category, "priority": r.priority, "status": r.status,
            "created_at": _iso(r.created_at), "updated_at": _iso(r.updated_at),
        } for r in recent],
    }


async def build_user_overview(db: AsyncSession, user: User, provider_router: Any) -> dict[str, Any]:
    from .feature_access import get_feature_states
    from .subscriptions.entitlements import get_user_entitlements

    features = (await get_user_entitlements(db, user.id)).features or {}
    states = await get_feature_states(db, user.id)
    return {
        "generated_at": _iso(datetime.now().astimezone()),
        "account": await _account(db, user),
        "subscription": await _subscription(db, user),
        "credits": await _credits(db, user),
        "backtests": await _backtests(db, user, features),
        "ai": await _ai(db, user, provider_router),
        # The same per-feature decision the user's API gates enforce. Changes go through the
        # existing audited /users/{id}/feature-access/overrides endpoint.
        "feature_access": {"plan": states.get("plan"), "effective_details": states.get("states")},
        "support": await _support(db, user),
    }

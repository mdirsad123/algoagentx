"""Admin Trading Operations overview (AC-4A).

Read-only aggregation of EXISTING monitoring sources: deployments, broker accounts, live orders,
positions, execution traces, live trade logs and the Redis worker heartbeats. Nothing here is
estimated: a source that cannot be read is reported as unavailable, never filled with a guess.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import BrokerAccount, LiveExecutionTrace, LiveOrder, LivePosition, LiveTradeLog, StrategyDeployment
from ..live.trading_safety import KILL_SWITCH_UNVERIFIED_REASON, get_platform_trading_settings, read_kill_switch_state

WINDOW_HOURS = 24
STALE_SECONDS = 180  # the same threshold the admin live-deployments list uses for runner/heartbeat
STALE_CONFIRMATION_SECONDS = 300

# Order status groups. Statuses come from the execution engine and reconcile worker.
ORDER_PENDING = ("PENDING", "SUBMITTED", "PLACED", "ACCEPTED", "PENDING_DEMO")
ORDER_SUCCESSFUL = ("FILLED", "RECONCILED", "EXECUTED", "CLOSED")
ORDER_FAILED = ("ERROR", "FAILED")
ORDER_REJECTED = ("REJECTED", "CANCELLED", "CANCELED", "EXPIRED")

COPY_FAILURE_EVENTS = ("COPY_ACCOUNT_ERROR", "COPY_DEFERRED_EXCEPTION", "COPY_ROUTER_CONTEXT_MISSING")
COPY_RESULT_EVENTS = ("COPY_ACCOUNT_RESULT",)

WORKER_ROLES = (
    "live_market_worker", "live_strategy_worker", "live_reconcile_worker",
    "live_position_manager_worker", "live_legacy_runner_worker", "live_tradelocker_candle_worker",
)

# Risk controls the execution architecture already enforces. Exposed read-only so the admin sees
# what is real; nothing here adds new risk semantics.
RISK_CONTROLS: list[dict[str, Any]] = [
    {"key": "risk_per_trade", "label": "Max risk per trade", "scope": "deployment", "supported": True,
     "hard_limit": "0% < value <= 10% (validated on create/update)", "enforced_in": "live_deployments._validate_safe_deployment_values"},
    {"key": "max_daily_loss", "label": "Max daily loss", "scope": "deployment", "supported": True,
     "hard_limit": "value >= 0; blocks new entries, never an EXIT", "enforced_in": "risk_manager.validate_signal_for_execution"},
    {"key": "max_open_positions", "label": "Max open positions", "scope": "deployment", "supported": True,
     "hard_limit": "value >= 1", "enforced_in": "risk_manager.validate_signal_for_execution"},
    {"key": "max_trades_per_day", "label": "Max trades per day", "scope": "deployment", "supported": True,
     "hard_limit": "value >= 1 when set", "enforced_in": "risk_manager.validate_signal_for_execution"},
    {"key": "max_global_demo_orders_per_day", "label": "Global demo orders per day", "scope": "platform", "supported": True,
     "hard_limit": "0..100000 or unlimited", "enforced_in": "trading_safety.check_global_order_limits"},
    {"key": "max_user_demo_orders_per_day", "label": "Demo orders per user per day", "scope": "platform", "supported": True,
     "hard_limit": "0..100000, not above the global cap", "enforced_in": "trading_safety.check_global_order_limits"},
    {"key": "max_exposure", "label": "Max exposure", "scope": "platform", "supported": False,
     "hard_limit": None, "enforced_in": None},
    {"key": "instrument_restrictions", "label": "Instrument-specific restrictions", "scope": "platform", "supported": False,
     "hard_limit": None, "enforced_in": None},
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ms_between(later, earlier):
    return func.extract("epoch", later - earlier) * 1000.0


async def _deployments(db: AsyncSession, now: datetime) -> dict[str, Any]:
    stale_before = now - timedelta(seconds=STALE_SECONDS)
    running = StrategyDeployment.status == "RUNNING"
    runner_on = and_(running, StrategyDeployment.auto_runner_enabled.is_(True))
    row = (await db.execute(select(
        func.count(StrategyDeployment.id).filter(running).label("active"),
        func.count(StrategyDeployment.id).filter(StrategyDeployment.status == "PAUSED").label("paused"),
        func.count(StrategyDeployment.id).filter(StrategyDeployment.status == "ERROR").label("error"),
        func.count(StrategyDeployment.id).filter(and_(running, StrategyDeployment.mode == "DEMO")).label("active_demo"),
        func.count(StrategyDeployment.id).filter(and_(running, StrategyDeployment.mode == "LIVE")).label("active_live"),
        func.count(StrategyDeployment.id).filter(and_(running, StrategyDeployment.account_policy_type == "FUNDED")).label("active_funded"),
        func.count(StrategyDeployment.id).filter(runner_on).label("runner_enabled"),
        func.count(StrategyDeployment.id).filter(and_(runner_on, or_(
            StrategyDeployment.last_runner_at.is_(None), StrategyDeployment.last_runner_at < stale_before,
        ))).label("runner_stale"),
        func.count(StrategyDeployment.id).filter(and_(running, StrategyDeployment.runner_error_count > 0)).label("runner_errors"),
        func.count(StrategyDeployment.id).filter(and_(
            running, StrategyDeployment.last_heartbeat_at.is_not(None), StrategyDeployment.last_heartbeat_at < stale_before,
        )).label("heartbeat_stale"),
        func.count(StrategyDeployment.id).filter(and_(running, StrategyDeployment.live_sync_error_count > 0)).label("sync_errors"),
        func.count(StrategyDeployment.id).filter(and_(running, StrategyDeployment.copy_trading_enabled.is_(True))).label("copy_enabled"),
    ))).one()
    return dict(row._mapping)


async def _brokers(db: AsyncSession) -> dict[str, Any]:
    by_status = {str(status or "UNKNOWN"): int(count) for status, count in (await db.execute(
        select(BrokerAccount.status, func.count(BrokerAccount.id)).group_by(BrokerAccount.status)
    )).all()}
    # Accounts that RUNNING deployments trade through but that are not CONNECTED: execution on
    # them is already refused by check_execution_safety, so they are the actionable health issue.
    used_not_connected = int((await db.execute(
        select(func.count(func.distinct(BrokerAccount.id)))
        .select_from(StrategyDeployment)
        .join(BrokerAccount, BrokerAccount.id == StrategyDeployment.broker_account_id)
        .where(StrategyDeployment.status == "RUNNING", func.upper(BrokerAccount.status) != "CONNECTED")
    )).scalar() or 0)
    connected = sum(c for s, c in by_status.items() if s.upper() == "CONNECTED")
    return {
        "total": sum(by_status.values()),
        "connected": connected,
        "not_connected": sum(by_status.values()) - connected,
        "by_status": by_status,
        "used_by_running_not_connected": used_not_connected,
    }


async def _positions(db: AsyncSession) -> dict[str, Any]:
    row = (await db.execute(select(
        func.count(LivePosition.id),
        func.coalesce(func.sum(LivePosition.unrealized_pnl), 0),
        func.count(func.distinct(LivePosition.deployment_id)),
    ).where(LivePosition.status == "OPEN"))).one()
    return {"open": int(row[0] or 0), "unrealized_pnl": float(row[1] or 0), "deployments_with_open": int(row[2] or 0)}


async def _orders(db: AsyncSession, now: datetime) -> dict[str, Any]:
    since = now - timedelta(hours=WINDOW_HOURS)
    by_status = {str(status or "UNKNOWN"): int(count) for status, count in (await db.execute(
        select(LiveOrder.status, func.count(LiveOrder.id)).where(LiveOrder.created_at >= since).group_by(LiveOrder.status)
    )).all()}

    def total(group) -> int:
        return sum(count for status, count in by_status.items() if status.upper() in group)

    known = set(ORDER_PENDING) | set(ORDER_SUCCESSFUL) | set(ORDER_FAILED) | set(ORDER_REJECTED)
    pending_all = (await db.execute(select(
        func.count(LiveOrder.id),
        func.count(LiveOrder.id).filter(LiveOrder.created_at < now - timedelta(seconds=STALE_CONFIRMATION_SECONDS)),
        func.min(LiveOrder.created_at),
    ).where(LiveOrder.status.in_(ORDER_PENDING)))).one()
    return {
        "window_hours": WINDOW_HOURS,
        "total": sum(by_status.values()),
        "pending": total(ORDER_PENDING),
        "successful": total(ORDER_SUCCESSFUL),
        "failed": total(ORDER_FAILED),
        "rejected": total(ORDER_REJECTED),
        "other": sum(c for s, c in by_status.items() if s.upper() not in known),
        "by_status": by_status,
        "pending_confirmations": {
            "awaiting_broker_confirmation": int(pending_all[0] or 0),
            "older_than_5m": int(pending_all[1] or 0),
            "oldest_created_at": pending_all[2],
        },
    }


async def _latency(db: AsyncSession, now: datetime) -> dict[str, Any]:
    since = now - timedelta(hours=WINDOW_HOURS)
    T = LiveExecutionTrace
    exec_ms = _ms_between(T.t13_broker_order_accepted_at, T.t9_execution_started_at)
    e2e_ms = _ms_between(T.t13_broker_order_accepted_at, T.t0_expected_close_at)
    has_exec = and_(T.t13_broker_order_accepted_at.is_not(None), T.t9_execution_started_at.is_not(None))
    row = (await db.execute(select(
        func.count(T.id).filter(has_exec),
        func.avg(exec_ms).filter(has_exec),
        func.percentile_cont(0.95).within_group(exec_ms).filter(has_exec),
        func.max(exec_ms).filter(has_exec),
        func.avg(e2e_ms).filter(T.t13_broker_order_accepted_at.is_not(None)),
        func.percentile_cont(0.95).within_group(e2e_ms).filter(T.t13_broker_order_accepted_at.is_not(None)),
        func.count(T.id).filter(T.error_message.is_not(None)),
    ).where(T.created_at >= since))).one()

    def num(value):
        return round(float(value), 1) if value is not None else None

    return {
        "window_hours": WINDOW_HOURS,
        "samples": int(row[0] or 0),
        "execution_to_broker_accept_ms": {"avg": num(row[1]), "p95": num(row[2]), "max": num(row[3])},
        "candle_close_to_broker_accept_ms": {"avg": num(row[4]), "p95": num(row[5])},
        "traces_with_errors": int(row[6] or 0),
        "source": "live_execution_traces (t9 execution start, t13 broker accept, t0 candle close)",
    }


async def _copy_trading(db: AsyncSession, now: datetime, copy_enabled_deployments: int) -> dict[str, Any]:
    since = now - timedelta(hours=WINDOW_HOURS)
    row = (await db.execute(select(
        func.count(LiveTradeLog.id).filter(LiveTradeLog.event_type.in_(COPY_RESULT_EVENTS)),
        func.count(LiveTradeLog.id).filter(LiveTradeLog.event_type.in_(COPY_FAILURE_EVENTS)),
        func.max(case((LiveTradeLog.event_type.in_(COPY_FAILURE_EVENTS), LiveTradeLog.created_at))),
    ).where(LiveTradeLog.created_at >= since, LiveTradeLog.event_type.like("COPY_%")))).one()
    recent_failures = (await db.execute(
        select(LiveTradeLog.deployment_id, LiveTradeLog.event_type, LiveTradeLog.message, LiveTradeLog.created_at)
        .where(LiveTradeLog.created_at >= since, LiveTradeLog.event_type.in_(COPY_FAILURE_EVENTS))
        .order_by(LiveTradeLog.created_at.desc()).limit(5)
    )).all()
    return {
        "platform_enabled": bool(settings.live_copy_trading_enabled),
        "deployments_enabled": int(copy_enabled_deployments or 0),
        "window_hours": WINDOW_HOURS,
        "account_results": int(row[0] or 0),
        "failures": int(row[1] or 0),
        "last_failure_at": row[2],
        "recent_failures": [
            {"deployment_id": str(r[0]), "event_type": r[1], "message": (r[2] or "")[:300], "created_at": r[3]}
            for r in recent_failures
        ],
    }


async def _workers() -> dict[str, Any]:
    from ...core.redis_manager import redis_manager
    from ..live.live_event_bus import LiveEventBus

    if not redis_manager.is_available or redis_manager.client is None:
        return {"available": False, "reason": "Redis is not available; worker heartbeats cannot be read.", "roles": {}}
    try:
        health = await LiveEventBus(redis_manager.client).get_health_many(WORKER_ROLES)
    except Exception as exc:  # noqa: BLE001 - observer only; report, never guess
        return {"available": False, "reason": f"Worker heartbeat read failed: {type(exc).__name__}", "roles": {}}
    roles = {}
    for role in WORKER_ROLES:
        beat = health.get(role)
        roles[role] = {
            "reporting": bool(beat),
            "heartbeat_at": beat.get("heartbeat_at") if isinstance(beat, dict) else None,
        }
    return {"available": True, "ttl_seconds": int(settings.live_worker_health_ttl_seconds or 30), "roles": roles}


async def _kill_switch(db: AsyncSession) -> dict[str, Any]:
    try:
        active = await read_kill_switch_state(db)
    except Exception:  # noqa: BLE001
        return {"verified": False, "active": None, "reason": KILL_SWITCH_UNVERIFIED_REASON}
    return {"verified": True, "active": active}


async def build_operations_overview(db: AsyncSession) -> dict[str, Any]:
    now = _now()
    kill_switch = await _kill_switch(db)
    platform = await get_platform_trading_settings(db)
    deployments = await _deployments(db, now)
    return {
        "generated_at": now,
        "kill_switch": kill_switch,
        "platform": {
            "paper_trading_enabled": bool(platform.paper_trading_enabled),
            "demo_trading_enabled": bool(platform.demo_trading_enabled),
            "live_trading_enabled": bool(platform.live_trading_enabled),
        },
        "deployments": deployments,
        "brokers": await _brokers(db),
        "positions": await _positions(db),
        "orders": await _orders(db, now),
        "runner_health": {
            "stale_after_seconds": STALE_SECONDS,
            "runner_enabled": deployments["runner_enabled"],
            "runner_stale": deployments["runner_stale"],
            "runner_errors": deployments["runner_errors"],
            "heartbeat_stale": deployments["heartbeat_stale"],
            "sync_errors": deployments["sync_errors"],
            "workers": await _workers(),
        },
        "execution_latency": await _latency(db, now),
        "copy_trading": await _copy_trading(db, now, deployments["copy_enabled"]),
        "risk_controls": RISK_CONTROLS,
    }

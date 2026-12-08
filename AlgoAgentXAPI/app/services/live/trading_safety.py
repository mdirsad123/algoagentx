from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import BrokerAccount, LiveOrder, LiveSignal, LiveTradeLog, PlatformTradingSettings, StrategyDeployment

LIVE_DISABLED_MESSAGE = "Live trading requires connected broker approval and safety checks."


@dataclass
class SafetyDecision:
    allowed: bool
    reason: Optional[str] = None


def _broker_code(row: BrokerAccount | None) -> str:
    return str((getattr(row, "broker_code", None) or getattr(row, "broker_name", None) or "")).upper()

def _selected_ctrader_account(row: BrokerAccount | None) -> dict | None:
    meta = getattr(row, "metadata_json", None) or {}
    selected = meta.get("ctrader_selected_account") if isinstance(meta, dict) else None
    return selected if isinstance(selected, dict) else None


_PLATFORM_DEFAULTS = dict(
    paper_trading_enabled=True,
    demo_trading_enabled=True,
    live_trading_enabled=False,
    global_kill_switch=False,
    broker_auto_sync_enabled=True,
    min_broker_sync_interval_seconds=5,
    default_broker_sync_interval_seconds=10,
    max_broker_sync_interval_seconds=300,
)


async def get_platform_trading_settings(db: AsyncSession) -> PlatformTradingSettings:
    """Return THE platform settings row, creating it atomically on first use.

    The table is a singleton (unique index ``uq_platform_trading_settings_singleton``). A missing
    row is created with ``INSERT ... ON CONFLICT DO NOTHING``: when API and worker processes race,
    PostgreSQL makes the loser wait for the winner's transaction and then insert nothing, so both
    read the same single row. The old read-then-insert could create duplicates.
    """
    row = (await db.execute(select(PlatformTradingSettings).limit(1))).scalar_one_or_none()
    if row is not None:
        return row
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    await db.execute(pg_insert(PlatformTradingSettings).values(**_PLATFORM_DEFAULTS).on_conflict_do_nothing())
    return (await db.execute(
        select(PlatformTradingSettings).limit(1).execution_options(populate_existing=True)
    )).scalar_one()


def day_start_utc() -> datetime:
    return datetime.combine(datetime.now(timezone.utc).date(), time.min, tzinfo=timezone.utc)


async def write_live_log(db: AsyncSession, deployment: StrategyDeployment, event_type: str, message: str, level: str = "INFO", metadata: Optional[dict] = None) -> None:
    db.add(LiveTradeLog(
        deployment_id=deployment.id,
        user_id=deployment.user_id,
        event_type=event_type,
        level=level,
        message=message,
        metadata_json=metadata or {},
    ))


KILL_SWITCH_ON_REASON = "Global kill switch is ON. Trading execution is paused for all deployments."
KILL_SWITCH_UNVERIFIED_REASON = "Global kill switch state could not be verified. New orders are blocked until it can be read."


async def read_kill_switch_state(db: AsyncSession) -> bool:
    """Read the committed kill-switch flag from the database, bypassing the session cache.

    ``populate_existing`` refreshes an already-loaded settings row, so a long-lived worker session
    cannot act on a stale OFF value after an admin has switched it ON. No row means the platform
    default (OFF). Database errors propagate: callers must treat them as "cannot verify".
    """
    value = (await db.execute(
        select(PlatformTradingSettings.global_kill_switch)
        .limit(1)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    return bool(value) if value is not None else False


async def check_new_order_gate(db: AsyncSession) -> SafetyDecision:
    """Fail-safe gate for NEW order submissions: blocked when ON or when the state is unreadable."""
    try:
        if await read_kill_switch_state(db):
            return SafetyDecision(False, KILL_SWITCH_ON_REASON)
    except Exception:  # noqa: BLE001 - any failure to verify must block new risk
        return SafetyDecision(False, KILL_SWITCH_UNVERIFIED_REASON)
    return SafetyDecision(True)


async def check_platform_mode_allowed(db: AsyncSession, mode: str, *, risk_reducing: bool = False) -> SafetyDecision:
    """Platform-wide gate. ``risk_reducing`` (an EXIT of an open position) is never stopped by the
    kill switch: the switch blocks new orders only, it must not trap existing exposure."""
    if not risk_reducing:
        gate = await check_new_order_gate(db)
        if not gate.allowed:
            return gate
    settings = await get_platform_trading_settings(db)
    mode = (mode or "").upper()
    # LIVE is not globally blocked here. Provider-specific LIVE switches and approval checks run in the approval/execution gate.
    if mode == "PAPER" and not settings.paper_trading_enabled:
        return SafetyDecision(False, "Paper trading is disabled by platform trading settings.")
    if mode == "DEMO" and not settings.demo_trading_enabled:
        return SafetyDecision(False, "Demo trading is disabled by platform trading settings.")
    return SafetyDecision(True)


async def check_global_order_limits(db: AsyncSession, deployment: StrategyDeployment) -> SafetyDecision:
    settings = await get_platform_trading_settings(db)
    if deployment.mode != "DEMO":
        return SafetyDecision(True)
    start = day_start_utc()
    active_statuses = ["FILLED", "PLACED", "PENDING", "PENDING_DEMO"]
    if settings.max_global_demo_orders_per_day is not None:
        global_count = int((await db.execute(
            select(func.count(LiveOrder.id)).where(LiveOrder.created_at >= start, LiveOrder.status.in_(active_statuses))
        )).scalar() or 0)
        if global_count >= int(settings.max_global_demo_orders_per_day):
            return SafetyDecision(False, "Global demo daily order limit reached.")
    if settings.max_user_demo_orders_per_day is not None:
        user_count = int((await db.execute(
            select(func.count(LiveOrder.id)).where(LiveOrder.user_id == deployment.user_id, LiveOrder.created_at >= start, LiveOrder.status.in_(active_statuses))
        )).scalar() or 0)
        if user_count >= int(settings.max_user_demo_orders_per_day):
            return SafetyDecision(False, "User demo daily order limit reached.")
    return SafetyDecision(True)


async def check_execution_safety(
    db: AsyncSession,
    deployment: StrategyDeployment,
    signal: Optional[LiveSignal] = None,
    *,
    reversal_close_only: bool = False,
) -> SafetyDecision:
    """``reversal_close_only`` is set by the execution engine ONLY for a BUY/SELL that has opposite
    exposure to flatten while the kill switch is ON: its close legs may run, and the engine's
    pre-entry gate (``check_new_order_gate``) still refuses the new entry. Every other check here
    (deployment status, auto-trade, broker connection, platform mode flags, order caps) applies."""
    risk_reducing = reversal_close_only or (
        signal is not None and str(getattr(signal, "signal_type", "") or "").upper() == "EXIT"
    )
    mode_check = await check_platform_mode_allowed(db, deployment.mode, risk_reducing=risk_reducing)
    if not mode_check.allowed:
        return mode_check
    if deployment.status != "RUNNING":
        return SafetyDecision(False, f"Deployment is {deployment.status}")
    if not deployment.auto_trade_enabled:
        return SafetyDecision(False, "Auto trade is disabled")
    if deployment.mode in {"DEMO", "LIVE"}:
        if not deployment.broker_account_id:
            return SafetyDecision(False, f"{deployment.mode} execution requires a connected broker account.")
        broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
        if broker is None or str(broker.status or "").upper() != "CONNECTED":
            return SafetyDecision(False, f"{deployment.mode} execution requires broker account status CONNECTED.")
        if _broker_code(broker) in {"CTRADER", "CTRADER_API"}:
            if deployment.mode == "DEMO" and not bool(getattr(settings, "ctrader_demo_trading_enabled", True)):
                return SafetyDecision(False, "cTrader demo auto trading is disabled by platform configuration.")
            if deployment.mode == "LIVE" and not bool(getattr(settings, "ctrader_live_trading_enabled", False)):
                return SafetyDecision(False, "cTrader LIVE execution is disabled by platform configuration.")
            selected = _selected_ctrader_account(broker)
            if not selected:
                return SafetyDecision(False, "cTrader account selection required before broker deployment can trade.")
            account_mode = str(selected.get("account_type") or broker.mode or "").upper()
            if account_mode and account_mode != deployment.mode:
                return SafetyDecision(False, f"cTrader selected account is not {deployment.mode}.")
    limits = await check_global_order_limits(db, deployment)
    if not limits.allowed:
        return limits
    if signal is not None:
        duplicate = (await db.execute(
            select(LiveOrder.id)
            .join(LiveSignal, LiveSignal.id == LiveOrder.signal_id)
            .where(
                LiveOrder.deployment_id == deployment.id,
                LiveOrder.broker_account_id == deployment.broker_account_id,
                LiveSignal.candle_time == signal.candle_time,
                LiveSignal.signal_type == signal.signal_type,
                LiveSignal.source == signal.source,
                LiveOrder.status.in_(["FILLED", "PLACED", "PENDING", "PENDING_DEMO"]),
            )
            .limit(1)
        )).scalar_one_or_none()
        if duplicate is not None:
            return SafetyDecision(False, "Duplicate signal already executed")
    return SafetyDecision(True)


async def mark_heartbeat(db: AsyncSession, deployment: StrategyDeployment) -> None:
    deployment.last_heartbeat_at = datetime.now(timezone.utc)

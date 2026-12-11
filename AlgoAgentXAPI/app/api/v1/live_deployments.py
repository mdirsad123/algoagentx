from __future__ import annotations

from fastapi.encoders import jsonable_encoder

import logging
import os
import hashlib
import secrets
import asyncio
import json
import time as time_module
from datetime import datetime, time, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...core.redis_manager import redis_manager
from ...core.dependencies import get_current_user, get_db
from ...db.models import BrokerAccount, BrokerInstrument, BrokerOrderEvent, FundedLiveState, LiveEquityPoint, LiveExecutionTrace, LiveMarketCandle, LiveOrder, LivePosition, LivePositionManagementState, LiveSignal, LiveTradeLog, StrategyDeployment
from ...db.models.strategies import Strategy
from ...db.models.instruments import Instrument
from ...schemas.live_trading import BrokerOrderEventOut, FundedCopyFollowersUpdate, FundedFollowerSpec, FundedFollowersApply, FundedOfficialPassConfirmRequest, FundedPhaseAdvanceRequest, FundedPhaseTransitionRequest, FundedRiskPlanUpdate, LiveOrderOut, LivePositionOut, LiveSignalOut, LiveTradeLogOut, ManualDeploymentSignalIn, RunStrategyOnceIn, StrategyDeploymentCreate, StrategyDeploymentOut, StrategyDeploymentUpdate
from ...services.brokers.factory import get_broker_adapter, get_broker_code
from ...services.live.execution_engine import execute_signal
from ...services.live.copy_observability import load_copy_events, resolve_copy_status_from_events
from ...services.live.pnl_service import to_decimal, trading_day_start
from ...services.live.account_snapshot_service import snapshot_freshness, snapshot_from_metadata
from ...services.live.capital_service import get_effective_trading_capital
from ...services.live.funded_in_progress_state import (AUTO_DERIVATION_BROKERS, derivation_rule_date,
                                                       derive_in_progress_state, initialization_json, rule_window,
                                                       stage_rules)
from ...services.live.funded_guard_service import (
    add_funded_event,
    evaluate_funded_guard,
    funded_compatibility_preview,
    funded_status_payload,
    validate_funded_profile_for_user,
    validate_risk_tiers,
)
from ...services.funded_backtest.snapshots import build_profile_snapshot
from ...services.funded_backtest.rule_engine import calculate_daily_floor, calculate_max_loss_floor
from ...services.live.broker_candle_service import get_candle_snapshot, refresh_deployment_candles
from ...services.live.broker_candle_service import get_deployment_candle_history_status
from ...services.live.strategy_history_profile import resolve_live_strategy_profile
from ...services.live.history_warmup_queue import enqueue_history_warmup
from ...services.strategy_registry import resolve_strategy
from ...services.live.strategy_runner import run_strategy_for_deployment
from ...services.live.dry_test_jobs import enqueue as enqueue_dry_test, status as dry_test_status
from ...services.live.compatibility_service import run_live_compatibility_check, compatibility_failed
from ...services.live.auto_runner_service import run_deployment_if_due
from ...services.live.runner_scheduler import calculate_next_runner_at
from ...services.live.broker_sync_service import clamp_live_sync_interval, sync_copy_target_positions, sync_ctrader_deployment_via_gateway, sync_deployment_broker_state
from ...services.live.trading_safety import check_platform_mode_allowed, get_platform_trading_settings, mark_heartbeat
from ...services.live_trading.readiness_service import build_live_deployment_readiness
from ...services.live_trading.paper_position_manager import process_paper_positions_for_deployment
from ...services.live_trading.final_qa_service import build_final_live_qa, run_paper_order_test, run_demo_micro_order_test
from ...services.live.live_event_bus import LiveEventBus
from ...services.live.observer_cache import observer_key, read_observer_cache, store_observer_cache
from ...services.live.settings_validation import changed_settings, require_compatibility_evidence
from ...services.live.deployment_lock import try_deployment_xact_lock
from ...services.billing.live_subscription_gate import (
    build_live_trading_access_status,
    require_active_paid_subscription_for_funded_live_trading,
    require_active_subscription_for_live_trading,
)
from ...utils.api_response import success_response
from .live_common import (
    dump_list,
    dump_one,
    get_broker_account_or_404,
    get_deployment_or_404,
    get_deployable_strategy_or_400,
    get_published_strategy_or_400,
    is_admin,
    update_from_payload,
    user_id_from,
)

router = APIRouter()
logger = logging.getLogger(__name__)


class LiveSyncSettingsIn(BaseModel):
    interval_seconds: int | None = Field(default=None, ge=1, le=3600)

class QaOrderTestIn(BaseModel):
    side: str | None = Field(default="BUY")
    confirm_demo_micro_order: bool | None = Field(default=False)


def _execution_trace_payload(row: LiveExecutionTrace) -> dict:
    stage_fields = [
        "t0_expected_close_at", "t1_broker_event_received_at", "t2_candle_normalized_at",
        "t3_candle_db_commit_at", "t4_redis_event_published_at", "t5_strategy_event_received_at",
        "t6_strategy_started_at", "t7_strategy_finished_at", "t8_signal_persisted_at",
        "t9_execution_started_at", "t10_risk_checks_finished_at", "t11_order_request_queued_at",
        "t12_order_request_sent_at", "t13_broker_order_accepted_at", "t14_broker_fill_received_at",
        "t15_local_order_updated_at", "t16_local_position_updated_at", "t17_ui_event_published_at",
    ]
    return {
        "id": str(row.id),
        "trace_id": row.trace_id,
        "deployment_id": str(row.deployment_id),
        "broker_account_id": str(row.broker_account_id) if row.broker_account_id else None,
        "signal_id": str(row.signal_id) if row.signal_id else None,
        "order_id": str(row.order_id) if row.order_id else None,
        "candle_open_time": row.candle_open_time,
        "expected_close_at": row.expected_close_at,
        "provider": row.provider,
        "environment": row.environment,
        "symbol": row.symbol,
        "timeframe": row.timeframe,
        "source": row.source,
        "status": row.status,
        "signal_type": row.signal_type,
        "error_message": row.error_message,
        "timeline": {field: getattr(row, field) for field in stage_fields},
        "metrics": row.metrics_json or {},
        "metadata": row.metadata_json or {},
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _percentile(values: list[float], percentile: float) -> float | None:
    clean = sorted(float(value) for value in values)
    if not clean:
        return None
    if len(clean) == 1:
        return round(clean[0], 3)
    index = (len(clean) - 1) * percentile
    lower = int(index)
    upper = min(lower + 1, len(clean) - 1)
    weight = index - lower
    return round(clean[lower] * (1 - weight) + clean[upper] * weight, 3)


async def _persistent_ctrader_gateway_ready() -> bool:
    """Return quickly when the dedicated cTrader market worker is not alive.

    Worker health uses a short Redis TTL, so a missing heartbeat means there is no
    consumer available for the persistent order/snapshot gateway.  Checking it
    before publishing avoids making normal page loads wait for the full cTrader
    request timeout when the live-event containers are stopped or flags are off.
    """
    if not redis_manager.is_available or redis_manager.client is None:
        return False
    try:
        health = await LiveEventBus(redis_manager.client).get_health("live_market_worker")
    except Exception:
        return False
    return bool(health and str(health.get("status") or "").upper() in {"HEALTHY", "DEGRADED"})


async def _sync_deployment_using_configured_transport(db: AsyncSession, deployment: StrategyDeployment) -> dict:
    broker = None
    if deployment.broker_account_id:
        broker = (
            await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))
        ).scalar_one_or_none()
    if (
        broker is not None
        and get_broker_code(broker) in {"CTRADER", "CTRADER_API"}
        and settings.live_event_pipeline_enabled
        and settings.ctrader_persistent_connection_enabled
    ):
        if not await _persistent_ctrader_gateway_ready():
            raise RuntimeError(
                "Persistent cTrader market worker is offline; start live_market_worker "
                "before requesting broker refresh/reconciliation."
            )
        # Manual/summary reconciliation touches the same deployment, order and
        # position rows as the strategy worker. Use the shared deployment lock so
        # an API refresh cannot recreate the three-way deadlock seen between the
        # market event task, strategy worker and broker reconciliation. The lock is
        # non-blocking: callers can retry after the current candle cycle commits.
        if not await try_deployment_xact_lock(db, deployment.id):
            raise RuntimeError("Deployment is busy processing a live candle; retry broker sync shortly.")
        return await sync_ctrader_deployment_via_gateway(db, deployment.id)
    return await sync_deployment_broker_state(db, deployment.id)



def _ensure_tradingview_secret(row: StrategyDeployment) -> None:
    if not row.tradingview_secret:
        row.tradingview_secret = secrets.token_urlsafe(32)


def _dec(value: object, default: str = "0") -> Decimal:
    return to_decimal(value, default)


def _as_money(value: object | None) -> Decimal | None:
    if value is None:
        return None
    return _dec(value)


def _parse_snapshot_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _account_financial_view(row: BrokerAccount, meta: dict, last_test: dict) -> dict:
    """Balance/equity with their real broker timestamp and source (shared with the Brokers API)."""
    from ...services.live.account_snapshot_service import account_financial_view
    return account_financial_view(get_broker_code(row), meta, last_test)


def _broker_safe(row: BrokerAccount | None) -> dict | None:
    if row is None:
        return None
    meta = row.metadata_json or {}
    last_test = meta.get("last_test") if isinstance(meta, dict) else {}
    if not isinstance(last_test, dict):
        last_test = {}
    financial = _account_financial_view(row, meta if isinstance(meta, dict) else {}, last_test)
    return {
        "id": str(row.id),
        "broker_account_id": str(row.id),
        "broker_name": row.broker_name,
        "account_label": row.account_label,
        "mode": row.mode,
        "status": row.status,
        "login_id": row.login_id,
        "server_name": row.server_name or last_test.get("server"),
        **financial,
        "currency": financial.get("currency") or last_test.get("currency"),
        "last_connected_at": row.last_connected_at,
        "broker_code": row.broker_code,
        "selected_account": _selected_ctrader_account(row),
    }




async def _deployment_currency(db: AsyncSession, row: StrategyDeployment, broker: dict | None) -> str:
    broker_currency = broker.get("currency") if isinstance(broker, dict) else None
    if broker_currency:
        return str(broker_currency).upper()

    instrument_row = (await db.execute(
        select(Instrument.account_currency)
        .where(Instrument.symbol == row.instrument)
        .order_by(Instrument.is_active.desc(), Instrument.updated_at.desc().nullslast())
        .limit(1)
    )).scalar_one_or_none()
    if instrument_row:
        return str(instrument_row).upper()

    for attr in ("account_currency", "currency"):
        value = getattr(row, attr, None)
        if value:
            return str(value).upper()
    return "USD"

def _selected_ctrader_account(row: BrokerAccount | None) -> dict | None:
    meta = getattr(row, "metadata_json", None) or {}
    selected = meta.get("ctrader_selected_account") if isinstance(meta, dict) else None
    return selected if isinstance(selected, dict) else None

def _is_ctrader(row: BrokerAccount | None) -> bool:
    return str((getattr(row, "broker_code", None) or getattr(row, "broker_name", None) or "")).upper() in {"CTRADER", "CTRADER_API"}


def _broker_code_value(row: BrokerAccount | None) -> str:
    return str((getattr(row, "broker_code", None) or getattr(row, "broker_name", None) or "")).upper()


def _is_upstox(row: BrokerAccount | None) -> bool:
    return _broker_code_value(row) == "UPSTOX"


def _is_indian_market(instrument_row: Instrument | None, exchange: str | None = None, segment: str | None = None) -> bool:
    values = [exchange, segment]
    if instrument_row is not None:
        values.extend([instrument_row.exchange, instrument_row.market, instrument_row.asset_class, instrument_row.instrument_type])
    return any("INDIAN" in str(v or "").upper() or str(v or "").upper() in {"NSE", "NSE_EQ", "NSE_FO", "BSE", "BSE_EQ"} for v in values)


async def _instrument_row_for_symbol(db: AsyncSession, symbol: str | None) -> Instrument | None:
    if not symbol:
        return None
    return (await db.execute(
        select(Instrument)
        .where(Instrument.symbol == str(symbol).strip())
        .order_by(Instrument.is_active.desc(), Instrument.updated_at.desc().nullslast())
        .limit(1)
    )).scalar_one_or_none()


async def _resolve_and_validate_broker_mapping(db: AsyncSession, values: dict, broker: BrokerAccount | None) -> None:
    symbol = str(values.get("instrument") or "").strip()
    if not symbol:
        raise HTTPException(status_code=400, detail="Instrument is required.")
    instrument_row = await _instrument_row_for_symbol(db, symbol)
    if instrument_row is not None:
        values["instrument"] = instrument_row.symbol
        values["exchange"] = values.get("exchange") or instrument_row.exchange
        values["segment"] = values.get("segment") or instrument_row.market or instrument_row.asset_class
        resolved_symbol = values.get("broker_symbol") or values.get("instrument_key") or instrument_row.broker_symbol or instrument_row.symbol
        values["broker_symbol"] = values.get("broker_symbol") or resolved_symbol
        values["instrument_key"] = values.get("instrument_key") or resolved_symbol
    else:
        values["broker_symbol"] = values.get("broker_symbol") or symbol
        values["instrument_key"] = values.get("instrument_key") or values.get("broker_symbol") or symbol

    broker_code = _broker_code_value(broker)
    is_indian = _is_indian_market(instrument_row, values.get("exchange"), values.get("segment"))
    if broker_code == "UPSTOX" or is_indian:
        if not str(values.get("instrument_key") or "").strip():
            raise HTTPException(status_code=400, detail="Instrument key is required for this broker/instrument.")
        if not str(values.get("exchange") or "").strip() or not str(values.get("segment") or "").strip():
            raise HTTPException(status_code=400, detail="Exchange and segment are required for Indian/Upstox instruments.")
    elif broker_code in {"MT5", "MT5_AGENT", "CTRADER", "CTRADER_API"}:
        if not str(values.get("broker_symbol") or values.get("instrument_key") or "").strip():
            raise HTTPException(status_code=400, detail="Broker symbol is required for this broker/instrument.")


def _strategy_name(row: StrategyDeployment) -> str:
    strategy = getattr(row, "strategy", None)
    return getattr(strategy, "name", None) or row.strategy_id


async def _validate_broker_for_user(db: AsyncSession, broker_account_id: UUID | None, current_user: dict, mode: str | None = None, instrument: str | None = None, broker_symbol: str | None = None, instrument_key: str | None = None) -> None:
    if broker_account_id is None:
        return
    broker = await get_broker_account_or_404(db, broker_account_id, current_user)
    if str(mode or "").upper() == "LIVE" and _is_ctrader(broker) and not bool(getattr(settings, "ctrader_live_trading_enabled", False)):
        raise HTTPException(status_code=400, detail="cTrader LIVE execution is disabled by platform configuration.")
    if str(mode or "").upper() in {"DEMO", "LIVE"} and _is_ctrader(broker):
        if str(mode or "").upper() == "DEMO" and not bool(getattr(settings, "ctrader_demo_trading_enabled", True)):
            raise HTTPException(status_code=400, detail="cTrader demo trading is disabled by platform configuration.")
        if str(broker.status or "").upper() != "CONNECTED":
            raise HTTPException(status_code=400, detail="cTrader broker account must be CONNECTED before creating a demo deployment.")
        selected = _selected_ctrader_account(broker)
        if not selected:
            raise HTTPException(status_code=400, detail="Select a cTrader trading account before creating a demo deployment.")
        account_mode = str(selected.get("account_type") or broker.mode or "").upper()
        requested_mode = str(mode or "").upper()
        if requested_mode == "LIVE" and not bool(getattr(settings, "ctrader_live_trading_enabled", False)):
            raise HTTPException(status_code=400, detail="cTrader LIVE execution is disabled by platform configuration.")
        if account_mode and account_mode != requested_mode:
            raise HTTPException(status_code=400, detail=f"cTrader selected account is not {requested_mode}.")
        symbol = str(broker_symbol or instrument_key or instrument or "").strip().upper()
        if not symbol:
            raise HTTPException(status_code=400, detail="cTrader deployment requires broker symbol or instrument.")
        meta = broker.metadata_json or {}
        symbols_preview = meta.get("ctrader_symbols_preview") if isinstance(meta, dict) else []
        has_preview_match = any(str((item or {}).get("symbol_name") or (item or {}).get("trading_symbol") or (item or {}).get("symbol") or "").upper() == symbol for item in symbols_preview if isinstance(item, dict))
        has_db_mapping = (await db.execute(select(BrokerInstrument.id).where(BrokerInstrument.broker_provider_code == "CTRADER", BrokerInstrument.is_active == True, ((BrokerInstrument.trading_symbol == symbol) | (BrokerInstrument.instrument_key == symbol))).limit(1))).scalar_one_or_none() is not None
        if not (has_preview_match or has_db_mapping):
            # Do not hard-block old symbols when sync bridge is not configured; log/metadata still tells user to sync symbols.
            return


def _funded_broker_equity(info: dict) -> Any:
    """Funded-only: TradeLocker exposes no 'equity' column; its verified equity is 'account_equity'
    (projectedBalance = balance + openGrossPnL), the same fallback the funded account state uses.
    Standard paths keep reading 'equity' unchanged."""
    return info.get("equity") if info.get("equity") is not None else info.get("account_equity")


async def _fresh_funded_broker_info(broker: BrokerAccount, db: AsyncSession, expected_currency: str) -> dict:
    """Read fresh broker capital for a funded lifecycle action.

    Funded lifecycle transitions never trust deployment fallback capital or a generic
    database update timestamp. A real adapter account-info read must supply positive
    balance/equity and the profile currency.
    """
    try:
        adapter = get_broker_adapter(broker, db)
        info = await adapter.get_account_info() if hasattr(adapter, "get_account_info") else {}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Funded broker compatibility check failed: {exc}") from exc
    if not isinstance(info, dict) or not info.get("connected"):
        message = (info or {}).get("message") if isinstance(info, dict) else None
        raise HTTPException(status_code=400, detail=str(message or "Funded broker is not connected."))
    balance = _dec(info.get("balance"), "0")
    equity = _dec(_funded_broker_equity(info), "0")
    currency = str(info.get("currency") or "").upper()
    if balance <= 0 or equity <= 0:
        raise HTTPException(status_code=400, detail="FUNDED deployment requires valid positive broker balance and equity. Fallback deployment capital is not allowed.")
    expected = str(expected_currency or "USD").upper()
    if not currency or currency != expected:
        raise HTTPException(status_code=400, detail=f"Broker currency {currency or 'UNKNOWN'} does not match funded profile currency {expected}.")
    now_sync = datetime.now(timezone.utc)
    broker.last_connected_at = now_sync
    broker.metadata_json = {**(broker.metadata_json or {}), "last_test": {
        "connected": True, "message": info.get("message"), "account_login": info.get("account_login"),
        "server": info.get("server"), "balance": str(info.get("balance")),
        "equity": str(info.get("equity")) if info.get("equity") is not None else None,
        "free_margin": str(info.get("free_margin")) if info.get("free_margin") is not None else None,
        "currency": currency, "synced_at": now_sync.isoformat(),
    }}
    return {"balance": balance, "equity": equity, "currency": currency, "raw": info}


def _validate_safe_deployment_values(values: dict, current: StrategyDeployment | None = None) -> None:
    merged = {}
    if current is not None:
        for key in ["capital", "risk_per_trade", "rr_ratio", "price_risk_pct", "max_daily_loss", "max_trades_per_day", "max_open_positions", "mt5_demo_max_lot"]:
            merged[key] = getattr(current, key, None)
    merged.update(values)
    def dec(key: str, default: str = "0") -> Decimal:
        return _dec(merged.get(key), default)
    if "capital" in merged and merged.get("capital") is not None and dec("capital") <= 0:
        raise HTTPException(status_code=400, detail="Capital must be greater than 0.")
    if "risk_per_trade" in merged:
        risk = dec("risk_per_trade")
        if risk <= 0:
            raise HTTPException(status_code=400, detail="Risk per trade must be greater than 0%.")
        if risk > Decimal("0.10"):
            raise HTTPException(status_code=400, detail="Risk per trade cannot be more than 10%.")
    if "rr_ratio" in merged and dec("rr_ratio") <= 0:
        raise HTTPException(status_code=400, detail="RR ratio must be greater than 0.")
    if "price_risk_pct" in merged and dec("price_risk_pct") <= 0:
        raise HTTPException(status_code=400, detail="Fixed price risk percent must be greater than 0.")
    if "max_daily_loss" in merged and merged.get("max_daily_loss") is not None and dec("max_daily_loss") < 0:
        raise HTTPException(status_code=400, detail="Max daily loss cannot be negative.")
    if "max_trades_per_day" in merged and merged.get("max_trades_per_day") is not None and int(merged.get("max_trades_per_day")) < 1:
        raise HTTPException(status_code=400, detail="Max trades per day must be at least 1 when enabled.")
    if "max_open_positions" in merged and int(merged.get("max_open_positions") or 0) < 1:
        raise HTTPException(status_code=400, detail="Max open positions must be at least 1.")
    if merged.get("mt5_demo_max_lot") is not None and dec("mt5_demo_max_lot") <= 0:
        raise HTTPException(status_code=400, detail="Broker max lot must be greater than 0.")


async def _guard_running_deployment_update(db: AsyncSession, row: StrategyDeployment, values: dict) -> None:
    if str(row.status or "").upper() != "RUNNING":
        return
    locked = {"strategy_id", "instrument", "timeframe", "broker_account_id", "mode", "quantity_mode"}
    changed = [key for key in locked if key in values and str(values.get(key)) != str(getattr(row, key, None))]
    if changed:
        raise HTTPException(status_code=400, detail="Stop this deployment first or clone it with new settings.")
    if "risk_per_trade" in values and _dec(values.get("risk_per_trade")) != _dec(getattr(row, "risk_per_trade", None)):
        open_count = int((await db.execute(select(func.count(LivePosition.id)).where(LivePosition.deployment_id == row.id, LivePosition.status == "OPEN"))).scalar() or 0)
        if open_count > 0:
            raise HTTPException(status_code=400, detail="Risk percent cannot be changed while an open position exists. Close or stop first.")

async def _write_log(db: AsyncSession, deployment: StrategyDeployment, event_type: str, message: str, level: str = "INFO", metadata: dict | None = None) -> None:
    db.add(LiveTradeLog(
        deployment_id=deployment.id,
        user_id=deployment.user_id,
        event_type=event_type,
        level=level,
        message=message,
        metadata_json=metadata or {"status": deployment.status, "mode": deployment.mode},
    ))


async def _recent(db: AsyncSession, model, deployment_id: UUID, limit: int = 20):
    result = await db.execute(select(model).where(model.deployment_id == deployment_id).order_by(model.created_at.desc()).limit(limit))
    return list(result.scalars().all())


def _symbol_key(value: object) -> str:
    return str(value or "").strip().upper().replace(".", "").replace("_", "").replace("-", "")


def _symbols_match(requested: object, actual: object) -> bool:
    req = _symbol_key(requested)
    act = _symbol_key(actual)
    if not req or not act:
        return False
    return act == req or act.startswith(req) or req.startswith(act)


def _mt5_position_side(position: dict) -> str:
    try:
        return "LONG" if int(position.get("type", 0)) == 0 else "SHORT"
    except Exception:
        return "LONG"


def _mt5_position_time(position: dict) -> datetime:
    value = position.get("time") or position.get("time_msc")
    try:
        if value is not None:
            ivalue = int(value)
            if ivalue > 10_000_000_000:
                ivalue = int(ivalue / 1000)
            return datetime.fromtimestamp(ivalue, tz=timezone.utc)
    except Exception:
        pass
    return datetime.now(timezone.utc)


async def _refresh_demo_broker_state(db: AsyncSession, row: StrategyDeployment, broker_row: BrokerAccount | None) -> dict | None:
    """Refresh DEMO account/position/PnL from brokers that support position sync."""
    if row.mode not in {"DEMO", "LIVE"} or broker_row is None or broker_row.status != "CONNECTED":
        return None
    broker_code = get_broker_code(broker_row)
    if broker_code not in {"MT5", "UPSTOX"}:
        return None

    adapter = get_broker_adapter(broker_row, db)
    account_info = await adapter.get_account_info()
    if account_info.get("connected"):
        broker_row.last_connected_at = datetime.now(timezone.utc)
        broker_row.status = "CONNECTED"
        broker_row.metadata_json = {
            **(broker_row.metadata_json or {}),
            "last_test": {
                "connected": True,
                "message": account_info.get("message"),
                "account_login": account_info.get("account_login"),
                "server": account_info.get("server"),
                "balance": str(account_info.get("balance")) if account_info.get("balance") is not None else None,
                "equity": str(account_info.get("equity")) if account_info.get("equity") is not None else None,
                "free_margin": str(account_info.get("free_margin")) if account_info.get("free_margin") is not None else None,
                "used_margin": str(account_info.get("used_margin")) if account_info.get("used_margin") is not None else None,
                "currency": account_info.get("currency"),
                "warning": account_info.get("warning"),
                # MT5 values come from the agent heartbeat: keep its real time.
                "synced_at": account_info.get("snapshot_at") or datetime.now(timezone.utc).isoformat(),
            },
            "safe_message": account_info.get("warning") or account_info.get("message"),
            "provider": broker_row.broker_name,
        }

    if broker_code == "UPSTOX":
        upstox_metrics = await _sync_upstox_broker_state(db, row, broker_row)
        raw_positions = (upstox_metrics or {}).get("position_rows") or []
        unrealized = sum((_dec((p or {}).get("pnl") or (p or {}).get("unrealised") or (p or {}).get("unrealized_pnl"), "0") for p in raw_positions if isinstance(p, dict)), Decimal("0"))
        await _write_log(db, row, "BROKER_PNL_SYNCED", "Upstox broker funds/positions synced", "INFO", {
            "unrealized_pnl": str(unrealized),
            "today_pnl": str(unrealized),
            "positions_count": len(raw_positions),
            "source": "UPSTOX_POSITIONS_AND_FUNDS",
            "funds_warning": account_info.get("warning"),
        })
        await db.flush()
        return {
            "account_info": account_info,
            "open_positions_count": len(raw_positions),
            "unrealized_pnl": unrealized,
            "realized_pnl": Decimal("0"),
            "today_pnl": unrealized,
            "position_rows": raw_positions,
            "deals_pnl": {"realized_pnl": "0", "deal_count": 0},
            "broker_pnl_source": "UPSTOX_POSITIONS_AND_FUNDS",
        }

    raw_positions = []
    if hasattr(adapter, "get_positions"):
        try:
            raw_positions = await adapter.get_positions(getattr(row, "broker_symbol", None) or row.instrument)
        except TypeError:
            raw_positions = await adapter.get_positions()
    raw_positions = [p for p in (raw_positions or []) if isinstance(p, dict) and not (p.get("success") is False)]

    today_start, day_boundary = trading_day_start(broker_row)
    deals_pnl = {"realized_pnl": "0", "deal_count": 0}
    if hasattr(adapter, "get_deals_pnl"):
        deals_pnl = await adapter.get_deals_pnl(getattr(row, "broker_symbol", None) or row.instrument, since=today_start)

    db_open_positions = (await db.execute(
        select(LivePosition).where(LivePosition.deployment_id == row.id, LivePosition.status == "OPEN")
    )).scalars().all()
    matched_db_ids: set[str] = set()
    changed = False

    for broker_pos in raw_positions:
        actual_symbol = str(broker_pos.get("symbol") or row.instrument)
        broker_position_id = str(broker_pos.get("ticket") or broker_pos.get("position_id") or broker_pos.get("identifier") or "") or None
        broker_opened_at = _mt5_position_time(broker_pos)
        broker_opened_at_raw = str(broker_pos.get("time") or broker_pos.get("time_msc") or "") or None
        side = _mt5_position_side(broker_pos)
        qty = _dec(broker_pos.get("volume"), "0")
        avg_entry = _dec(broker_pos.get("price_open"), "0")
        current_price = _dec(broker_pos.get("price_current"), str(avg_entry))
        profit = _dec(broker_pos.get("profit"), "0")
        sl = _as_money(broker_pos.get("sl"))
        tp = _as_money(broker_pos.get("tp"))

        existing = None
        if broker_position_id:
            existing = next((p for p in db_open_positions if str(p.id) not in matched_db_ids and str(getattr(p, "broker_position_id", "") or "") == broker_position_id), None)
        if existing is None:
            existing = next((p for p in db_open_positions if str(p.id) not in matched_db_ids and p.side == side and _symbols_match(p.symbol, actual_symbol) and not getattr(p, "broker_position_id", None)), None)
        if existing is None:
            existing = LivePosition(
                deployment_id=row.id,
                user_id=row.user_id,
                broker_account_id=row.broker_account_id,
                broker_position_id=broker_position_id,
                broker_opened_at=broker_opened_at,
                broker_opened_at_raw=broker_opened_at_raw,
                symbol=actual_symbol,
                side=side,
                qty=qty,
                avg_entry_price=avg_entry,
                current_price=current_price,
                stop_loss=sl,
                target=tp,
                unrealized_pnl=profit,
                realized_pnl=Decimal("0"),
                status="OPEN",
                opened_at=broker_opened_at,
            )
            db.add(existing)
            await db.flush()
            db_open_positions.append(existing)
            changed = True
        else:
            for field, value in {
                "symbol": actual_symbol,
                "broker_account_id": row.broker_account_id,
                "broker_position_id": broker_position_id or getattr(existing, "broker_position_id", None),
                "broker_opened_at": broker_opened_at,
                "broker_opened_at_raw": broker_opened_at_raw,
                "qty": qty,
                "avg_entry_price": avg_entry,
                "current_price": current_price,
                "stop_loss": sl,
                "target": tp,
                "unrealized_pnl": profit,
            }.items():
                if getattr(existing, field) != value:
                    setattr(existing, field, value)
                    changed = True
        matched_db_ids.add(str(existing.id))

    now = datetime.now(timezone.utc)
    for db_pos in db_open_positions:
        if str(db_pos.id) not in matched_db_ids:
            db_pos.status = "CLOSED"
            db_pos.closed_at = db_pos.closed_at or now
            db_pos.unrealized_pnl = Decimal("0")
            changed = True

    if changed:
        await _write_log(db, row, "BROKER_POSITION_SYNCED", f"MT5 {row.mode} positions synced from broker", "INFO", {"broker_open_positions": len(raw_positions), "symbol": row.instrument})
        await db.flush()

    unrealized = sum((_dec(p.get("profit"), "0") for p in raw_positions), Decimal("0"))
    realized = _dec(deals_pnl.get("realized_pnl"), "0") if isinstance(deals_pnl, dict) else Decimal("0")
    today_pnl = realized + unrealized
    if get_broker_code(broker_row) == "MT5":
        await _write_log(db, row, "BROKER_PNL_SYNCED", "MT5 broker PnL synced", "INFO", {
            "unrealized_pnl": str(unrealized),
            "today_realized_pnl": str(realized),
            "today_pnl": str(today_pnl),
            "deal_count": int(deals_pnl.get("deal_count") or 0) if isinstance(deals_pnl, dict) else 0,
            "positions_count": len(raw_positions),
            "source": "MT5_AGENT_POSITIONS_AND_DEALS",
        })
        await db.flush()
    # Flush only; committing here expires async ORM rows and can trigger MissingGreenlet in summary.
    await db.flush()
    return {
        "account_info": account_info,
        "open_positions_count": len(raw_positions),
        "unrealized_pnl": unrealized,
        "realized_pnl": realized,
        "today_pnl": today_pnl,
        "position_rows": raw_positions,
        "deals_pnl": deals_pnl,
        "pnl_day_boundary": day_boundary,
        "broker_pnl_source": "MT5_AGENT_POSITIONS_AND_DEALS" if get_broker_code(broker_row) == "MT5" else "BROKER_POSITIONS",
    }


async def _sync_upstox_broker_state(db: AsyncSession, row: StrategyDeployment, broker_row: BrokerAccount | None) -> dict | None:
    if row.mode not in {"DEMO", "LIVE"} or broker_row is None or broker_row.status != "CONNECTED" or get_broker_code(broker_row) != "UPSTOX":
        return None
    adapter = get_broker_adapter(broker_row, db)
    account_info = await adapter.get_account_info() if hasattr(adapter, "get_account_info") else None
    meta = broker_row.metadata_json if isinstance(broker_row.metadata_json, dict) else {}
    if isinstance(account_info, dict):
        meta = {**meta, "last_test": account_info, "upstox_account_info": account_info}
        broker_row.metadata_json = meta
    raw_orders = await adapter.get_orders() if hasattr(adapter, "get_orders") else []
    raw_positions = await adapter.get_positions() if hasattr(adapter, "get_positions") else []
    if raw_orders and isinstance(raw_orders[0], dict) and raw_orders[0].get("success") is False:
        await _write_log(db, row, "UPSTOX_SYNC_WARNING", raw_orders[0].get("message") or "Could not fetch Upstox orders", "WARNING")
        raw_orders = []
    if raw_positions and isinstance(raw_positions[0], dict) and raw_positions[0].get("success") is False:
        await _write_log(db, row, "UPSTOX_SYNC_WARNING", raw_positions[0].get("message") or "Could not fetch Upstox positions", "WARNING")
        raw_positions = []

    def norm_status(value: object) -> str:
        v = str(value or "").lower()
        if v in {"complete", "completed", "filled"}: return "FILLED"
        if v in {"cancelled", "canceled"}: return "CANCELLED"
        if v in {"rejected", "failed"}: return "REJECTED"
        if v: return "PLACED"
        return "PENDING"

    changed = False
    for broker_order in raw_orders:
        if not isinstance(broker_order, dict):
            continue
        broker_order_id = str(broker_order.get("order_id") or broker_order.get("orderId") or "")
        if not broker_order_id:
            continue
        existing = (await db.execute(select(LiveOrder).where(LiveOrder.deployment_id == row.id, LiveOrder.broker_order_id == broker_order_id))).scalar_one_or_none()
        if existing is not None:
            existing.status = norm_status(broker_order.get("status") or broker_order.get("order_status"))
            if broker_order.get("average_price") not in (None, ""):
                existing.executed_price = _dec(broker_order.get("average_price"), str(existing.executed_price or existing.entry_price or 0))
            existing.raw_response = {**(existing.raw_response or {}), "broker_sync": broker_order}
            changed = True

    db_open_positions = (await db.execute(select(LivePosition).where(LivePosition.deployment_id == row.id, LivePosition.status == "OPEN"))).scalars().all()
    matched: set[str] = set()
    for pos in raw_positions:
        if not isinstance(pos, dict):
            continue
        qty = _dec(pos.get("quantity") or pos.get("net_quantity") or pos.get("day_buy_quantity") or 0, "0")
        if qty == 0:
            continue
        instrument_key = str(pos.get("instrument_token") or pos.get("instrument_key") or pos.get("tradingsymbol") or row.instrument_key or row.instrument)
        side = "LONG" if qty > 0 else "SHORT"
        qty_abs = abs(qty)
        avg = _dec(pos.get("average_price") or pos.get("buy_price") or pos.get("sell_price") or 0, "0")
        ltp = _dec(pos.get("last_price") or pos.get("ltp") or avg, str(avg))
        pnl = _dec(pos.get("pnl") or pos.get("unrealised") or pos.get("unrealized_pnl") or 0, "0")
        existing = next((p for p in db_open_positions if str(p.id) not in matched and _symbols_match(p.symbol, instrument_key) and p.side == side), None)
        if existing is None:
            existing = LivePosition(deployment_id=row.id, user_id=row.user_id, broker_account_id=row.broker_account_id, symbol=instrument_key, side=side, qty=qty_abs, avg_entry_price=avg, current_price=ltp, unrealized_pnl=pnl, realized_pnl=Decimal("0"), status="OPEN", opened_at=datetime.now(timezone.utc))
            db.add(existing)
            await db.flush()
            db_open_positions.append(existing)
        else:
            existing.qty = qty_abs
            existing.avg_entry_price = avg
            existing.current_price = ltp
            existing.unrealized_pnl = pnl
            existing.broker_account_id = row.broker_account_id
        matched.add(str(existing.id))
        changed = True

    def dec_value(value: object) -> Decimal:
        return _dec(value, "0") if value not in (None, "") else Decimal("0")

    unrealized_pnl = sum((dec_value((p or {}).get("unrealised") or (p or {}).get("unrealized") or (p or {}).get("unrealized_pnl")) for p in raw_positions if isinstance(p, dict)), Decimal("0"))
    realized_pnl = sum((dec_value((p or {}).get("realised") or (p or {}).get("realized") or (p or {}).get("realized_pnl")) for p in raw_positions if isinstance(p, dict)), Decimal("0"))
    pnl_values = [dec_value((p or {}).get("pnl")) for p in raw_positions if isinstance(p, dict) and (p or {}).get("pnl") not in (None, "")]
    today_pnl = sum(pnl_values, Decimal("0")) if pnl_values else realized_pnl + unrealized_pnl

    if changed or isinstance(account_info, dict):
        await _write_log(db, row, "UPSTOX_BROKER_SYNCED", "Upstox broker orders/positions/account synced", "INFO", {"orders": len(raw_orders), "positions": len(raw_positions), "account_warning": (account_info or {}).get("warning") if isinstance(account_info, dict) else None})
        await db.flush()
    return {
        "account_info": account_info,
        "orders_count": len(raw_orders),
        "positions_count": len(raw_positions),
        "open_positions_count": len([p for p in raw_positions if isinstance(p, dict) and _dec(p.get("quantity") or p.get("net_quantity") or 0, "0") != 0]),
        "unrealized_pnl": unrealized_pnl,
        "realized_pnl": realized_pnl,
        "today_pnl": today_pnl,
        "position_rows": raw_positions,
        "broker_pnl_source": "UPSTOX_POSITIONS",
    }


async def _summary(db: AsyncSession, row: StrategyDeployment, refresh_broker: bool = True) -> dict:
    deployment_id = row.id
    deployment_user_id = row.user_id
    deployment_mode = row.mode
    deployment_instrument = row.instrument
    deployment_broker_symbol = getattr(row, "broker_symbol", None)
    deployment_instrument_key = getattr(row, "instrument_key", None)
    deployment_broker_account_id = row.broker_account_id
    deployment_capital = row.capital
    day_start = datetime.combine(datetime.now(timezone.utc).date(), time.min, tzinfo=timezone.utc)
    day_boundary = "UTC:PLATFORM_DEFAULT"

    broker = None
    broker_row = None
    broker_metrics = None
    broker_sync_warning = None
    if deployment_broker_account_id:
        broker_row = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment_broker_account_id))).scalar_one_or_none()
        broker = _broker_safe(broker_row)
        day_start, day_boundary = trading_day_start(broker_row)
        if refresh_broker:
            try:
                broker_code = get_broker_code(broker_row) if broker_row is not None else ""
                if broker_code in {"CTRADER", "CTRADER_API"}:
                    sync_result = await _sync_deployment_using_configured_transport(db, row)
                    row = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == deployment_id))).scalar_one_or_none() or row
                    broker_row = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment_broker_account_id))).scalar_one_or_none()
                    broker = _broker_safe(broker_row)
                    broker_metrics = {
                        "open_positions_count": int(sync_result.get("open_positions_count") or 0),
                        "unrealized_pnl": sync_result.get("unrealized_pnl") or "0",
                        "realized_pnl": sync_result.get("realized_pnl") or "0",
                        "today_pnl": str(_dec(sync_result.get("realized_pnl"), "0") + _dec(sync_result.get("unrealized_pnl"), "0")),
                        "broker_pnl_source": "CTRADER_OPEN_API_POSITIONS",
                    }
                else:
                    broker_metrics = await _refresh_demo_broker_state(db, row, broker_row)
                    if broker_metrics is not None and broker_row is not None:
                        broker = _broker_safe(broker_row)
            except Exception as exc:
                await db.rollback()
                # A broker refresh is best-effort for the page summary.  Rollback expires
                # ORM objects; always re-load them explicitly before reading attributes.
                # This also closes the delete-vs-refresh race that previously produced
                # SQLAlchemy MissingGreenlet from an expired/deleted deployment object.
                logger.warning("Live deployment broker refresh skipped for %s: %s", deployment_id, exc)
                broker_sync_warning = str(exc)
                row = (
                    await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == deployment_id))
                ).scalar_one_or_none()
                if row is None:
                    raise HTTPException(status_code=404, detail="Live deployment not found")
                broker_row = (
                    await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment_broker_account_id))
                ).scalar_one_or_none()
                broker = _broker_safe(broker_row)

    # Deployment headline metrics represent the PRIMARY account only. Copy orders
    # are execution replicas of the same strategy signal and must not inflate
    # Orders Today, max-trades checks, primary PnL, or primary open-position UI.
    primary_position_filters = [LivePosition.deployment_id == deployment_id]
    primary_order_filters = [LiveOrder.deployment_id == deployment_id]
    primary_entry_order_filters = [LiveOrder.deployment_id == deployment_id, LiveOrder.action == "ENTRY"]
    if deployment_broker_account_id is not None:
        primary_position_filters.append(LivePosition.broker_account_id == deployment_broker_account_id)
        primary_order_filters.append(LiveOrder.broker_account_id == deployment_broker_account_id)
        primary_entry_order_filters.append(LiveOrder.broker_account_id == deployment_broker_account_id)

    realized = _dec((await db.execute(
        select(func.coalesce(func.sum(LivePosition.realized_pnl), 0)).where(*primary_position_filters)
    )).scalar())
    unrealized = _dec((await db.execute(
        select(func.coalesce(func.sum(LivePosition.unrealized_pnl), 0)).where(*primary_position_filters, LivePosition.status == "OPEN")
    )).scalar())
    today_realized_pnl = _dec((await db.execute(
        select(func.coalesce(func.sum(LivePosition.realized_pnl), 0)).where(*primary_position_filters, LivePosition.closed_at >= day_start)
    )).scalar())
    today_unrealized_pnl = unrealized
    today_pnl = today_realized_pnl + today_unrealized_pnl
    open_positions_count = int((await db.execute(
        select(func.count(LivePosition.id)).where(*primary_position_filters, LivePosition.status == "OPEN")
    )).scalar() or 0)
    orders_count_today = int((await db.execute(
        select(func.count(LiveOrder.id)).where(*primary_entry_order_filters, LiveOrder.created_at >= day_start)
    )).scalar() or 0)
    copy_orders_count_today = int((await db.execute(
        select(func.count(LiveOrder.id)).where(
            LiveOrder.deployment_id == deployment_id,
            LiveOrder.action == "ENTRY",
            LiveOrder.created_at >= day_start,
            LiveOrder.broker_account_id.is_not(None),
            LiveOrder.broker_account_id != deployment_broker_account_id,
        )
    )).scalar() or 0) if deployment_broker_account_id is not None else 0
    tradeable_signal_filter = LiveSignal.signal_type.in_(["BUY", "SELL", "EXIT"])
    signals_count_today = int((await db.execute(select(func.count(LiveSignal.id)).where(LiveSignal.deployment_id == deployment_id, LiveSignal.created_at >= day_start, tradeable_signal_filter))).scalar() or 0)
    total_orders = int((await db.execute(select(func.count(LiveOrder.id)).where(*primary_entry_order_filters))).scalar() or 0)
    total_signals = int((await db.execute(select(func.count(LiveSignal.id)).where(LiveSignal.deployment_id == deployment_id, tradeable_signal_filter))).scalar() or 0)

    latest_equity = (await db.execute(select(LiveEquityPoint.equity).where(LiveEquityPoint.deployment_id == deployment_id).order_by(LiveEquityPoint.timestamp.desc()).limit(1))).scalar_one_or_none()
    equity = _dec(latest_equity, str(_dec(deployment_capital, "100000") + realized + unrealized))

    latest_signal = (await db.execute(select(LiveSignal).where(LiveSignal.deployment_id == deployment_id, tradeable_signal_filter).order_by(LiveSignal.created_at.desc()).limit(1))).scalar_one_or_none()
    latest_order = (await db.execute(
        select(LiveOrder).where(*primary_order_filters).order_by(LiveOrder.created_at.desc()).limit(1)
    )).scalar_one_or_none()
    open_positions = (await db.execute(
        select(LivePosition).where(*primary_position_filters, LivePosition.status == "OPEN").order_by(LivePosition.opened_at.desc()).limit(20)
    )).scalars().all()
    recent_orders = (await db.execute(
        select(LiveOrder).where(*primary_order_filters).order_by(LiveOrder.created_at.desc()).limit(20)
    )).scalars().all()
    management_rows = (await db.execute(
        select(LivePositionManagementState).where(LivePositionManagementState.live_position_id.in_([p.id for p in open_positions] or [UUID(int=0)]))
    )).scalars().all()
    management_by_position = {str(m.live_position_id): m for m in management_rows}
    open_position_payloads = []
    for p in open_positions:
        item = LivePositionOut.model_validate(p).model_dump(mode="json")
        m = management_by_position.get(str(p.id))
        if m is not None:
            item.update({
                "partial_exit_enabled": bool(m.partial_exit_enabled),
                "partial_exit_at_r": m.partial_exit_at_r,
                "partial_exit_percent": m.partial_exit_percent,
                "partial_status": m.partial_status,
                "partial_trigger_price": m.partial_trigger_price,
                "planned_runner_size": m.planned_runner_size,
                "planned_close_size": m.planned_close_size,
                "managed_by": "Live Position Manager",
            })
        else:
            item.update({"partial_exit_enabled": False, "partial_status": "DISABLED", "managed_by": "Broker SL/TP Sync"})
        open_position_payloads.append(item)

    copy_position_rows = []
    if deployment_broker_account_id is not None:
        copy_position_rows = (await db.execute(
            select(LivePosition, BrokerAccount)
            .join(BrokerAccount, BrokerAccount.id == LivePosition.broker_account_id, isouter=True)
            .where(
                LivePosition.deployment_id == deployment_id,
                LivePosition.status == "OPEN",
                LivePosition.broker_account_id.is_not(None),
                LivePosition.broker_account_id != deployment_broker_account_id,
            )
            .order_by(LivePosition.opened_at.desc())
            .limit(50)
        )).all()
    copy_position_ids = [p.id for p, _broker in copy_position_rows]
    copy_management_rows = (await db.execute(
        select(LivePositionManagementState).where(
            LivePositionManagementState.live_position_id.in_(copy_position_ids or [UUID(int=0)])
        )
    )).scalars().all()
    copy_management_by_position = {str(m.live_position_id): m for m in copy_management_rows}
    copy_open_positions = []
    for copy_position, copy_broker in copy_position_rows:
        item = LivePositionOut.model_validate(copy_position).model_dump(mode="json")
        m = copy_management_by_position.get(str(copy_position.id))
        if m is not None:
            item.update({
                "partial_exit_enabled": bool(m.partial_exit_enabled),
                "partial_exit_at_r": m.partial_exit_at_r,
                "partial_exit_percent": m.partial_exit_percent,
                "partial_status": m.partial_status,
                "partial_trigger_price": m.partial_trigger_price,
                "planned_runner_size": m.planned_runner_size,
                "planned_close_size": m.planned_close_size,
                "managed_by": "Copy Position Manager",
            })
        else:
            item.update({"partial_exit_enabled": False, "partial_status": "DISABLED", "managed_by": "Copy Broker Sync"})
        item.update({
            "broker_account_label": getattr(copy_broker, "account_label", None) if copy_broker is not None else None,
            "broker_code": get_broker_code(copy_broker) if copy_broker is not None else None,
            "broker_mode": getattr(copy_broker, "mode", None) if copy_broker is not None else None,
            "broker_login_id": getattr(copy_broker, "login_id", None) if copy_broker is not None else None,
        })
        copy_open_positions.append(item)

    from ...services.live.protection_reporting import attach_protection
    await attach_protection(db, deployment_id, copy_open_positions)

    copy_order_rows = []
    if deployment_broker_account_id is not None:
        copy_order_rows = (await db.execute(
            select(LiveOrder, BrokerAccount)
            .join(BrokerAccount, BrokerAccount.id == LiveOrder.broker_account_id, isouter=True)
            .where(
                LiveOrder.deployment_id == deployment_id,
                LiveOrder.broker_account_id.is_not(None),
                LiveOrder.broker_account_id != deployment_broker_account_id,
            )
            .order_by(LiveOrder.created_at.desc())
            .limit(50)
        )).all()
    copy_orders = []
    for copy_order, copy_broker in copy_order_rows:
        item = LiveOrderOut.model_validate(copy_order).model_dump(mode="json")
        item.update({
            "broker_account_label": getattr(copy_broker, "account_label", None) if copy_broker is not None else None,
            "broker_code": get_broker_code(copy_broker) if copy_broker is not None else None,
            "broker_mode": getattr(copy_broker, "mode", None) if copy_broker is not None else None,
            "broker_login_id": getattr(copy_broker, "login_id", None) if copy_broker is not None else None,
        })
        copy_orders.append(item)
    recent_signals = (await db.execute(select(LiveSignal).where(LiveSignal.deployment_id == deployment_id, tradeable_signal_filter).order_by(LiveSignal.created_at.desc()).limit(20))).scalars().all()
    recent_logs = await _recent(db, LiveTradeLog, deployment_id)
    position_events = (await db.execute(
        select(LiveTradeLog)
        .where(LiveTradeLog.deployment_id == deployment_id, LiveTradeLog.event_type.in_([
            "POSITION_OPENED", "STOP_LOSS_HIT", "TAKE_PROFIT_HIT", "POSITION_CLOSED", "BROKER_SYNC_UPDATE",
            "BROKER_POSITION_SYNCED", "MANUAL_CLOSE", "PAPER_POSITION_MANAGER_UPDATED", "MAX_DAILY_LOSS", "ERROR_EXIT", "OPPOSITE_SIGNAL", "SQUARE_OFF"
        ]))
        .order_by(LiveTradeLog.created_at.desc())
        .limit(20)
    )).scalars().all()
    latest_engine_signal = (await db.execute(select(LiveSignal).where(LiveSignal.deployment_id == deployment_id, LiveSignal.source == "ENGINE", tradeable_signal_filter).order_by(LiveSignal.created_at.desc()).limit(1))).scalar_one_or_none()
    latest_runner_log = (await db.execute(select(LiveTradeLog).where(LiveTradeLog.deployment_id == deployment_id, LiveTradeLog.event_type.ilike("RUNNER_%")).order_by(LiveTradeLog.created_at.desc()).limit(1))).scalar_one_or_none()

    if broker_metrics is not None:
        # Broker deal PnL is requested only from the UTC day start, so keep lifetime
        # realized PnL from local deployment records and use broker values for Today PnL.
        unrealized = _dec(broker_metrics.get("unrealized_pnl"), str(unrealized))
        today_realized_pnl = _dec(broker_metrics.get("realized_pnl"), str(today_realized_pnl))
        today_unrealized_pnl = _dec(broker_metrics.get("unrealized_pnl"), str(today_unrealized_pnl))
        today_pnl = _dec(broker_metrics.get("today_pnl"), str(today_realized_pnl + today_unrealized_pnl))
        open_positions_count = int(broker_metrics.get("open_positions_count") or 0)

    capital_snapshot = get_effective_trading_capital(row, broker_row, broker_metrics)
    capital_value = capital_snapshot.effective_capital
    # TradeLocker may provide BALANCE but no account EQUITY. Do not display the
    # stale deployment equity point ($5,000) as current broker equity ($5,101).
    # With zero positions the current balance is a clearly labelled proxy;
    # with open positions the actual equity remains unavailable (None).
    trade_locker_account = bool(broker_row and get_broker_code(broker_row) == 'TRADELOCKER')
    equity_source = 'LOCAL_EQUITY_HISTORY' if latest_equity is not None else 'LOCAL_ESTIMATE'
    pnl_scope = 'DEPLOYMENT'
    today_fees = None
    account_pnl_source = None
    if (trade_locker_account and broker_metrics is None and isinstance(broker, dict)
            and not broker.get('snapshot_stale') and broker.get('snapshot_at')):
        # TradeLocker /state today* counters do not roll at a calendar day (they kept the previous
        # day's fills until the next trade), so realized Today PnL comes from closed-trade history
        # since the account's trading-day start; floating PnL stays the fresh snapshot openGrossPnL.
        from app.services.live.broker_today_pnl import tradelocker_today
        broker = {**broker, **(await tradelocker_today(db, broker_row, open_pnl=broker.get('account_open_pnl')))}
    if (trade_locker_account and broker_metrics is None and isinstance(broker, dict)
            and not broker.get('snapshot_stale') and broker.get('today_pnl_source')):
        # Account-level broker Today PnL is the deployment's PnL only when no
        # other deployment trades on (or copies to) this account; otherwise it
        # is shown separately to avoid primary/copy double counting.
        account_id_text = str(deployment_broker_account_id)
        shared = int((await db.execute(select(func.count(StrategyDeployment.id)).where(
            StrategyDeployment.id != deployment_id,
            or_(StrategyDeployment.broker_account_id == deployment_broker_account_id,
                StrategyDeployment.copy_broker_account_ids.contains([account_id_text])),
        ))).scalar() or 0)
        if shared == 0:
            unavailable = broker.get('account_today_realized_pnl') is None
            today_realized_pnl = None if unavailable else _dec(broker.get('account_today_realized_pnl'))
            today_unrealized_pnl = _dec(broker.get('account_open_pnl'), str(today_unrealized_pnl))
            today_pnl = None if broker.get('account_today_pnl') is None else _dec(broker.get('account_today_pnl'))
            today_fees = broker.get('account_today_fees')
            pnl_scope = 'BROKER_ACCOUNT'
            account_pnl_source = 'TRADELOCKER_UNAVAILABLE' if unavailable else 'TRADELOCKER_CLOSED_TRADES'
            day_boundary = str(broker.get('pnl_day_boundary') or day_boundary)
    if trade_locker_account:
        # Use exactly the same account snapshot shown in Broker Summary.
        # Do not inherit stale equity from older selected_account metadata.
        account_equity = broker.get('equity') if isinstance(broker, dict) else None
        account_balance = broker.get('balance') if isinstance(broker, dict) else None
        if account_equity is not None:
            equity = _dec(account_equity)
            equity_source = 'BROKER_EQUITY'
        elif account_balance is not None and int(open_positions_count) == 0:
            equity = _dec(account_balance)
            equity_source = 'BROKER_BALANCE_PROXY'
        else:
            equity = None
            equity_source = 'BROKER_EQUITY_UNAVAILABLE'
    elif capital_snapshot.equity is not None:
        equity = capital_snapshot.equity
        equity_source = 'BROKER_EQUITY'
    elif latest_equity is None:
        equity = capital_snapshot.effective_capital + realized + unrealized
    currency = (capital_snapshot.account_currency or await _deployment_currency(db, row, broker) or "USD").upper()
    funded_payload = await funded_status_payload(db, row)
    if funded_payload is not None:  # FUNDED only: account lifecycle + protection (Phase 4)
        funded_payload["account"] = await _funded_account_block(db, row)
    funded_copy_dispatches: list[dict] = []
    if funded_payload is not None:  # FUNDED only: per-follower outcomes (Phase 5)
        from app.services.live.funded_copy_service import copy_schema_ready, dispatch_history
        if await copy_schema_ready(db):
            funded_copy_dispatches = await dispatch_history(db, row.id, limit=50)

    return {
        "deployment": {
            "id": str(row.id),
            "name": row.name,
            "strategy_id": row.strategy_id,
            "strategy_name": _strategy_name(row),
            "instrument": row.instrument,
            "broker_symbol": getattr(row, "broker_symbol", None),
            "instrument_key": getattr(row, "instrument_key", None),
            "exchange": getattr(row, "exchange", None),
            "segment": getattr(row, "segment", None),
            "product_type": getattr(row, "product_type", "MIS"),
            "order_variety": getattr(row, "order_variety", "REGULAR"),
            "quantity_mode": getattr(row, "quantity_mode", "RISK_BASED"),
            "fixed_quantity": getattr(row, "fixed_quantity", None),
            "max_quantity": getattr(row, "max_quantity", None),
            "max_order_value": getattr(row, "max_order_value", None),
            "square_off_time": getattr(row, "square_off_time", None),
            "upstox_order_confirmed": getattr(row, "upstox_order_confirmed", False),
            "timeframe": row.timeframe,
            "mode": row.mode,
            "account_policy_type": getattr(row, "account_policy_type", "STANDARD") or "STANDARD",
            "funded_profile_id": str(row.funded_profile_id) if getattr(row, "funded_profile_id", None) else None,
            "funded_phase_number": getattr(row, "funded_phase_number", None),
            "funded_risk_mode": getattr(row, "funded_risk_mode", None),
            "funded_fixed_risk_pct": getattr(row, "funded_fixed_risk_pct", None),
            "funded_safety_buffer_pct": getattr(row, "funded_safety_buffer_pct", None),
            "funded_configured_max_risk_pct": getattr(row, "funded_configured_max_risk_pct", None),
            "funded_attach_mode": getattr(row, "funded_attach_mode", None),
            "status": row.status,
            "auto_trade_enabled": row.auto_trade_enabled,
            "auto_runner_enabled": getattr(row, "auto_runner_enabled", False),
            "copy_trading_enabled": bool(getattr(row, "copy_trading_enabled", False)),
            "copy_broker_account_ids": list(getattr(row, "copy_broker_account_ids", None) or []),
            "last_runner_at": getattr(row, "last_runner_at", None),
            "next_run_at": getattr(row, "next_run_at", None),
            "last_runner_wakeup_at": getattr(row, "last_runner_wakeup_at", None),
            "last_processed_candle_time": getattr(row, "last_processed_candle_time", None),
            "runner_interval_mode": getattr(row, "runner_interval_mode", "CANDLE_CLOSE"),
            "broker_delay_seconds": getattr(row, "broker_delay_seconds", 1),
            "missed_candle_retry_seconds": getattr(row, "missed_candle_retry_seconds", 1),
            "last_broker_sync_at": getattr(row, "last_broker_sync_at", None),
            "live_sync_enabled": getattr(row, "live_sync_enabled", False),
            "live_sync_interval_seconds": getattr(row, "live_sync_interval_seconds", 10),
            "last_live_sync_at": getattr(row, "last_live_sync_at", None),
            "live_sync_error_count": getattr(row, "live_sync_error_count", 0),
            "live_sync_last_error": getattr(row, "live_sync_last_error", None),
            "live_approved": getattr(row, "live_approved", False),
            "live_approved_at": getattr(row, "live_approved_at", None),
            "runner_error_count": getattr(row, "runner_error_count", 0),
            "runner_last_error": getattr(row, "runner_last_error", None),
            "last_signal_at": row.last_signal_at,
            "last_heartbeat_at": row.last_heartbeat_at,
            "heartbeat_stale": bool(row.last_heartbeat_at and (datetime.now(timezone.utc) - row.last_heartbeat_at).total_seconds() > 180),
            "webhook_url": row.webhook_url,
            "tradingview_secret": row.tradingview_secret,
            "example_payload": row.example_payload,
        },
        "broker": broker,
        "funded": funded_payload,
        "account": {
            "account_currency": currency,
            "balance": capital_snapshot.balance,
            "equity": capital_snapshot.equity,
            "free_margin": capital_snapshot.free_margin,
            "effective_capital": capital_snapshot.effective_capital,
            "effective_capital_source": capital_snapshot.effective_capital_source,
        },
        "metrics": {
            "capital": capital_value,
            "currency": currency,
            "account_currency": currency,
            "balance": capital_snapshot.balance,
            "equity": equity,
            "equity_source": equity_source,
            "free_margin": capital_snapshot.free_margin,
            "effective_capital": capital_snapshot.effective_capital,
            "effective_capital_source": capital_snapshot.effective_capital_source,
            "realized_pnl": realized,
            "unrealized_pnl": unrealized,
            "today_realized_pnl": today_realized_pnl,
            "today_unrealized_pnl": today_unrealized_pnl,
            "today_pnl": today_pnl,
            "today_fees": today_fees,
            "today_pnl_scope": pnl_scope,
            "pnl_day_boundary": (broker_metrics or {}).get("pnl_day_boundary") or day_boundary,
            "account_today_pnl": broker.get("account_today_pnl") if isinstance(broker, dict) else None,
            "today_pnl_unavailable_reason": broker.get("account_today_pnl_unavailable_reason") if isinstance(broker, dict) else None,
            "pnl_day_start": broker.get("pnl_day_start") if isinstance(broker, dict) else None,
            "today_closed_trades": broker.get("account_today_closes") if isinstance(broker, dict) else None,
            "equity_snapshot_at": broker.get("snapshot_at") if isinstance(broker, dict) else None,
            "equity_snapshot_age_seconds": broker.get("snapshot_age_seconds") if isinstance(broker, dict) else None,
            "equity_snapshot_stale": broker.get("snapshot_stale") if isinstance(broker, dict) else None,
            "equity_snapshot_source": broker.get("snapshot_source") if isinstance(broker, dict) else None,
            "open_positions": open_positions_count,
            "open_positions_count": open_positions_count,
            "orders_today": orders_count_today,
            "orders_count_today": orders_count_today,
            "copy_orders_today": copy_orders_count_today,
            "signals_today": signals_count_today,
            "signals_count_today": signals_count_today,
            "total_orders": total_orders,
            "total_signals": total_signals,
            "source": (broker_metrics or {}).get("broker_pnl_source") if broker_metrics is not None else (account_pnl_source or "DATABASE"),
            "broker_synced": bool(broker_metrics is not None or account_pnl_source),
            "broker_pnl_source": (broker_metrics or {}).get("broker_pnl_source") if broker_metrics is not None else (account_pnl_source or "LOCAL_DEPLOYMENT_RECORDS"),
            "pnl_source_note": ("Local deployment realized/unrealized PnL; not reconciled broker-wide PnL" if broker_metrics is None and not account_pnl_source else None),
            "broker_deal_count": (broker_metrics or {}).get("deals_pnl", {}).get("deal_count") if isinstance((broker_metrics or {}).get("deals_pnl"), dict) else None,
            "broker_sync_warning": broker_sync_warning,
        },
        "broker_sync": {
            "mode": row.mode,
            "managed_by": "Deprecated Paper Engine" if row.mode == "PAPER" else "Broker SL/TP Sync",
            "last_broker_sync_at": getattr(row, "last_broker_sync_at", None),
            "last_live_sync_at": getattr(row, "last_live_sync_at", None),
            "live_sync_enabled": getattr(row, "live_sync_enabled", False),
            "live_sync_interval_seconds": getattr(row, "live_sync_interval_seconds", 10),
            "live_sync_error_count": getattr(row, "live_sync_error_count", 0),
            "live_sync_last_error": getattr(row, "live_sync_last_error", None),
            "broker_connection_status": broker.get("status") if isinstance(broker, dict) else None,
            "open_broker_positions": (broker_metrics or {}).get("open_positions_count") if broker_metrics is not None else None,
            "local_tracked_positions": open_positions_count,
            "sync_mismatch_warning": (broker_metrics is not None and int((broker_metrics or {}).get("open_positions_count") or 0) != int(open_positions_count or 0)),
            "latest_sync_error": broker_sync_warning or getattr(row, "live_sync_last_error", None),
            "warning": broker_sync_warning,
        },
        "runner": {
            "last_run_at": getattr(row, "last_runner_at", None) or (latest_runner_log.created_at if latest_runner_log else None),
            "next_run_at": getattr(row, "next_run_at", None),
            "last_runner_wakeup_at": getattr(row, "last_runner_wakeup_at", None),
            "last_processed_candle_time": getattr(row, "last_processed_candle_time", None),
            "runner_interval_mode": getattr(row, "runner_interval_mode", "CANDLE_CLOSE"),
            "broker_delay_seconds": getattr(row, "broker_delay_seconds", 1),
            "missed_candle_retry_seconds": getattr(row, "missed_candle_retry_seconds", 1),
            "last_broker_sync_at": getattr(row, "last_broker_sync_at", None),
            "live_sync_enabled": getattr(row, "live_sync_enabled", False),
            "live_sync_interval_seconds": getattr(row, "live_sync_interval_seconds", 10),
            "last_live_sync_at": getattr(row, "last_live_sync_at", None),
            "live_sync_error_count": getattr(row, "live_sync_error_count", 0),
            "live_sync_last_error": getattr(row, "live_sync_last_error", None),
            "auto_runner_enabled": getattr(row, "auto_runner_enabled", False),
            "runner_error_count": getattr(row, "runner_error_count", 0),
            "runner_last_error": getattr(row, "runner_last_error", None),
            # Last processed candle must show the actual candle processed by the runner.
            # Do not derive it from the latest tradeable ENGINE signal, because HOLD cycles are not saved.
            "last_candle_time": getattr(row, "last_processed_candle_time", None) or (latest_engine_signal.candle_time if latest_engine_signal else None),
            "last_signal": latest_engine_signal.signal_type if latest_engine_signal else None,
            "latest_runner_log": latest_runner_log.message if latest_runner_log else None,
            "latest_runner_status": latest_runner_log.level if latest_runner_log else None,
            "latest_order_status": latest_order.status if latest_order else None,
            "latest_order_error": latest_order.error_message if latest_order else None,
            "latest_broker_order_id": latest_order.broker_order_id if latest_order else None,
            "last_entry_plan": ({
                "entry_price": float(latest_order.entry_price) if latest_order.entry_price is not None else None,
                "stop_loss": float(latest_order.stop_loss) if latest_order.stop_loss is not None else None,
                "target": float(latest_order.target) if latest_order.target is not None else None,
                "side": latest_order.side,
                "symbol": latest_order.symbol,
            } if latest_order else None),
            "last_risk_preview": (
                ((latest_order.raw_response or {}).get("audit_preview") or (latest_order.raw_response or {}).get("sizing"))
                if latest_order and isinstance(latest_order.raw_response, dict) else None
            ),
            "last_execution_decision": (
                f"Last cycle: {latest_engine_signal.signal_type} signal {latest_engine_signal.status.lower()}" if latest_engine_signal else None
            ),
        },
        "latest_signal": dump_one(LiveSignalOut, latest_signal) if latest_signal else None,
        "latest_order": dump_one(LiveOrderOut, latest_order) if latest_order else None,
        "open_positions": open_position_payloads,
        "position_events": dump_list(LiveTradeLogOut, position_events),
        "recent_orders": dump_list(LiveOrderOut, recent_orders),
        "copy_orders": copy_orders,
        "copy_open_positions": copy_open_positions,
        "funded_copy_dispatches": funded_copy_dispatches,
        "recent_signals": dump_list(LiveSignalOut, recent_signals),
        "recent_logs": dump_list(LiveTradeLogOut, recent_logs),
    }


@router.get("")
async def list_deployments(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    stmt = select(StrategyDeployment).order_by(StrategyDeployment.created_at.desc())
    if not is_admin(current_user):
        stmt = stmt.where(StrategyDeployment.user_id == user_id_from(current_user))
    rows = (await db.execute(stmt)).scalars().all()
    return success_response(dump_list(StrategyDeploymentOut, rows))


@router.get("/access-status")
async def get_live_trading_access_status(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    payload = await build_live_trading_access_status(db, user_id_from(current_user))
    await db.commit()
    return success_response(payload, payload.get("message") or "Live trading access checked")


@router.post("/validate")
async def validate_deployment(payload: StrategyDeploymentCreate, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    """Server-authoritative readiness for the New Deployment form (dry run, nothing persisted).

    Runs exactly the create-deployment validation (fresh broker read, balance/equity/currency,
    profile rules, floors, account assignment conflicts) and, for FUNDED, the funded guard
    evaluation, inside one transaction that is always rolled back. No order is placed.
    """
    checked_at = datetime.now(timezone.utc).isoformat()
    try:
        result = await _create_deployment_impl(payload, db, current_user, dry_run=True)
    except HTTPException as exc:
        await db.rollback()
        detail = exc.detail
        reason = detail.get("message") if isinstance(detail, dict) else str(detail)
        return success_response({"ready": False, "reason": reason, "detail": detail, "status_code": exc.status_code,
                                 "checked_at": checked_at, "broker_account_id": str(payload.broker_account_id or "")},
                                "Deployment is not ready")
    except Exception:
        await db.rollback()
        raise
    result.update({"checked_at": checked_at, "broker_account_id": str(payload.broker_account_id or "")})
    return success_response(result, "Deployment readiness checked")


IN_PROGRESS_PENDING_MARKER = {"verification": "PENDING_AT_START"}


def _in_progress_pending(row) -> bool:
    return (str(getattr(row, "funded_attach_mode", "") or "").upper() == "EXISTING_IN_PROGRESS"
            and (getattr(row, "funded_initialization_json", None) or {}).get("verification") == "PENDING_AT_START")


def _fresh_saved_account_info(broker: BrokerAccount) -> dict | None:
    """The last saved broker snapshot as an account-info dict, only when fresh (not stale) and complete."""
    meta = broker.metadata_json if isinstance(broker.metadata_json, dict) else {}
    view = _account_financial_view(broker, meta, meta.get("last_test") or {})
    if view.get("snapshot_stale") or view.get("balance") in (None, "") or view.get("equity") in (None, "") or not view.get("currency"):
        return None
    return {"connected": True, "balance": view["balance"], "equity": view["equity"], "currency": view["currency"],
            "message": "saved account snapshot", "snapshot_at": view.get("snapshot_at")}


async def _verify_deferred_in_progress_at_start(db: AsyncSession, row: StrategyDeployment) -> None:
    """Start of a follower saved with deferred verification: derive the in-progress state from complete,
    verified broker history ONCE, before any funded account state or guard state exists (fail closed)."""
    if not _in_progress_pending(row):
        return
    broker = await db.get(BrokerAccount, row.broker_account_id)
    if broker is None or get_broker_code(broker) not in AUTO_DERIVATION_BROKERS:
        raise HTTPException(status_code=400, detail="In-progress funded state cannot be verified automatically for this broker; recreate the deployment.")
    derived = await derive_in_progress_state(db, broker, row.funded_profile_snapshot or {}, row.funded_phase_number)
    if derived.get("status") != "VERIFIED":
        reasons = "; ".join(f"{m['field']}: {m['reason']}" for m in derived.get("missing") or [])
        await db.rollback()
        raise HTTPException(status_code=400, detail={
            "code": "IN_PROGRESS_STATE_INCOMPLETE",
            "message": f"In-progress funded state cannot be verified from broker history yet; nothing was started. Try Start again shortly. {reasons}",
            "missing": derived.get("missing") or []})
    row.funded_initialization_json = initialization_json(derived)
    await add_funded_event(db, row, "FUNDED_IN_PROGRESS_VERIFIED_AT_START",
                           "In-progress funded state verified from broker history at start")
    await db.commit()


async def _refresh_stale_in_progress_initialization(db: AsyncSession, row: StrategyDeployment) -> None:
    """Before the deployment guard first seeds from funded_initialization_json, make sure an automatic
    derivation still belongs to the current funded day; otherwise derive it again (fail closed)."""
    init_cfg = dict(row.funded_initialization_json or {})
    derived_day = derivation_rule_date(init_cfg)
    if str(row.funded_attach_mode or "").upper() != "EXISTING_IN_PROGRESS" or not derived_day:
        return
    if (await db.execute(select(FundedLiveState.id).where(FundedLiveState.deployment_id == row.id))).scalar_one_or_none():
        return  # guard already initialized; its own day rollover owns later days
    try:
        rules = stage_rules(row.funded_profile_snapshot or {}, row.funded_phase_number)
        current_day = rule_window(datetime.now(timezone.utc), rules.timezone, rules.reset)[0].isoformat()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Funded profile rule configuration is invalid: {exc}") from exc
    if current_day == derived_day:
        return
    broker = await db.get(BrokerAccount, row.broker_account_id)
    if broker is None or get_broker_code(broker) not in AUTO_DERIVATION_BROKERS:
        raise HTTPException(status_code=400, detail=f"In-progress funded state was derived for funded day {derived_day} and cannot be refreshed; recreate the deployment.")
    derived = await derive_in_progress_state(db, broker, row.funded_profile_snapshot or {}, row.funded_phase_number)
    if derived.get("status") != "VERIFIED":
        reasons = "; ".join(f"{m['field']}: {m['reason']}" for m in derived.get("missing") or [])
        await db.rollback()
        raise HTTPException(status_code=400, detail=f"In-progress funded state for funded day {current_day} cannot be verified from broker history. {reasons}")
    row.funded_initialization_json = initialization_json(derived)
    await add_funded_event(db, row, "FUNDED_IN_PROGRESS_REDERIVED", "In-progress funded state re-derived for the current funded day",
                           metadata={"previous_rule_date": derived_day, "rule_date": current_day})
    await db.commit()


class FundedInProgressStateRequest(BaseModel):
    broker_account_id: UUID
    funded_profile_id: UUID
    funded_phase_number: int | None = None


@router.post("/funded-in-progress-state")
async def derive_funded_in_progress_state(payload: FundedInProgressStateRequest, db: AsyncSession = Depends(get_db),
                                          current_user: dict = Depends(get_current_user)):
    """Read-only: derive an existing in-progress funded account's state from verified broker history.

    Fresh TradeLocker /state read (saved as the account snapshot, same as Sync) plus the complete
    closed-trade history. Values are for display; create/validate derive them again server-side.
    """
    await require_active_paid_subscription_for_funded_live_trading(db, user_id_from(current_user))
    broker = await get_broker_account_or_404(db, payload.broker_account_id, current_user)
    broker_id = str(broker.id)
    try:
        profile, phases, risk_tiers = await validate_funded_profile_for_user(db, payload.funded_profile_id, user_id_from(current_user))
        snapshot = build_profile_snapshot(profile, phases, risk_tiers)
        phase = None if str(profile.challenge_type or "").upper() == "INSTANT" else payload.funded_phase_number
        derived = await derive_in_progress_state(db, broker, snapshot, phase, persist_snapshot=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()  # persists only the refreshed display snapshot
    derived["broker_account_id"] = broker_id
    return success_response(jsonable_encoder(derived), "In-progress funded state derived")


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_deployment(payload: StrategyDeploymentCreate, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    return await _create_deployment_impl(payload, db, current_user)


async def _create_deployment_impl(payload: StrategyDeploymentCreate, db: AsyncSession, current_user: dict, *, dry_run: bool = False,
                                  defer_in_progress_verification: bool = False):
    """defer_in_progress_verification (funded copy follower Save only): a TradeLocker EXISTING_IN_PROGRESS
    follower is created stopped WITHOUT the broker-history derivation and WITHOUT a funded account state;
    both happen once, fail closed, when the follower is started (_verify_deferred_in_progress_at_start).
    The guard refuses to initialize while verification is pending, so nothing trades on unverified state."""
    payload_values = payload.model_dump()
    policy = str(payload_values.get("account_policy_type") or "STANDARD").upper()
    if policy == "FUNDED":
        await require_active_paid_subscription_for_funded_live_trading(db, user_id_from(current_user))
    else:
        await require_active_subscription_for_live_trading(db, user_id_from(current_user))
    mode = str(payload_values.get("mode") or "DEMO").upper()
    payload_values["mode"] = mode
    if mode == "PAPER":
        raise HTTPException(status_code=400, detail="PAPER deployments are deprecated. Use DEMO or LIVE broker deployment.")
    if mode not in {"DEMO", "LIVE"}:
        raise HTTPException(status_code=400, detail="Deployment mode must be DEMO or LIVE.")
    if not payload.broker_account_id:
        raise HTTPException(status_code=400, detail="Broker account is required for DEMO and LIVE deployments.")

    # New broker-only deployments must use broker account capital/equity. Keep the
    # legacy DB column populated only as a safe fallback for older code paths.
    payload_values["capital"] = Decimal("100000")
    _validate_safe_deployment_values(payload_values)
    strategy = await get_deployable_strategy_or_400(db, payload.strategy_id, mode)

    # Deployment runtime settings remain user/preset-driven. Strategy code resolution
    # must never overwrite RR/SL/partial-exit settings during deployment creation.

    broker = await get_broker_account_or_404(db, payload.broker_account_id, current_user)
    await _resolve_and_validate_broker_mapping(db, payload_values, broker)
    await _validate_broker_for_user(db, payload.broker_account_id, current_user, mode, payload_values.get("instrument"), payload_values.get("broker_symbol"), payload_values.get("instrument_key"))

    payload_values["account_policy_type"] = policy
    if policy == "STANDARD":
        await _reject_funded_assigned_accounts(db, [payload.broker_account_id] + (
            list(payload_values.get("copy_broker_account_ids") or []) if payload_values.get("copy_trading_enabled") else []))
        for key in (
            "funded_profile_id", "funded_phase_number", "funded_risk_mode", "funded_fixed_risk_pct",
            "funded_configured_max_risk_pct", "funded_attach_mode", "funded_initialization_json",
        ):
            payload_values[key] = None
        payload_values["funded_safety_buffer_pct"] = Decimal("0")
    else:
        try:
            profile, phases, risk_tiers = await validate_funded_profile_for_user(db, payload.funded_profile_id, user_id_from(current_user))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if str(profile.challenge_type or "").upper() != "INSTANT":
            if payload.funded_phase_number is None:
                raise HTTPException(status_code=400, detail="Current funded phase is required for challenge profiles.")
            if not any(int(p.phase_number) == int(payload.funded_phase_number) for p in phases):
                raise HTTPException(status_code=400, detail="Selected funded phase does not exist in this profile.")
        else:
            payload_values["funded_phase_number"] = None

        profile_snapshot = build_profile_snapshot(profile, phases, risk_tiers)
        # Funded V1 Phase 6: never assign a profile whose firm rules are incomplete for this phase.
        from app.services.funded_backtest.v1_rules import profile_dict_from_snapshot, profile_rule_validation
        snap_profile, snap_phases = profile_dict_from_snapshot(profile_snapshot)
        rule_check = profile_rule_validation(snap_profile, snap_phases, payload_values.get("funded_phase_number"))
        if rule_check["status"] != "COMPLETE":
            raise HTTPException(status_code=400, detail={"code": "RULES_INCOMPLETE",
                                "message": "The funded profile's firm rules are incomplete for this phase; complete the profile first.",
                                "issues": rule_check["issues"]})
        payload_values["funded_profile_snapshot"] = profile_snapshot
        payload_values["funded_risk_plan_snapshot"] = list(profile_snapshot.get("risk_tiers") or [])
        payload_values["funded_attach_mode"] = str(payload_values.get("funded_attach_mode") or "NEW_OR_RESET_ACCOUNT").upper()

        # An in-progress funded account cannot safely reconstruct today's daily-DD
        # baseline from the current broker value. Require the provider/current-day
        # state explicitly rather than guessing. Trailing max-DD rules also require
        # the historical high-water value used by the provider.
        derived_info: dict = {}   # fresh account read made by a VERIFIED derivation (same request)
        deferred = (defer_in_progress_verification and not dry_run
                    and payload_values["funded_attach_mode"] == "EXISTING_IN_PROGRESS"
                    and get_broker_code(broker) in AUTO_DERIVATION_BROKERS)
        if deferred:
            payload_values["funded_initialization_json"] = dict(IN_PROGRESS_PENDING_MARKER)
        elif payload_values["funded_attach_mode"] == "EXISTING_IN_PROGRESS" and get_broker_code(broker) in AUTO_DERIVATION_BROKERS:
            # Server-generated from verified broker history; client-supplied values are never used here.
            derived = await derive_in_progress_state(db, broker, profile_snapshot, payload_values.get("funded_phase_number"),
                                                     info_sink=derived_info)
            if derived.get("status") != "VERIFIED":
                reasons = "; ".join(f"{m['field']}: {m['reason']}" for m in derived.get("missing") or [])
                raise HTTPException(status_code=400, detail={
                    "code": "IN_PROGRESS_STATE_INCOMPLETE",
                    "message": f"In-progress funded state cannot be verified from broker history. {reasons}",
                    "missing": derived.get("missing") or []})
            payload_values["funded_initialization_json"] = initialization_json(derived)
        if payload_values["funded_attach_mode"] == "EXISTING_IN_PROGRESS" and not deferred:
            init_cfg = dict(payload_values.get("funded_initialization_json") or {})
            for key, label in (("today_start_balance", "today_start_balance"), ("today_start_equity", "today_start_equity")):
                if init_cfg.get(key) in (None, "") or _dec(init_cfg.get(key), "0") <= 0:
                    raise HTTPException(status_code=400, detail=f"{label} is required and must be greater than 0 for an existing in-progress funded account.")
            for key in ("completed_trading_days", "completed_qualifying_days"):
                if init_cfg.get(key) not in (None, ""):
                    try:
                        count_value = int(init_cfg.get(key) or 0)
                    except (TypeError, ValueError) as exc:
                        raise HTTPException(status_code=400, detail=f"{key} must be a whole number.") from exc
                    if count_value < 0:
                        raise HTTPException(status_code=400, detail=f"{key} cannot be negative.")

            if str(profile.challenge_type or "").upper() == "INSTANT":
                profile_data = dict(profile_snapshot.get("profile") or {})
                stage_cfg = {**dict(profile_data.get("rules_json") or {}), **dict(profile_data.get("payout_config") or {})}
            else:
                stage_cfg = next((dict(x) for x in (profile_snapshot.get("phases") or []) if int(x.get("phase_number") or 0) == int(payload_values.get("funded_phase_number") or 0)), {})
            max_mode = str(stage_cfg.get("max_drawdown_mode") or "").upper()
            if max_mode in {"TRAILING_BALANCE", "HIGH_WATER_MARK"} and (init_cfg.get("existing_high_water_balance") in (None, "") or _dec(init_cfg.get("existing_high_water_balance"), "0") <= 0):
                raise HTTPException(status_code=400, detail="existing_high_water_balance is required for this in-progress trailing funded account.")
            if max_mode in {"TRAILING_EQUITY", "HIGH_WATER_MARK"} and (init_cfg.get("existing_high_water_equity") in (None, "") or _dec(init_cfg.get("existing_high_water_equity"), "0") <= 0):
                raise HTTPException(status_code=400, detail="existing_high_water_equity is required for this in-progress trailing funded account.")

        if str(payload_values.get("funded_risk_mode") or "DYNAMIC").upper() == "DYNAMIC":
            try:
                validate_risk_tiers(payload_values["funded_risk_plan_snapshot"])
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid funded risk plan: {exc}") from exc

        # Creation performs a real broker compatibility read. This does not initialize
        # the funded runtime state; Start still performs the authoritative fresh sync.
        try:
            cached = _fresh_saved_account_info(broker) if deferred else None
            if derived_info.get("connected"):
                info = derived_info   # reuse the verified derivation's fresh /state read; no second broker read
            elif cached is not None:
                info = cached         # follower Save: reuse the fresh saved snapshot; Start re-syncs authoritatively
            else:
                adapter = get_broker_adapter(broker, db)
                info = await adapter.get_account_info() if hasattr(adapter, "get_account_info") else {}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Funded broker compatibility check failed: {exc}") from exc
        if not isinstance(info, dict) or not info.get("connected"):
            raise HTTPException(status_code=400, detail=str(((info or {}).get("message") if isinstance(info, dict) else None) or "Funded broker is not connected."))
        broker_balance = _dec(info.get("balance"), "0")
        broker_equity = _dec(_funded_broker_equity(info), "0")
        broker_currency = str(info.get("currency") or "").upper()
        if broker_balance <= 0 or broker_equity <= 0:
            raise HTTPException(status_code=400, detail="FUNDED deployment requires valid positive broker balance and equity. Fallback deployment capital is not allowed.")
        if not broker_currency or broker_currency != str(profile.account_currency or "USD").upper():
            raise HTTPException(status_code=400, detail=f"Broker currency {broker_currency or 'UNKNOWN'} does not match funded profile currency {str(profile.account_currency or 'USD').upper()}.")
        init_cfg = dict(payload_values.get("funded_initialization_json") or {})
        if payload_values.get("funded_attach_mode") == "EXISTING_IN_PROGRESS":
            high_balance = init_cfg.get("existing_high_water_balance")
            high_equity = init_cfg.get("existing_high_water_equity")
            if high_balance not in (None, "") and _dec(high_balance, "0") < broker_balance:
                raise HTTPException(status_code=400, detail="existing_high_water_balance cannot be below the current broker balance.")
            if high_equity not in (None, "") and _dec(high_equity, "0") < broker_equity:
                raise HTTPException(status_code=400, detail="existing_high_water_equity cannot be below the current broker equity.")

        # Reuse the funded-backtest rule engine for creation-time compatibility.
        # This catches accounts already below a daily/max loss floor before a live
        # funded deployment can even be created. Start performs the same check again
        # from a fresh broker sync, so this is an early guard rather than a substitute.
        profile_data = dict(profile_snapshot.get("profile") or {})
        if str(profile.challenge_type or "").upper() == "INSTANT":
            stage_cfg = {**dict(profile_data.get("rules_json") or {}), **dict(profile_data.get("payout_config") or {})}
        else:
            stage_cfg = next((dict(x) for x in (profile_snapshot.get("phases") or []) if int(x.get("phase_number") or 0) == int(payload_values.get("funded_phase_number") or 0)), {})
        try:
            initial_size = _dec(profile.account_size, "0")
            day_start_balance = _dec(init_cfg.get("today_start_balance"), str(broker_balance))
            day_start_equity = _dec(init_cfg.get("today_start_equity"), str(broker_equity))
            high_water_balance = _dec(init_cfg.get("existing_high_water_balance"), str(max(initial_size, broker_balance)))
            high_water_equity = _dec(init_cfg.get("existing_high_water_equity"), str(max(initial_size, broker_equity)))
            daily_floor = calculate_daily_floor(
                stage_cfg.get("daily_drawdown_mode"), initial_balance=initial_size,
                start_balance=day_start_balance, start_equity=day_start_equity,
                drawdown_pct=stage_cfg.get("daily_drawdown_pct"),
            )
            max_floor = calculate_max_loss_floor(
                stage_cfg.get("max_drawdown_mode"), initial_balance=initial_size,
                high_water_balance=high_water_balance, high_water_equity=high_water_equity,
                drawdown_pct=stage_cfg.get("max_drawdown_pct"),
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Funded profile rule configuration is invalid for live trading: {exc}") from exc
        if broker_equity <= _dec(daily_floor) or broker_equity <= _dec(max_floor):
            raise HTTPException(status_code=400, detail=f"Broker equity {broker_equity} is already at/below a funded loss floor (daily {daily_floor}, max {max_floor}).")

        now_sync = datetime.now(timezone.utc)
        if cached is None or info is not cached:   # a reused saved snapshot is never recorded as a new sync
            broker.last_connected_at = now_sync
            broker.metadata_json = {**(broker.metadata_json or {}), "last_test": {
                "connected": True, "message": info.get("message"), "account_login": info.get("account_login"),
                "server": info.get("server"), "balance": str(info.get("balance")),
                "equity": str(info.get("equity")) if info.get("equity") is not None else None,
                "free_margin": str(info.get("free_margin")) if info.get("free_margin") is not None else None,
                "currency": broker_currency, "synced_at": now_sync.isoformat(),
            }}
        # Funded deployments must never be considered safe from the legacy fallback capital.
        # Runtime activation performs a fresh broker sync and validates balance/equity/currency.

    # Broker-backed deployments should continuously reconcile positions/orders.
    # This keeps local state correct when SL/TP or a manual broker close happens.
    payload_values["live_sync_enabled"] = True
    row = StrategyDeployment(user_id=user_id_from(current_user), status="DRAFT", **payload_values)
    if hasattr(row, "live_approved"):
        row.live_approved = True
    if hasattr(row, "live_approved_at"):
        row.live_approved_at = datetime.now(timezone.utc)
    _ensure_tradingview_secret(row)
    db.add(row)
    await db.flush()
    await _write_log(db, row, "DEPLOYMENT_CREATED", f"{mode} broker deployment created using connected broker account", metadata={"effective_capital_source": "BROKER_ACCOUNT_ON_EXECUTION", "account_policy_type": policy})
    if policy == "FUNDED":
        await add_funded_event(db, row, "FUNDED_POLICY_ATTACHED", "Funded account policy attached to deployment", metadata={"profile_id": str(row.funded_profile_id), "phase_number": row.funded_phase_number, "risk_mode": row.funded_risk_mode, "attach_mode": row.funded_attach_mode})
        # Funded V1 Phase 5: one account state per broker account, frozen to this deployment's
        # validated profile/phase; conflicting assignments are rejected (whole creation rolls back).
        from app.services.live.funded_account_state_service import (FundedAccountStateError, ensure_account_state_for_deployment,
                                                                     record_broker_snapshot_safely)
        try:
            # Deferred in-progress follower: no account state until Start has verified history (otherwise a
            # background broker sync could activate the account with a wrong daily-drawdown baseline).
            account_state = None if deferred else await ensure_account_state_for_deployment(db, row, now=now_sync)
        except FundedAccountStateError as exc:
            await db.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if deferred:
            await add_funded_event(db, row, "FUNDED_IN_PROGRESS_VERIFICATION_PENDING",
                                   "In-progress funded state will be verified from broker history when the deployment is started")
        if account_state is not None:
            await record_broker_snapshot_safely(db, broker_account_id=row.broker_account_id,
                                                info={**info, "currency": broker_currency, "snapshot_at": now_sync},
                                                observed_at=now_sync, source="DEPLOYMENT_CREATE")
    if dry_run:
        result: dict = {"ready": True, "reason": None, "account_policy_type": policy, "mode": mode}
        if policy == "FUNDED":
            result["broker"] = {"balance": str(broker_balance), "equity": str(broker_equity), "currency": broker_currency,
                                "synced_at": now_sync.isoformat()}
            decision = await evaluate_funded_guard(db, row, purpose="READINESS", persist_decision=False,
                                                   auto_pause_on_breach=False)
            result["guard"] = jsonable_encoder(decision.to_dict())
            result["ready"] = bool(decision.allowed_new_entry)
            result["reason"] = None if result["ready"] else (decision.reason or "Funded guard did not allow new entries")
        await db.rollback()  # dry run: nothing from this validation is persisted
        return result
    await db.commit()
    await db.refresh(row)
    if mode in {"DEMO", "LIVE"}:
        try:
            strategy_params = strategy.parameters if isinstance(strategy.parameters, dict) else {}
            strategy_class, _, _ = resolve_strategy(strategy.id, strategy.name, strategy_params)
            profile = resolve_live_strategy_profile(strategy_class, strategy_params)
            enqueue_history_warmup(row.id, profile.required_history_bars)
        except Exception as exc:
            logger.warning("Could not queue initial history warm-up for deployment %s: %s", row.id, exc)
    return success_response(dump_one(StrategyDeploymentOut, row), "Deployment created")



async def _refresh_open_position_accounts_before_delete(db: AsyncSession, row: StrategyDeployment) -> list[str]:
    """Reconcile only accounts that still have local OPEN rows before delete.

    Copy-trading deployments intentionally show primary-account headline metrics,
    so an old/stale OPEN row on a copy account can be invisible on the main card
    while still correctly blocking a destructive delete.  Before returning that
    block, ask each affected broker account for current position truth.  Empty
    broker truth closes the stale local row via account-scoped reconciliation.

    A failed/offline broker refresh is never treated as "no position"; the row
    remains OPEN and deletion remains blocked safely.
    """
    account_ids = list((await db.execute(
        select(LivePosition.broker_account_id)
        .where(LivePosition.deployment_id == row.id, LivePosition.status == "OPEN")
        .distinct()
    )).scalars().all())

    warnings: list[str] = []
    for raw_account_id in account_ids:
        account_id = raw_account_id or row.broker_account_id
        if account_id is None:
            warnings.append("legacy OPEN position has no broker account id")
            continue

        # Explicit scalar context only. Do not clone/walk every ORM column: that
        # pattern previously caused async MissingGreenlet regressions elsewhere.
        target = SimpleNamespace(
            id=row.id,
            user_id=row.user_id,
            broker_account_id=account_id,
            instrument=row.instrument,
            broker_symbol=row.broker_symbol,
            instrument_key=row.instrument_key,
        )
        try:
            async with db.begin_nested():
                await sync_copy_target_positions(db, target)
        except Exception as exc:
            warnings.append(f"{account_id}: {exc}")

    return warnings


# Treat accepted/submitted orders as unresolved as well. A STOPPED deployment
# can still have a broker-side order awaiting execution/confirmation.
_DELETE_UNCONFIRMED_ORDER_STATUSES = ("PENDING", "PLACED", "SUBMITTED", "PENDING_DEMO", "ACCEPTED")


async def _reconcile_tradelocker_full_exit_orders_before_delete(
    db: AsyncSession,
    row: StrategyDeployment,
    account_id: UUID,
    broker: BrokerAccount,
) -> int:
    """Verify local PLACED FULL_EXIT orders against this exact TradeLocker account.

    The normal pre-trade sync only checks unfinished ENTRY orders and broker
    positions; it cannot finalize FULL_EXIT order rows for deletion. Never
    infer a completed close from a zero-position snapshot. Broker order history
    must explicitly confirm the final status, or the delete guard stays on.
    """
    order_ids = (await db.execute(
        select(LiveOrder.broker_order_id).where(
            LiveOrder.deployment_id == row.id,
            LiveOrder.broker_account_id == account_id,
            LiveOrder.action == "FULL_EXIT",
            LiveOrder.status.in_(_DELETE_UNCONFIRMED_ORDER_STATUSES),
            LiveOrder.broker_order_id.is_not(None),
        )
    )).scalars().all()
    ids = sorted({str(value) for value in order_ids if value not in (None, "")})
    if not ids:
        return 0  # IDs missing => unresolved rows still block deletion.

    adapter = get_broker_adapter(broker, db)
    final_orders = await adapter.get_order_history(ids)
    if not isinstance(final_orders, list):
        raise RuntimeError("TradeLocker final order history unavailable")
    if not final_orders:
        return 0  # A 48h history window may not contain older exits.

    # Explicit broker status/ID mapping; preserve existing account isolation.
    # reconcile_orders only changes a local row when broker order IDs match.
    from ...services.live.broker_sync_service import reconcile_orders
    target = SimpleNamespace(id=row.id, broker_account_id=account_id)
    result = await reconcile_orders(db, target, final_orders, "TRADELOCKER")
    return int(result.get("orders_updated") or 0)


async def _refresh_unconfirmed_tradelocker_orders_before_delete(
    db: AsyncSession, row: StrategyDeployment,
) -> list[str]:
    """Reconcile unconfirmed TradeLocker orders once per affected account.

    The standard delete path refreshes only accounts with locally OPEN
    positions. A market ENTRY may already be CLOSED at the broker while its
    LiveOrder is still PLACED; that status won't clear unless broker order
    history is explicitly checked. The existing copy-account sync has the
    required account-scoped position + order-history reconciliation.

    Never infer FILLED/CANCELLED from age, deployment STOPPED status or an empty
    positions table. Missing broker confirmation must leave deletion blocked.
    """
    account_ids = list((await db.execute(
        select(LiveOrder.broker_account_id)
        .where(
            LiveOrder.deployment_id == row.id,
            LiveOrder.status.in_(_DELETE_UNCONFIRMED_ORDER_STATUSES),
        )
        .distinct()
    )).scalars().all())
    warnings: list[str] = []
    seen: set[str] = set()
    for raw_account_id in account_ids:
        account_id = raw_account_id or row.broker_account_id
        if account_id is None:
            warnings.append("unconfirmed order has no broker account")
            continue
        if str(account_id) in seen:
            continue
        seen.add(str(account_id))
        broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == account_id))).scalar_one_or_none()
        if broker is None:
            warnings.append(f"{account_id}: broker account missing")
            continue
        # Preserve all non-TradeLocker delete behavior; never apply another
        # broker's status semantics to MT5 or cTrader orders.
        if get_broker_code(broker) != "TRADELOCKER":
            continue
        target = SimpleNamespace(
            id=row.id,
            user_id=row.user_id,
            broker_account_id=account_id,
            instrument=row.instrument,
            broker_symbol=row.broker_symbol,
            instrument_key=row.instrument_key,
        )
        try:
            async with db.begin_nested():
                await sync_copy_target_positions(db, target)
        except Exception as exc:
            # Even if generic pre-trade sync is throttled, try the narrow
            # FULL_EXIT history path; never silently clear on failure.
            warnings.append(f"{account_id} position sync: {str(exc)[:180]}")
        try:
            async with db.begin_nested():
                await _reconcile_tradelocker_full_exit_orders_before_delete(db, row, account_id, broker)
        except Exception as exc:
            warnings.append(f"{account_id} FULL_EXIT history: {str(exc)[:180]}")
    return warnings


def _deletion_order_block_message(total: int, status_counts: list[tuple[str, int]], warnings: list[str]) -> str:
    """Actionable explanation without exposing execution secrets."""
    details = ", ".join(f"{status}: {count}" for status, count in status_counts)
    message = (
        f"Cannot delete deployment: {total} unconfirmed live order(s) "
        f"({details or 'status unknown'}). Broker status must be reconciled "
        "before deletion; a stopped strategy and zero open positions do not "
        "prove every order is final."
    )
    if warnings:
        message += f" Broker verification warning: {warnings[0]}"
    return message


@router.delete("/{deployment_id}")
async def delete_deployment(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    status_value = str(row.status or "").upper()
    if status_value not in {"DRAFT", "STOPPED", "ERROR"}:
        raise HTTPException(status_code=400, detail="Only DRAFT, STOPPED, or ERROR deployments can be deleted. Stop the deployment before deleting it.")

    # Reconcile stale local position rows first. This specifically fixes the case
    # where an asynchronous MT5 copy command was queued locally, later rejected by
    # the Windows terminal, and the old optimistic OPEN row remained even though
    # the broker had no position. Real broker positions still block deletion.
    delete_sync_warnings = await _refresh_open_position_accounts_before_delete(db, row)

    open_positions_count = int((await db.execute(
        select(func.count(LivePosition.id)).where(LivePosition.deployment_id == deployment_id, LivePosition.status == "OPEN")
    )).scalar() or 0)
    if open_positions_count > 0:
        suffix = f" Broker refresh warning: {delete_sync_warnings[0]}" if delete_sync_warnings else ""
        raise HTTPException(status_code=400, detail=f"Cannot delete deployment while open live positions exist.{suffix}")

    # A historic TradeLocker fill may remain locally PLACED even after the
    # broker closes the position. Refresh primary and copy order histories
    # before deciding; never clear statuses based on an empty position list.
    delete_order_warnings = await _refresh_unconfirmed_tradelocker_orders_before_delete(db, row)

    # A broker refresh can discover real positions even when the local UI
    # previously reported zero. Recheck exposure before destructive delete.
    open_positions_count = int((await db.execute(
        select(func.count(LivePosition.id)).where(LivePosition.deployment_id == deployment_id, LivePosition.status == "OPEN")
    )).scalar() or 0)
    if open_positions_count:
        raise HTTPException(status_code=400, detail="Cannot delete deployment: broker refresh detected an open live position.")

    remaining_order_statuses = (await db.execute(
        select(LiveOrder.status, func.count(LiveOrder.id))
        .where(LiveOrder.deployment_id == deployment_id, LiveOrder.status.in_(_DELETE_UNCONFIRMED_ORDER_STATUSES))
        .group_by(LiveOrder.status)
    )).all()
    active_orders_count = sum(int(count) for _, count in remaining_order_statuses)
    if active_orders_count:
        raise HTTPException(
            status_code=400,
            detail=_deletion_order_block_message(active_orders_count, remaining_order_statuses, delete_order_warnings),
        )

    deleted_id = str(row.id)
    await _write_log(db, row, "DEPLOYMENT_DELETED", "Deployment deleted by user/admin", "INFO", {"status": row.status, "mode": row.mode, "deleted_by_role": current_user.get("role")})
    await db.flush()
    await db.delete(row)
    await db.commit()
    return success_response({"deleted": True, "deployment_id": deleted_id}, "Deployment deleted")


@router.get("/{deployment_id}/readiness")
async def get_deployment_readiness(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    result = await build_live_deployment_readiness(db, deployment_id, current_user)
    return success_response(result, result.get("summary") or "Live readiness checked")


@router.post("/{deployment_id}/compatibility-check", status_code=202)
async def check_deployment_live_compatibility(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)

    # If the EXACT strategy/configuration was previously deep-verified, return a
    # fresh lightweight eligibility check immediately. This avoids waiting in
    # the single-worker full dry-test queue just to revalidate unchanged code.
    # A new/changed source still uses the original isolated deep Celery job.
    redis_client = redis_manager.client
    if redis_client is not None:
        from ...services.live.compatibility_cache import reuse_deep_cache
        from ...services.live.settings_validation import configuration_fingerprint, COMPATIBILITY_TTL
        try:
            fingerprint = await configuration_fingerprint(db, row)
            raw = await asyncio.wait_for(
                redis_client.get(f'live:compatibility:deep_verified:{deployment_id}'), timeout=1.0
            )
            if raw:
                verified = json.loads(raw)
                # Only run even a lightweight DB check when proof is plausibly for
                # this exact configuration. No implicit background strategy run.
                if (isinstance(verified, dict) and verified.get('fingerprint') == fingerprint):
                    lightweight = await run_live_compatibility_check(db, deployment_id, deep_strategy_check=False)
                    result = reuse_deep_cache(fingerprint, lightweight, verified)
                    if result is not None:
                        await asyncio.wait_for(
                            redis_client.set(
                                f'live:compatibility:approved:{deployment_id}',
                                json.dumps({'fingerprint': fingerprint, 'status': result['status'],
                                            'approved_at': time_module.time()}),
                                ex=COMPATIBILITY_TTL,
                            ), timeout=1.0,
                        )
                        return success_response({'result': result, 'cached': True}, 'Verified output reused; current broker and settings rechecked')
        except Exception as exc:
            # Optional reuse is never a reason to block the normal queued deep
            # check. Errors fail closed to the original validation path.
            logger.warning('COMPATIBILITY_FAST_CACHE_UNAVAILABLE deployment=%s error=%s', deployment_id, type(exc).__name__)
    job = await enqueue_dry_test(str(deployment_id), kind='compatibility')
    return success_response(job, 'Compatibility check queued; settings remain editable')


@router.get("/{deployment_id}/compatibility-check/jobs/{job_id}")
async def get_deployment_compatibility_job(deployment_id: UUID, job_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await get_deployment_or_404(db, deployment_id, current_user)
    return success_response(await dry_test_status(str(deployment_id), str(job_id), kind='compatibility'))


@router.get("/{deployment_id}/positions")
async def get_deployment_positions(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await get_deployment_or_404(db, deployment_id, current_user)
    rows = (await db.execute(
        select(LivePosition).where(LivePosition.deployment_id == deployment_id).order_by(LivePosition.opened_at.desc(), LivePosition.created_at.desc()).limit(100)
    )).scalars().all()
    return success_response(dump_list(LivePositionOut, rows), "Deployment positions loaded")


@router.get("/{deployment_id}/position-events")
async def get_deployment_position_events(deployment_id: UUID, limit: int = 100, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await get_deployment_or_404(db, deployment_id, current_user)
    lifecycle_events = [
        "POSITION_OPENED", "STOP_LOSS_HIT", "TAKE_PROFIT_HIT", "POSITION_CLOSED", "BROKER_SYNC_UPDATE",
        "BROKER_POSITION_SYNCED", "MANUAL_CLOSE", "PAPER_POSITION_MANAGER_UPDATED", "PAPER_POSITION_MANAGER_SKIPPED",
        "MAX_DAILY_LOSS", "ERROR_EXIT", "OPPOSITE_SIGNAL", "SQUARE_OFF",
    ]
    rows = (await db.execute(
        select(LiveTradeLog)
        .where(LiveTradeLog.deployment_id == deployment_id, LiveTradeLog.event_type.in_(lifecycle_events))
        .order_by(LiveTradeLog.created_at.desc())
        .limit(max(1, min(int(limit or 100), 300)))
    )).scalars().all()
    return success_response(dump_list(LiveTradeLogOut, rows), "Position events loaded")


@router.post("/{deployment_id}/process-paper-positions")
async def process_deployment_paper_positions(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await get_deployment_or_404(db, deployment_id, current_user)
    try:
        result = await process_paper_positions_for_deployment(db, deployment_id)
        await db.commit()
        return success_response(result, result.get("message") or "Paper positions processed")
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/{deployment_id}/summary")
async def get_deployment_summary(
    deployment_id: UUID,
    # Observer endpoint: never perform broker network I/O unless explicitly
    # requested. Dedicated reconcile/market workers own live broker sync.
    refresh_broker: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if refresh_broker:
        return success_response(await _summary(db, row, refresh_broker=True))
    key = observer_key('summary', row, current_user)
    cached = await read_observer_cache(key)
    if cached is not None:
        return cached
    return await store_observer_cache(key, success_response(await _summary(db, row, refresh_broker=False)))


@router.get("/{deployment_id}/latency")
async def get_deployment_latency(
    deployment_id: UUID,
    limit: int = Query(default=50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    deployment = await get_deployment_or_404(db, deployment_id, current_user)
    key = observer_key('latency', deployment, current_user, limit=limit)
    cached = await read_observer_cache(key)
    if cached is not None:
        return cached
    rows = (
        await db.execute(
            select(LiveExecutionTrace)
            .where(LiveExecutionTrace.deployment_id == deployment_id)
            .order_by(LiveExecutionTrace.candle_open_time.desc())
            .limit(limit)
        )
    ).scalars().all()
    metric_names = [
        "broker_candle_latency_ms", "candle_persist_latency_ms", "event_bus_latency_ms",
        "strategy_queue_latency_ms", "strategy_compute_latency_ms", "pretrade_latency_ms",
        "order_send_latency_ms", "broker_ack_latency_ms", "broker_fill_latency_ms",
        "close_to_strategy_ms", "close_to_order_send_ms", "close_to_broker_ack_ms", "close_to_fill_ms",
    ]
    rollup: dict[str, dict[str, float | int | None]] = {}
    for metric in metric_names:
        values = [
            float(row.metrics_json[metric])
            for row in rows
            if isinstance(row.metrics_json, dict) and row.metrics_json.get(metric) is not None
        ]
        rollup[metric] = {
            "count": len(values),
            "p50": _percentile(values, 0.50),
            "p95": _percentile(values, 0.95),
            "min": round(min(values), 3) if values else None,
            "max": round(max(values), 3) if values else None,
        }
    return await store_observer_cache(key, success_response({
        "latest": _execution_trace_payload(rows[0]) if rows else None,
        "recent": [_execution_trace_payload(row) for row in rows],
        "rollup": rollup,
        "sample_size": len(rows),
    }, "Live execution latency loaded"))


@router.get("/{deployment_id}/latency/latest")
async def get_deployment_latest_latency(
    deployment_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    deployment = await get_deployment_or_404(db, deployment_id, current_user)
    key = observer_key('latency/latest', deployment, current_user)
    cached = await read_observer_cache(key)
    if cached is not None:
        return cached
    row = (
        await db.execute(
            select(LiveExecutionTrace)
            .where(LiveExecutionTrace.deployment_id == deployment_id)
            .order_by(LiveExecutionTrace.candle_open_time.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return await store_observer_cache(key, success_response(_execution_trace_payload(row) if row else None, "Latest live execution latency loaded"))


@router.get("/{deployment_id}/pipeline-health")
async def get_deployment_pipeline_health(
    deployment_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    deployment = await get_deployment_or_404(db, deployment_id, current_user)
    key = observer_key('pipeline-health', deployment, current_user)
    cached = await read_observer_cache(key)
    if cached is not None:
        return cached
    health: dict[str, Any] = {
        "event_pipeline_enabled": settings.live_event_pipeline_enabled,
        "market_worker_enabled": settings.live_market_worker_enabled,
        "strategy_stream_enabled": settings.live_strategy_stream_enabled,
        "reconcile_worker_enabled": settings.live_reconcile_worker_enabled,
        "position_manager_worker_enabled": settings.live_position_manager_worker_enabled,
        "position_manager_broker_send_enabled": settings.live_position_manager_broker_send_enabled,
        "persistent_ctrader_enabled": settings.ctrader_persistent_connection_enabled,
        "legacy_runner_enabled": settings.live_legacy_runner_enabled,
        "deployment_running": deployment.status == "RUNNING",
        "auto_runner_enabled": bool(deployment.auto_runner_enabled),
        "auto_trade_enabled": bool(deployment.auto_trade_enabled),
        "workers": {},
        "redis_available": bool(redis_manager.is_available and redis_manager.client is not None),
        "disabled_flags": [
            name
            for name, enabled in (
                ("LIVE_EVENT_PIPELINE_ENABLED", settings.live_event_pipeline_enabled),
                ("LIVE_MARKET_WORKER_ENABLED", settings.live_market_worker_enabled),
                ("LIVE_STRATEGY_STREAM_ENABLED", settings.live_strategy_stream_enabled),
                ("LIVE_RECONCILE_WORKER_ENABLED", settings.live_reconcile_worker_enabled),
                ("CTRADER_PERSISTENT_CONNECTION_ENABLED", settings.ctrader_persistent_connection_enabled),
            )
            if not enabled
        ],
    }
    if bool(getattr(deployment, "partial_exit_enabled", False)) and not settings.live_position_manager_worker_enabled:
        health["disabled_flags"].append("LIVE_POSITION_MANAGER_WORKER_ENABLED")
    deployment_environment = str(deployment.mode or "DEMO").upper()
    broker_code = "UNKNOWN"
    if deployment.broker_account_id:
        linked_broker = (
            await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))
        ).scalar_one_or_none()
        broker_code = get_broker_code(linked_broker) if linked_broker else "UNKNOWN"
        metadata = linked_broker.metadata_json if linked_broker and isinstance(linked_broker.metadata_json, dict) else {}
        selected = metadata.get("ctrader_selected_account") if isinstance(metadata, dict) else None
        if isinstance(selected, dict):
            deployment_environment = "LIVE" if bool(selected.get("is_live")) or str(selected.get("account_type") or "").upper() == "LIVE" else "DEMO"
    health["deployment_environment"] = deployment_environment
    health["broker_code"] = broker_code
    health["pipeline_mode"] = "CTRADER_STREAM" if broker_code in {"CTRADER", "CTRADER_API"} else "LEGACY_POLLING"

    # Include a cheap DB-side market-data diagnostic in the same response. This
    # lets the UI distinguish "worker health endpoint failed" from "worker is up
    # but this deployment truly has no stored candles" without depending on the
    # separate candles request completing first.
    candle_row = (
        await db.execute(
            select(LiveMarketCandle.candle_time, LiveMarketCandle.source)
            .where(
                LiveMarketCandle.deployment_id == deployment.id,
                LiveMarketCandle.is_closed.is_(True),
            )
            .order_by(LiveMarketCandle.candle_time.desc())
            .limit(1)
        )
    ).one_or_none()
    candle_count = int((await db.execute(
        select(func.count(LiveMarketCandle.id)).where(
            LiveMarketCandle.deployment_id == deployment.id,
            LiveMarketCandle.is_closed.is_(True),
        )
    )).scalar() or 0)
    health["market_data"] = {
        "stored_count": candle_count,
        "latest_candle_time": candle_row.candle_time if candle_row else None,
        "latest_source": candle_row.source if candle_row else None,
    }

    if redis_manager.is_available and redis_manager.client is not None:
        bus = LiveEventBus(redis_manager.client)
        try:
            health["workers"] = await bus.get_health_many((
                "live_market_worker", "live_strategy_worker", "live_reconcile_worker",
                "live_position_manager_worker", "live_legacy_runner_worker", "live_tradelocker_candle_worker",
            ))
            market_health = health["workers"].get("live_market_worker") or {}
            connections = market_health.get("connections") if isinstance(market_health, dict) else {}
            health["connection"] = (connections or {}).get(deployment_environment) if isinstance(connections, dict) else None
        except Exception as exc:
            # Health is observer-only. A transient Redis read must not turn the
            # entire live page into a 500/eternal CHECKING state. Return DB/flag
            # diagnostics and expose the Redis error explicitly instead.
            for role in ("live_market_worker", "live_strategy_worker", "live_reconcile_worker", "live_position_manager_worker", "live_legacy_runner_worker", "live_tradelocker_candle_worker"):
                health["workers"].setdefault(role, None)
            health["connection"] = None
            health["redis_error"] = str(exc) or exc.__class__.__name__
    else:
        health["redis_error"] = "Redis is unavailable"
    response = success_response(health, "Live pipeline health loaded")
    if health.get('redis_error'):
        return response
    return await store_observer_cache(key, response, ttl=1)


@router.get("/{deployment_id}/broker-status")
async def get_deployment_broker_status(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if not row.broker_account_id:
        return success_response({"connected": False, "message": "No broker account connected to this deployment", "broker": None})
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == row.broker_account_id))).scalar_one_or_none()
    if broker is None:
        return success_response({"connected": False, "message": "Broker account not found", "broker": None})
    adapter = get_broker_adapter(broker, db)
    info = await adapter.get_account_info()
    connected = bool(info.get("connected"))
    broker.status = "CONNECTED" if connected else "ERROR"
    if connected:
        broker.last_connected_at = datetime.now(timezone.utc)
    broker.metadata_json = {
        **(broker.metadata_json or {}),
        "last_test": {
            "connected": connected,
            "message": info.get("message"),
            "account_login": info.get("account_login"),
            "server": info.get("server"),
            "balance": info.get("balance"),
            "equity": info.get("equity"),
            "currency": info.get("currency"),
        },
        "safe_message": info.get("message"),
        "provider": broker.broker_name,
    }
    await _write_log(db, row, "BROKER_STATUS_REFRESHED", info.get("message") or "Broker status refreshed", "INFO" if connected else "WARNING")
    await db.commit()
    await db.refresh(broker)
    return success_response({"connected": connected, "message": info.get("message"), "broker": _broker_safe(broker), "account_info": {k: v for k, v in info.items() if k != "raw"}})


@router.post("/{deployment_id}/sync-broker")
async def sync_deployment_broker(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    deployment = await get_deployment_or_404(db, deployment_id, current_user)
    try:
        result = await _sync_deployment_using_configured_transport(db, deployment)
        return success_response(result, f"{result.get('provider_code', 'Broker')} broker synced")
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        await db.rollback()
        message = str(exc)
        if "busy processing a live candle" in message.lower():
            raise HTTPException(status_code=409, detail=message)
        raise


@router.get("/{deployment_id}/broker-events")
async def list_deployment_broker_events(deployment_id: UUID, limit: int = 50, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await get_deployment_or_404(db, deployment_id, current_user)
    rows = (await db.execute(
        select(BrokerOrderEvent)
        .where(BrokerOrderEvent.deployment_id == deployment_id)
        .order_by(BrokerOrderEvent.created_at.desc())
        .limit(max(1, min(int(limit or 50), 200)))
    )).scalars().all()
    return success_response(dump_list(BrokerOrderEventOut, rows))



async def _set_live_sync(db: AsyncSession, row: StrategyDeployment, enabled: bool, interval_seconds: int | None = None) -> StrategyDeployment:
    settings = await get_platform_trading_settings(db)
    row.live_sync_interval_seconds = clamp_live_sync_interval(settings, interval_seconds or getattr(row, "live_sync_interval_seconds", None))
    row.live_sync_enabled = enabled
    if enabled:
        row.live_sync_error_count = 0
        row.live_sync_last_error = None
    await _write_log(db, row, "LIVE_SYNC_ENABLED" if enabled else "LIVE_SYNC_DISABLED", f"Live broker auto-sync {'enabled' if enabled else 'disabled'}", metadata={"interval_seconds": row.live_sync_interval_seconds})
    await db.commit()
    await db.refresh(row)
    return row


@router.post("/{deployment_id}/live-sync/enable")
async def enable_deployment_live_sync(deployment_id: UUID, payload: LiveSyncSettingsIn | None = None, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await require_active_subscription_for_live_trading(db, user_id_from(current_user))
    row = await get_deployment_or_404(db, deployment_id, current_user)
    return success_response(dump_one(StrategyDeploymentOut, await _set_live_sync(db, row, True, (payload.interval_seconds if payload else None))), "Live broker auto-sync enabled")


@router.post("/{deployment_id}/live-sync/disable")
async def disable_deployment_live_sync(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    return success_response(dump_one(StrategyDeploymentOut, await _set_live_sync(db, row, False)), "Live broker auto-sync disabled")


@router.patch("/{deployment_id}/live-sync/settings")
async def update_deployment_live_sync_settings(deployment_id: UUID, payload: LiveSyncSettingsIn, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    settings = await get_platform_trading_settings(db)
    row.live_sync_interval_seconds = clamp_live_sync_interval(settings, payload.interval_seconds)
    await _write_log(db, row, "LIVE_SYNC_INTERVAL_CHANGED", "Live broker auto-sync interval changed", metadata={"interval_seconds": row.live_sync_interval_seconds})
    await db.commit()
    await db.refresh(row)
    return success_response(dump_one(StrategyDeploymentOut, row), "Live broker auto-sync interval updated")


@router.get("/{deployment_id}/live-sync/status")
async def get_deployment_live_sync_status(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    settings = await get_platform_trading_settings(db)
    return success_response({
        "live_sync_enabled": bool(getattr(row, "live_sync_enabled", False)),
        "live_sync_interval_seconds": int(getattr(row, "live_sync_interval_seconds", 10) or 10),
        "last_live_sync_at": getattr(row, "last_live_sync_at", None),
        "last_broker_sync_at": getattr(row, "last_broker_sync_at", None),
        "live_sync_error_count": int(getattr(row, "live_sync_error_count", 0) or 0),
        "live_sync_last_error": getattr(row, "live_sync_last_error", None),
        "platform_auto_sync_enabled": bool(getattr(settings, "broker_auto_sync_enabled", True)),
    })

def _manual_order_enabled() -> bool:
    # Explicit operational opt-in. Never activate actual broker orders by simply
    # deploying this code. DEMO means actual TradeLocker demo orders, not mocks.
    return os.environ.get('LIVE_MANUAL_ORDER_TEST_ENABLED', 'false').strip().lower() == 'true'


@router.get("/{deployment_id}/manual-signal/status")
async def manual_signal_status(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    return success_response({
        'enabled': _manual_order_enabled(),
        'mode': row.mode,
        'running': row.status == 'RUNNING',
        'auto_trade_enabled': bool(row.auto_trade_enabled),
        'copy_trading_enabled': bool(row.copy_trading_enabled and settings.live_copy_trading_enabled),
        'copy_account_count': len(row.copy_broker_account_ids or []) if row.copy_trading_enabled else 0,
    })


@router.post("/{deployment_id}/manual-signal")
async def create_deployment_manual_signal(deployment_id: UUID, payload: ManualDeploymentSignalIn, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await require_active_subscription_for_live_trading(db, user_id_from(current_user))
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if not _manual_order_enabled():
        raise HTTPException(status_code=403, detail='Manual broker execution is disabled. Set LIVE_MANUAL_ORDER_TEST_ENABLED=true on the API service.')
    mode = str(row.mode or '').upper()
    if mode not in {'DEMO', 'LIVE'}:
        raise HTTPException(status_code=400, detail='Manual order verification requires a real connected DEMO or LIVE broker. PAPER/mock is forbidden.')
    expected = 'PLACE DEMO ORDER' if mode == 'DEMO' else 'PLACE LIVE ORDER'
    if payload.confirmation != expected:
        raise HTTPException(status_code=400, detail=f'Type {expected} to confirm actual broker order submission.')
    if row.status != 'RUNNING' or not row.auto_trade_enabled:
        raise HTTPException(status_code=409, detail='Deployment must be RUNNING with Auto Trade enabled. No signal was submitted.')
    if not row.broker_account_id:
        raise HTTPException(status_code=409, detail='Connect a primary broker account before submitting manual orders.')
    broker = (await db.execute(select(BrokerAccount).where(
        BrokerAccount.id == row.broker_account_id, BrokerAccount.user_id == row.user_id,
    ))).scalar_one_or_none()
    if broker is None or broker.status != 'CONNECTED' or str(broker.mode).upper() != mode:
        raise HTTPException(status_code=409, detail='Primary account is disconnected or has a DEMO/LIVE environment mismatch.')

    # Serialise concurrent/manual double-clicks on this deployment and reject
    # reuse of the same request UUID (including browser timeouts/retries).
    lock_key = int.from_bytes(hashlib.sha256(f'manual:{deployment_id}'.encode()).digest()[:8], 'big', signed=True)
    acquired = (await db.execute(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': lock_key})).scalar_one()
    if not acquired:
        raise HTTPException(status_code=409, detail='Another manual order request is in progress for this deployment.')
    prior = (await db.execute(select(LiveSignal.id).where(
        LiveSignal.deployment_id == deployment_id,
        LiveSignal.source == 'MANUAL',
        LiveSignal.raw_payload['manual_request_id'].astext == str(payload.request_id),
    ).limit(1))).scalar_one_or_none()
    if prior is not None:
        raise HTTPException(status_code=409, detail='This manual request ID was already recorded. Check orders before trying again.')

    now = datetime.now(timezone.utc)
    signal = LiveSignal(
        deployment_id=row.id,
        user_id=row.user_id,
        strategy_id=row.strategy_id,
        source='MANUAL',
        symbol=row.instrument,
        timeframe=row.timeframe,
        signal_type=payload.signal_type,
        side='LONG' if payload.signal_type == 'BUY' else 'SHORT',
        price=payload.price,
        # Distinct real-time event; never replay a historical strategy candle.
        candle_time=now,
        confidence=None,
        reason=payload.reason or 'Manual broker execution verification',
        raw_payload={
            'source': 'manual-live-order-verification',
            'manual_request_id': str(payload.request_id),
            'manual_confirmation_mode': mode,
            'strategy_stop_loss': str(payload.stop_loss),
            'strategy_target': str(payload.target),
            'price': str(payload.price),
            'signal_type': payload.signal_type,
        },
        status='RECEIVED',
    )
    row.last_signal_at = now
    db.add(signal)
    await db.flush()
    await _write_log(db, row, 'MANUAL_ORDER_VERIFICATION_REQUESTED',
                     f'Manual {payload.signal_type} {mode} broker execution requested',
                     metadata={'signal_id': str(signal.id), 'manual_request_id': str(payload.request_id),
                               'price': str(payload.price), 'stop_loss': str(payload.stop_loss),
                               'target': str(payload.target), 'copy_enabled': bool(row.copy_trading_enabled)})

    # Persist the intent BEFORE any broker call. The existing reconciliation
    # service claims it atomically and invokes the SAME execute_signal() used
    # by strategy-generated signals. The HTTP request must not wait for three
    # slow copy accounts and report a false failure after the primary fills.
    # Once claimed, an interrupted request is not automatically replayed:
    # broker reconciliation/operator review must resolve an uncertain outcome.
    await db.commit()
    await db.refresh(signal)
    return success_response({
        'signal': dump_one(LiveSignalOut, signal),
        'order': None,
        'message': 'Manual broker order queued for the existing live execution pipeline. Do NOT resubmit; monitor primary and copy orders.',
        'status': 'QUEUED',
        'request_id': str(payload.request_id),
    }, 'Manual broker order queued')


@router.get("/{deployment_id}/manual-signal/requests/{request_id}")
async def manual_signal_request_status(deployment_id: UUID, request_id: UUID,
                                       db: AsyncSession = Depends(get_db),
                                       current_user: dict = Depends(get_current_user)):
    deployment = await get_deployment_or_404(db, deployment_id, current_user)
    signal = (await db.execute(select(LiveSignal).where(
        LiveSignal.deployment_id == deployment_id,
        LiveSignal.source == 'MANUAL',
        LiveSignal.raw_payload['manual_request_id'].astext == str(request_id),
    ))).scalar_one_or_none()
    if signal is None:
        raise HTTPException(status_code=404, detail='Manual request not found')
    primary_order = (await db.execute(select(LiveOrder).where(
        LiveOrder.signal_id == signal.id,
        LiveOrder.broker_account_id == (await db.execute(select(StrategyDeployment.broker_account_id).where(
            StrategyDeployment.id == deployment_id))).scalar_one_or_none(),
    ).order_by(LiveOrder.created_at.desc()).limit(1))).scalar_one_or_none()
    # Display the result for EACH selected account. A successful primary is
    # not an all-copies-success acknowledgement. Missing rows are explicitly
    # NOT_RECORDED, not falsely reported as a successful copy execution.
    copies = [str(item) for item in (deployment.copy_broker_account_ids or [])
              if str(item) != str(deployment.broker_account_id)] if deployment.copy_trading_enabled else []
    copy_orders = (await db.execute(select(LiveOrder).where(
        LiveOrder.deployment_id == deployment_id, LiveOrder.signal_id == signal.id,
    ).order_by(LiveOrder.created_at.desc()))).scalars().all()
    latest_by_account = {}
    for order in copy_orders:
        latest_by_account.setdefault(str(order.broker_account_id), order)
    # A copy can end without a LiveOrder (primary fill unverified, deferred
    # copy skipped, pre-submit validation failure). Report the actual stage
    # from the durable copy lifecycle events instead of NOT_RECORDED.
    copy_events = []
    if any(account_id not in latest_by_account for account_id in copies):
        copy_events = await load_copy_events(db, deployment_id, signal.id)
    copy_results = []
    for account_id in copies:
        order = latest_by_account.get(account_id)
        if order is not None:
            copy_results.append({'account_id': account_id, 'status': order.status,
                                 'broker_order_id': order.broker_order_id,
                                 'error': (order.error_message or '')[:220]})
            continue
        resolved = resolve_copy_status_from_events(account_id, copy_events)
        copy_results.append({'account_id': account_id,
                             'status': resolved['status'] if resolved else 'NOT_RECORDED',
                             'broker_order_id': None,
                             'error': str(resolved.get('reason') or '')[:220] if resolved else None,
                             'stage': resolved.get('event_type') if resolved else None})
    return success_response({
        'request_id': str(request_id), 'signal_id': str(signal.id),
        'status': signal.status, 'rejection_reason': signal.rejection_reason,
        'primary_order_status': primary_order.status if primary_order else None,
        'primary_order_id': str(primary_order.id) if primary_order else None,
        'copy_results': copy_results,
        'copy_filled': sum(item['status'] in {'FILLED', 'RECONCILED'} for item in copy_results),
        'copy_expected': len(copy_results),
    })


@router.get("/{deployment_id}/final-qa")
async def get_deployment_final_qa(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await get_deployment_or_404(db, deployment_id, current_user)
    result = await build_final_live_qa(db, deployment_id, current_user)
    return success_response(result, result.get("summary") or "Final QA checked")


@router.post("/{deployment_id}/test-paper-order")
async def test_deployment_paper_order(deployment_id: UUID, payload: QaOrderTestIn | None = None, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    raise HTTPException(status_code=400, detail="PAPER order tests are deprecated. Use DEMO micro order verification with an approved broker account.")
    try:
        result = await run_paper_order_test(db, row, side=(payload.side if payload else "BUY"))
        return success_response(result, result.get("message") or "Paper order test completed")
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{deployment_id}/test-demo-micro-order")
async def test_deployment_demo_micro_order(deployment_id: UUID, payload: QaOrderTestIn, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await require_active_subscription_for_live_trading(db, user_id_from(current_user))
    row = await get_deployment_or_404(db, deployment_id, current_user)
    try:
        result = await run_demo_micro_order_test(db, row, confirm_demo_micro_order=bool(payload.confirm_demo_micro_order), side=payload.side or "BUY")
        return success_response(result, result.get("message") or "Demo micro order test completed")
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{deployment_id}/run-full-dry-test")
async def run_live_deployment_full_dry_test(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await get_deployment_or_404(db, deployment_id, current_user)
    job = await enqueue_dry_test(str(deployment_id))
    return success_response(job, "Full dry test queued; poll the job status endpoint")


@router.get("/{deployment_id}/run-full-dry-test/jobs/{job_id}")
async def get_live_deployment_full_dry_test_job(
    deployment_id: UUID, job_id: UUID,
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user),
):
    await get_deployment_or_404(db, deployment_id, current_user)
    result = await dry_test_status(str(deployment_id), str(job_id))
    return success_response(result, "Full dry test job status")

@router.post("/{deployment_id}/run-strategy-once")
async def run_live_strategy_once(deployment_id: UUID, payload: RunStrategyOnceIn | None = None, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    if payload is None or payload.execute:
        await require_active_subscription_for_live_trading(db, user_id_from(current_user))
    await get_deployment_or_404(db, deployment_id, current_user)
    result = await run_strategy_for_deployment(db, deployment_id, execute=(payload.execute if payload else True))
    return success_response(result, result.get("message") or "Strategy runner completed")

@router.post("/{deployment_id}/auto-runner/enable")
async def enable_deployment_auto_runner(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    await require_active_subscription_for_live_trading(db, user_id_from(current_user))
    row = await get_deployment_or_404(db, deployment_id, current_user)
    await _reject_auto_runner_on_follower(db, row)
    row.auto_runner_enabled = True
    row.live_sync_enabled = True
    row.live_sync_error_count = 0
    row.live_sync_last_error = None
    row.runner_error_count = 0
    row.runner_last_error = None
    now = datetime.now(timezone.utc)
    row.next_run_at = calculate_next_runner_at(now, row.timeframe, 1)
    await _write_log(db, row, "AUTO_RUNNER_ENABLED", "Auto runner enabled", metadata={"next_run_at": row.next_run_at.isoformat() if row.next_run_at else None})
    await db.commit()
    await db.refresh(row)
    return success_response(dump_one(StrategyDeploymentOut, row), "Auto runner enabled")


@router.post("/{deployment_id}/auto-runner/disable")
async def disable_deployment_auto_runner(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    row.auto_runner_enabled = False
    await _write_log(db, row, "AUTO_RUNNER_DISABLED", "Auto runner disabled")
    await db.commit()
    await db.refresh(row)
    return success_response(dump_one(StrategyDeploymentOut, row), "Auto runner disabled")


@router.post("/{deployment_id}/auto-runner/run-now", status_code=202)
async def run_deployment_auto_runner_now(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    # Queue the unchanged force=True runner; the HTTP request no longer waits
    # for the strategy calculation or broker execution.
    await get_deployment_or_404(db, deployment_id, current_user)
    job = await enqueue_dry_test(str(deployment_id), kind='runonce')
    return success_response(job, "Run Once queued; poll the job status endpoint")


@router.get("/{deployment_id}/auto-runner/run-now/jobs/{job_id}")
async def get_deployment_auto_runner_now_job(
    deployment_id: UUID, job_id: UUID,
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user),
):
    await get_deployment_or_404(db, deployment_id, current_user)
    return success_response(await dry_test_status(str(deployment_id), str(job_id), kind='runonce'), "Run Once job status")


@router.post("/{deployment_id}/refresh-candles")
async def refresh_deployment_broker_candles(deployment_id: UUID, count: int = 300, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    # Refresh is strategy-aware: first satisfy the strategy warm-up contract,
    # then refresh the latest broker bars.  The response still returns a normal
    # candle snapshot, augmented with warm-up status for the UI.
    deployment = await get_deployment_or_404(db, deployment_id, current_user)
    strategy = (await db.execute(select(Strategy).where(Strategy.id == deployment.strategy_id))).scalar_one_or_none()
    if strategy is None:
        raise HTTPException(status_code=400, detail="Deployment strategy was not found")
    params = strategy.parameters if isinstance(strategy.parameters, dict) else {}
    try:
        strategy_class, _, _ = resolve_strategy(str(strategy.id), str(strategy.name), params)
        profile = resolve_live_strategy_profile(strategy_class, params)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Strategy warm-up profile could not be resolved: {exc}") from exc

    # Never fetch a large warm-up inside this HTTP request. Queue the expensive
    # work and only refresh a small recent snapshot so the browser stays fast.
    history = await get_deployment_candle_history_status(db, deployment, profile.required_history_bars)
    queued = {"queued": False}
    if not history.get("ready"):
        queued = enqueue_history_warmup(deployment.id, profile.required_history_bars)
    latest = await refresh_deployment_candles(db, deployment_id, count=max(20, min(int(count or 300), 300)))
    # Re-read cheap DB status because the background worker may already have advanced.
    history = await get_deployment_candle_history_status(db, deployment, profile.required_history_bars)
    latest["history_required_count"] = profile.required_history_bars
    latest["history_stored_count"] = int(history.get("stored_count") or latest.get("stored_count") or 0)
    latest["history_ready"] = bool(history.get("ready"))
    latest["history_missing_count"] = int(history.get("missing_count") or 0)
    latest["history_warmup_queue"] = queued
    message = (
        f"Strategy history ready: {latest['history_stored_count']}/{profile.required_history_bars} closed candles"
        if latest["history_ready"]
        else f"Background history warm-up queued/running: {latest['history_stored_count']}/{profile.required_history_bars} closed candles"
    )
    return success_response(latest, message)


@router.get("/{deployment_id}/candles")
async def get_deployment_broker_candles(deployment_id: UUID, limit: int = 300, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    deployment = await get_deployment_or_404(db, deployment_id, current_user)
    key = observer_key('candles', deployment, current_user, limit=limit)
    cached = await read_observer_cache(key)
    if cached is not None:
        return cached
    result = await get_candle_snapshot(db, deployment_id, limit=limit)
    return await store_observer_cache(key, success_response(result), ttl=1)


async def _reject_funded_assigned_accounts(db: AsyncSession, account_ids) -> None:
    """Funded V1 Phase 5 cross-policy isolation: funded-assigned broker accounts are FUNDED-only."""
    from app.services.live.funded_account_state_service import funded_policy_blocks_account
    for account_id in account_ids:
        if not account_id:
            continue
        reason = await funded_policy_blocks_account(db, account_id)
        if reason:
            raise HTTPException(status_code=400, detail=f"{reason} (account {account_id}).")


async def _reject_auto_runner_on_follower(db: AsyncSession, row) -> None:
    from app.services.live.funded_copy_service import copy_schema_ready
    from app.db.models import FundedCopyFollower
    if not await copy_schema_ready(db):
        return
    leader = (await db.execute(select(FundedCopyFollower.source_deployment_id).where(
        FundedCopyFollower.target_deployment_id == row.id))).scalar_one_or_none()
    if leader is not None:
        raise HTTPException(status_code=400, detail="This deployment is a funded copy follower (execution-only). "
                            "Remove it from its source's followers before enabling its Auto Runner.")


@router.get("/{deployment_id}/funded-copy/followers")
async def get_deployment_funded_followers(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    from app.services.live.funded_copy_service import copy_schema_ready, follower_options
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED":
        raise HTTPException(status_code=400, detail="Funded copy trading is available for FUNDED deployments only.")
    if not await copy_schema_ready(db):
        return success_response({"available": False, "options": [], "reason": "Funded copy trading is not migrated on this server."})
    return success_response({"available": True, "options": await follower_options(db, row)})


@router.put("/{deployment_id}/funded-copy/followers")
async def set_deployment_funded_followers(deployment_id: UUID, payload: FundedCopyFollowersUpdate, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    from app.services.live.funded_copy_service import FundedCopyConfigError, copy_schema_ready, follower_options, set_followers
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if not await copy_schema_ready(db):
        raise HTTPException(status_code=400, detail="Funded copy trading is not migrated on this server.")
    targets = []
    for target_id in payload.target_deployment_ids:
        targets.append((await get_deployment_or_404(db, target_id, current_user)).id)  # same-user ownership
    try:
        await set_followers(db, row, targets)
    except FundedCopyConfigError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _write_log(db, row, "FUNDED_COPY_FOLLOWERS_UPDATED", "Funded copy followers updated",
                     metadata={"target_deployment_ids": [str(x) for x in targets]})
    await db.commit()
    return success_response({"available": True, "options": await follower_options(db, row)}, "Funded followers updated")


async def _funded_source_for_copy(db: AsyncSession, deployment_id: UUID, current_user: dict):
    from app.services.live.funded_copy_service import copy_schema_ready
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED":
        raise HTTPException(status_code=400, detail="Funded copy trading is available for FUNDED deployments only.")
    if not await copy_schema_ready(db):
        raise HTTPException(status_code=400, detail="Funded copy trading is not migrated on this server.")
    return row


async def _follower_static_reasons(db: AsyncSession, source: dict, spec: dict, current_user: dict, *,
                                   risk_values: bool = True):
    """Ownership, provider/environment and spec checks for one follower (no writes). (reasons, broker)"""
    from app.services.live.funded_follower_setup import broker_reasons, spec_reasons
    from app.db.models import FundedCopyFollower
    reasons = spec_reasons(spec, source, risk_values=risk_values)
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == spec["broker_account_id"]))).scalar_one_or_none()
    if broker is not None and str(broker.user_id) != str(user_id_from(current_user)):
        broker = None  # same message as missing: no cross-user existence leak
    reasons += broker_reasons(broker, source)
    if (await db.execute(select(FundedCopyFollower.id).where(
            FundedCopyFollower.target_deployment_id == UUID(source["id"])).limit(1))).scalar_one_or_none():
        reasons.append("This deployment is itself a follower; copy chains are not allowed")
    return reasons, broker


@router.post("/{deployment_id}/funded-copy/followers/check")
async def check_funded_follower(deployment_id: UUID, payload: FundedFollowerSpec, db: AsyncSession = Depends(get_db),
                                current_user: dict = Depends(get_current_user)):
    """Lightweight eligibility preflight for one new follower (selection time; nothing written).

    Ownership, CONNECTED broker, provider, DEMO/LIVE, funded profile/phase/rules/risk tiers, existing
    account assignment and duplicate/chain restrictions, from the database and the last saved account
    snapshot only. It never reads the broker, never walks closed-trade history and never runs the
    create-deployment dry run: the full funded validation (fresh broker read, loss floors and, for
    EXISTING_IN_PROGRESS, verified history derivation) runs once, server-side, at apply.
    """
    from app.services.live.funded_follower_setup import (account_state_reasons, currency_reasons, profile_reasons,
                                                         source_values)
    from app.db.models import FundedBrokerAccountState, FundedCopyFollower
    source = source_values(await _funded_source_for_copy(db, deployment_id, current_user))
    spec = payload.model_dump()
    checked_at = datetime.now(timezone.utc).isoformat()
    reasons, broker = await _follower_static_reasons(db, source, spec, current_user, risk_values=False)
    mapped = (await db.execute(select(StrategyDeployment.id)
                               .join(FundedCopyFollower, FundedCopyFollower.target_deployment_id == StrategyDeployment.id)
                               .where(FundedCopyFollower.source_deployment_id == UUID(source["id"]),
                                      StrategyDeployment.broker_account_id == spec["broker_account_id"]).limit(1))).scalar_one_or_none()
    if mapped:
        reasons.insert(0, "This broker account is already a follower of this deployment")
    financial: dict = {}
    if broker is not None:
        meta = broker.metadata_json if isinstance(broker.metadata_json, dict) else {}
        financial = _account_financial_view(broker, meta, meta.get("last_test") or {})
    try:
        profile, phases, risk_tiers = await validate_funded_profile_for_user(db, payload.funded_profile_id, user_id_from(current_user))
    except ValueError as exc:
        reasons.append(str(exc))
    else:
        reasons += profile_reasons(profile, phases, build_profile_snapshot(profile, phases, risk_tiers), spec)
        reasons += currency_reasons(financial, profile)
        phase = None if str(profile.challenge_type or "").upper() == "INSTANT" else spec.get("funded_phase_number")
        state = (await db.execute(select(FundedBrokerAccountState).where(
            FundedBrokerAccountState.broker_account_id == spec["broker_account_id"]))).scalar_one_or_none()
        reasons += account_state_reasons(state, spec, phase)
    in_progress = str(spec.get("funded_attach_mode") or "").upper() == "EXISTING_IN_PROGRESS"
    snapshot = {k: financial.get(k) for k in ("balance", "equity", "currency", "snapshot_at")} if financial else None
    return success_response({
        "ready": not reasons, "eligibility": "BLOCKED" if reasons else "ELIGIBLE", "reasons": reasons,
        "preflight": True, "broker": snapshot, "checked_at": checked_at,
        # What still runs later (server-side, fail closed):
        # EXISTING_IN_PROGRESS on TradeLocker: Save creates the follower stopped; history is verified at Start.
        "verification": "HISTORY_AT_START" if in_progress else "BROKER_AT_APPLY",
    }, "Follower is not eligible" if reasons else "Follower is eligible")


@router.post("/{deployment_id}/funded-copy/followers/apply")
async def apply_funded_followers(deployment_id: UUID, payload: FundedFollowersApply, db: AsyncSession = Depends(get_db),
                                 current_user: dict = Depends(get_current_user)):
    """Create each new follower through the normal create workflow, independently, then map followers.

    One follower's failure never blocks another. Followers are created stopped (Auto Trade and Auto
    Runner off); nothing starts trading automatically.
    """
    from app.services.live.funded_copy_service import (FundedCopyConfigError, follower_block_reasons, follower_options,
                                                       mapping_block_reasons, set_followers)
    from app.services.live.funded_follower_setup import duplicate_account_reasons, follower_payload, source_values
    from app.db.models import FundedCopyFollower
    source_row = await _funded_source_for_copy(db, deployment_id, current_user)
    source = source_values(source_row)
    keep_ids = []
    for target_id in payload.keep_deployment_ids:
        keep_ids.append(str((await get_deployment_or_404(db, target_id, current_user)).id))  # same-user ownership
    mapped_rows = (await db.execute(select(FundedCopyFollower.target_deployment_id, StrategyDeployment.broker_account_id)
                                    .join(StrategyDeployment, StrategyDeployment.id == FundedCopyFollower.target_deployment_id)
                                    .where(FundedCopyFollower.source_deployment_id == UUID(source["id"])))).all()
    mapped_accounts = {str(acc): str(t) for t, acc in mapped_rows if str(t) in keep_ids}
    specs = [s.model_dump() for s in payload.new_followers]
    dup = duplicate_account_reasons(specs, mapped_accounts)
    results, created = [], []
    for index, spec in enumerate(specs):
        reasons, broker = await _follower_static_reasons(db, source, spec, current_user)
        reasons = dup[index] + reasons
        entry = {"index": index, "broker_account_id": str(spec["broker_account_id"]), "created": False}
        if reasons:
            results.append({**entry, "reasons": reasons})
            continue
        try:
            body = await _create_deployment_impl(StrategyDeploymentCreate(**follower_payload(source, spec, broker.account_label)),
                                                 db, current_user, defer_in_progress_verification=True)
            new_id = str((body.get("data") or {}).get("id"))
            created.append(new_id)
            results.append({**entry, "created": True, "deployment_id": new_id, "reasons": []})
        except HTTPException as exc:
            await db.rollback()
            detail = exc.detail
            results.append({**entry, "reasons": [detail.get("message") if isinstance(detail, dict) else str(detail)]})
        except ValueError as exc:
            await db.rollback()
            results.append({**entry, "reasons": [str(exc)]})
    source_row = await get_deployment_or_404(db, deployment_id, current_user)  # re-read after per-follower commits
    targets, not_mapped = [], []
    for tid in keep_ids + created:
        target = await db.get(StrategyDeployment, UUID(tid))
        block = mapping_block_reasons(await follower_block_reasons(db, source_row, target))
        if block and tid not in keep_ids:
            not_mapped.append({"deployment_id": tid, "reasons": block})
            continue
        targets.append(tid)
    try:
        await set_followers(db, source_row, targets, keep_mapped=keep_ids)
    except FundedCopyConfigError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    for item in results:
        miss = next((n for n in not_mapped if n["deployment_id"] == item.get("deployment_id")), None)
        if miss:
            item.update(mapped=False, reasons=miss["reasons"])
        elif item.get("created"):
            item["mapped"] = True
    await _write_log(db, source_row, "FUNDED_COPY_FOLLOWERS_UPDATED", "Funded copy followers updated from Settings",
                     metadata={"target_deployment_ids": targets, "created": created})
    await db.commit()
    return success_response({"available": True, "results": results, "options": await follower_options(db, source_row)},
                            "Funded followers updated")


@router.get("/{deployment_id}/funded-copy/dispatches")
async def get_deployment_funded_copy_dispatches(deployment_id: UUID, limit: int = 50, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    from app.services.live.funded_copy_service import copy_schema_ready, dispatch_history
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if not await copy_schema_ready(db):
        return success_response([])
    return success_response(await dispatch_history(db, row.id, limit=max(1, min(int(limit), 200))))


@router.get("/{deployment_id}/funded-status")
async def get_deployment_funded_status(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED":
        return success_response({"account_policy_type": "STANDARD", "funded": None}, "Standard broker deployment")
    payload = await funded_status_payload(db, row)
    if payload is not None:
        payload["account"] = await _funded_account_block(db, row)
    return success_response(payload, "Funded live status loaded")


async def _funded_account_block(db: AsyncSession, row) -> dict | None:
    from app.services.live.funded_account_state_service import funded_account_status
    try:
        block = await funded_account_status(db, row.broker_account_id)
    except Exception as exc:  # the deployment view must still load
        logger.warning("FUNDED_ACCOUNT_STATUS_UNAVAILABLE error_type=%s", type(exc).__name__)
        return None
    if block is not None:
        try:
            block["profile_versions"] = await _funded_profile_versions(db, row)
        except Exception as exc:
            logger.warning("FUNDED_PROFILE_VERSION_UNAVAILABLE error_type=%s", type(exc).__name__)
    return block


async def _funded_profile_versions(db: AsyncSession, row) -> dict:
    """Phase 6: the deployment's frozen version vs the profile's current version (display only)."""
    from app.db.models import FundedAccountProfile
    from app.services.funded_backtest.v1_rules import snapshot_version
    profile = await db.get(FundedAccountProfile, row.funded_profile_id) if row.funded_profile_id else None
    frozen = snapshot_version(row.funded_profile_snapshot)
    latest = int(getattr(profile, "version", None) or frozen) if profile is not None else frozen
    snap_profile = dict((row.funded_profile_snapshot or {}).get("profile") or {})
    return {"deployment_version": frozen, "latest_version": latest,
            "update_available": profile is not None and bool(profile.is_active) and latest != frozen,
            "profile_active": bool(getattr(profile, "is_active", False)),
            "profile_name": snap_profile.get("name"),
            "source_template_id": snap_profile.get("source_template_id"),
            "source_template_version": snap_profile.get("source_template_version")}


async def _funded_account_action(db: AsyncSession, deployment_id: UUID, current_user: dict, action, message: str):
    from app.services.live.funded_account_state_service import FundedAccountStateError
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED" or not row.broker_account_id:
        raise HTTPException(status_code=400, detail="This is not a FUNDED deployment with a broker account.")
    try:
        await action(db, broker_account_id=row.broker_account_id, user_id=row.user_id)
        await db.commit()
    except FundedAccountStateError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload = await funded_status_payload(db, row)
    payload["account"] = await _funded_account_block(db, row)
    return success_response(payload, message)


@router.post("/{deployment_id}/funded/apply-profile-version")
async def apply_deployment_funded_profile_version(deployment_id: UUID, payload: FundedPhaseTransitionRequest,
                                                  db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    """Explicit only: move this account's funded deployments to the profile's current version.
    Entries stay blocked until a fresh verified broker snapshot re-validates the account (Start/Refresh)."""
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation is required.")
    from app.services.live.funded_account_state_service import FundedAccountStateError, apply_profile_version
    from app.services.funded_backtest.profile_versioning import profile_version_schema_ready
    if not await profile_version_schema_ready(db):
        raise HTTPException(status_code=503, detail={
            "code": "FUNDED_PROFILE_SCHEMA_NOT_READY",
            "message": "Apply migration 20270105_funded_profile_versions before applying a funded profile version.",
        })
    row = await get_deployment_or_404(db, deployment_id, current_user)
    try:
        from app.services.live.deployment_lock import account_execution_lock
        async with account_execution_lock(db, row.broker_account_id, wait_seconds=5.0) as held:
            if not held:
                raise FundedAccountStateError("This broker account is busy executing or reconciling an order. Stop and retry applying the profile version.")
            result = await apply_profile_version(db, row, user_id=user_id_from(current_user))
            await _write_log(db, row, "FUNDED_PROFILE_VERSION_APPLIED",
                             f"Funded profile version {result['from_version']} -> {result['to_version']} applied; revalidation required",
                             metadata=result)
            await db.commit()
    except FundedAccountStateError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    row = await get_deployment_or_404(db, deployment_id, current_user)
    status_payload = await funded_status_payload(db, row)
    status_payload["account"] = await _funded_account_block(db, row)
    status_payload["apply_result"] = result
    return success_response(status_payload, "Profile version applied; start or refresh the deployment to revalidate the account")


@router.post("/{deployment_id}/funded/confirm-official-pass")
async def confirm_deployment_funded_official_pass(deployment_id: UUID, payload: FundedOfficialPassConfirmRequest,
                                                  db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    """Manual only: the user confirms the prop firm's OFFICIAL pass after checking the firm portal."""
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation is required.")
    from app.services.live.funded_account_state_service import confirm_official_pass_for_account

    async def action(db, **kw):
        return await confirm_official_pass_for_account(db, note=payload.note, **kw)
    return await _funded_account_action(db, deployment_id, current_user, action,
                                        "Official pass confirmed; nothing else was changed")


@router.post("/{deployment_id}/funded/start-phase-transition")
async def start_deployment_funded_phase_transition(deployment_id: UUID, payload: FundedPhaseTransitionRequest,
                                                   db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    """Manual only: records that the user is setting up the next phase. Creates/assigns/enables nothing."""
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation is required.")
    from app.services.live.funded_account_state_service import start_phase_transition_for_account
    return await _funded_account_action(db, deployment_id, current_user, start_phase_transition_for_account,
                                        "Phase transition pending: add the next broker account and select its profile/phase manually")


@router.post("/{deployment_id}/funded-refresh")
async def refresh_deployment_funded_status(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED":
        raise HTTPException(status_code=400, detail="This is not a FUNDED deployment.")
    try:
        sync_result = await _sync_deployment_using_configured_transport(db, row)
        row = await get_deployment_or_404(db, deployment_id, current_user)
        decision = await evaluate_funded_guard(db, row, purpose="MANUAL_REFRESH", persist_decision=False, auto_pause_on_breach=True)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=f"Funded refresh failed: {exc}") from exc
    payload = await funded_status_payload(db, row)
    return success_response({"funded": payload, "decision": decision.to_dict(), "broker_sync": sync_result}, "Funded live guard refreshed")


@router.patch("/{deployment_id}/funded-risk-plan")
async def update_deployment_funded_risk_plan(deployment_id: UUID, payload: FundedRiskPlanUpdate, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED":
        raise HTTPException(status_code=400, detail="Funded risk plan can only be edited for FUNDED deployments.")
    if str(row.status or "").upper() == "RUNNING":
        raise HTTPException(status_code=400, detail="Pause or stop the deployment before changing funded risk policy.")
    open_positions = int((await db.execute(select(func.count(LivePosition.id)).where(LivePosition.deployment_id == row.id, LivePosition.status == "OPEN"))).scalar_one() or 0)
    if open_positions:
        raise HTTPException(status_code=400, detail="Close all open positions before changing funded risk policy.")
    data = payload.model_dump(mode="json")
    risk_mode = str(data.get("risk_mode") or "").upper()
    tiers = data.get("risk_tiers") or []
    if risk_mode == "DYNAMIC":
        try:
            validate_risk_tiers(tiers)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    row.funded_risk_mode = risk_mode
    row.funded_fixed_risk_pct = payload.fixed_risk_pct if risk_mode == "FIXED" else None
    row.funded_safety_buffer_pct = payload.safety_buffer_pct
    row.funded_configured_max_risk_pct = payload.configured_max_risk_pct
    if risk_mode == "DYNAMIC":
        row.funded_risk_plan_snapshot = tiers
    await add_funded_event(db, row, "FUNDED_RISK_PLAN_UPDATED", "Funded deployment risk plan updated", metadata={
        "risk_mode": risk_mode,
        "fixed_risk_pct": str(row.funded_fixed_risk_pct) if row.funded_fixed_risk_pct is not None else None,
        "safety_buffer_pct": str(row.funded_safety_buffer_pct),
        "configured_max_risk_pct": str(row.funded_configured_max_risk_pct) if row.funded_configured_max_risk_pct is not None else None,
        "tier_count": len(tiers),
    })
    await _write_log(db, row, "FUNDED_RISK_PLAN_UPDATED", "Funded risk plan updated", metadata={"risk_mode": risk_mode, "tier_count": len(tiers)})
    await db.commit()
    return success_response(await funded_status_payload(db, row), "Funded risk plan updated")


@router.post("/{deployment_id}/funded/advance-phase")
async def advance_deployment_funded_phase(deployment_id: UUID, payload: FundedPhaseAdvanceRequest, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() != "FUNDED":
        raise HTTPException(status_code=400, detail="This is not a FUNDED deployment.")
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation is required to advance a funded phase.")
    if str(row.status or "").upper() not in {"PAUSED", "STOPPED"}:
        raise HTTPException(status_code=400, detail="Pause or stop the deployment before advancing the funded phase.")
    open_positions = int((await db.execute(select(func.count(LivePosition.id)).where(LivePosition.deployment_id == row.id, LivePosition.status == "OPEN"))).scalar_one() or 0)
    if open_positions:
        raise HTTPException(status_code=400, detail="Close all open positions before advancing the funded phase.")
    state = (await db.execute(select(FundedLiveState).where(FundedLiveState.deployment_id == row.id))).scalar_one_or_none()
    if state is None or state.guard_status not in {"PASS_READY", "AWAITING_PROVIDER_TRANSITION"}:
        raise HTTPException(status_code=400, detail="Current funded phase is not PASS_READY.")
    phases = sorted((row.funded_profile_snapshot or {}).get("phases") or [], key=lambda x: int(x.get("sequence") or x.get("phase_number") or 0))
    current_no = int(row.funded_phase_number or state.phase_number or 0)
    idx = next((i for i, phase in enumerate(phases) if int(phase.get("phase_number") or 0) == current_no), None)
    if idx is None or idx + 1 >= len(phases):
        raise HTTPException(status_code=400, detail="No next funded phase exists for this profile.")
    next_phase = phases[idx + 1]
    selected_broker_id = payload.broker_account_id or row.broker_account_id
    if selected_broker_id is None:
        raise HTTPException(status_code=400, detail="A connected broker account is required for the next funded phase.")
    broker = await get_broker_account_or_404(db, selected_broker_id, current_user)
    await _validate_broker_for_user(db, selected_broker_id, current_user, row.mode, row.instrument, row.broker_symbol, row.instrument_key)
    profile_data = dict((row.funded_profile_snapshot or {}).get("profile") or {})
    fresh_info = await _fresh_funded_broker_info(broker, db, str(profile_data.get("account_currency") or "USD"))
    try:
        initial_size = _dec(profile_data.get("account_size"), "0")
        balance = _dec(fresh_info.get("balance"), "0")
        equity = _dec(fresh_info.get("equity"), "0")
        daily_floor = calculate_daily_floor(
            next_phase.get("daily_drawdown_mode"), initial_balance=initial_size,
            start_balance=balance, start_equity=equity,
            drawdown_pct=next_phase.get("daily_drawdown_pct"),
        )
        max_floor = calculate_max_loss_floor(
            next_phase.get("max_drawdown_mode"), initial_balance=initial_size,
            high_water_balance=max(initial_size, balance), high_water_equity=max(initial_size, equity),
            drawdown_pct=next_phase.get("max_drawdown_pct"),
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Next funded phase rule configuration is invalid: {exc}") from exc
    if equity <= _dec(daily_floor) or equity <= _dec(max_floor):
        raise HTTPException(status_code=400, detail=f"Selected next-phase broker equity {equity} is already at/below a funded loss floor (daily {daily_floor}, max {max_floor}).")
    row.broker_account_id = broker.id
    row.funded_phase_number = int(next_phase.get("phase_number"))
    await db.delete(state)
    await db.flush()
    await add_funded_event(db, row, "FUNDED_PHASE_ADVANCED", "Funded deployment advanced to the next provider phase", metadata={"from_phase": current_no, "to_phase": row.funded_phase_number, "broker_account_id": str(row.broker_account_id) if row.broker_account_id else None})
    await _write_log(db, row, "FUNDED_PHASE_ADVANCED", "Funded phase advanced explicitly", metadata={"from_phase": current_no, "to_phase": row.funded_phase_number})
    await db.commit()
    return success_response(await funded_status_payload(db, row), "Funded phase advanced; run a fresh funded readiness check before starting")


@router.get("/{deployment_id}")
async def get_deployment(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if not row.tradingview_secret:
        _ensure_tradingview_secret(row)
        await db.commit()
        await db.refresh(row)
    return success_response(dump_one(StrategyDeploymentOut, row))


@router.get("/{deployment_id}/settings/runtime")
async def get_deployment_runtime_settings(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    from ...services.live.order_preview_service import resolve_live_runtime_config
    row = await get_deployment_or_404(db, deployment_id, current_user)
    # Configuration resolution only: no candles, strategy execution or broker I/O.
    return success_response(await resolve_live_runtime_config(db, deployment=row))


@router.patch("/{deployment_id}")
async def update_deployment(deployment_id: UUID, payload: StrategyDeploymentUpdate, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    values = changed_settings(row, payload.model_dump(exclude_unset=True))

    def _locked_value_changed(field: str, incoming) -> bool:
        current = getattr(row, field, None)
        if incoming is None and current is None:
            return False
        if field == "broker_account_id":
            return str(incoming or "") != str(current or "")
        return str(incoming or "").strip().upper() != str(current or "").strip().upper()

    # Standard deployments may change their primary mode/account/instrument/timeframe while STOPPED.
    # RUNNING structural changes remain protected below by _guard_running_deployment_update().
    # Funded identity/phase fields still use their dedicated funded workflow.
    funded_identity_fields = ["account_policy_type", "funded_profile_id", "funded_phase_number", "funded_attach_mode"]
    if any(field in values and _locked_value_changed(field, values.get(field)) for field in funded_identity_fields):
        raise HTTPException(
            status_code=400,
            detail="Funded account policy/profile/phase identity cannot be changed from general deployment settings.",
        )
    structural_fields = ["mode", "broker_account_id", "instrument", "broker_symbol", "instrument_key", "exchange", "segment", "timeframe"]
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED" and any(
        field in values and _locked_value_changed(field, values.get(field)) for field in structural_fields
    ):
        raise HTTPException(
            status_code=400,
            detail="Funded deployment mode, broker account, instrument, and timeframe remain protected. Use the funded phase workflow where applicable.",
        )

    # Copy trading is intentionally configurable while RUNNING because it does not
    # change the strategy, candle source, instrument or primary broker account.
    if values.get("copy_trading_enabled") and str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":
        raise HTTPException(status_code=400, detail="FUNDED deployments use funded follower deployments (funded copy trading), not Standard copy accounts.")
    if {'copy_broker_account_ids', 'copy_trading_enabled', 'broker_account_id', 'mode'}.intersection(values):
        requested = values.get("copy_broker_account_ids", row.copy_broker_account_ids) or []
        deduped = []
        primary_id = values.get('broker_account_id', row.broker_account_id)
        primary = await get_broker_account_or_404(db, primary_id, current_user) if primary_id else None
        for account_id in requested:
            if str(account_id) == str(primary_id):
                continue
            broker = await get_broker_account_or_404(db, account_id, current_user)
            if str(getattr(broker, "status", "") or "").upper() != "CONNECTED":
                raise HTTPException(status_code=400, detail=f"Copy target {account_id} must be CONNECTED.")
            if primary is not None and str(broker.mode or "").upper() != str(primary.mode or "").upper():
                raise HTTPException(status_code=400, detail="Copy targets must use the same DEMO/LIVE environment as the primary account.")
            if str(account_id) not in {str(x) for x in deduped}:
                deduped.append(account_id)
        values["copy_broker_account_ids"] = [str(x) for x in deduped]
        if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() == "STANDARD":
            await _reject_funded_assigned_accounts(db, [primary_id] + (list(deduped) if values.get("copy_trading_enabled", row.copy_trading_enabled) else []))
        if values.get("copy_trading_enabled", row.copy_trading_enabled) and not deduped:
            raise HTTPException(status_code=400, detail="Select at least one connected copy-trading target account.")

    funded_plan_fields = {"funded_risk_mode", "funded_fixed_risk_pct", "funded_safety_buffer_pct", "funded_configured_max_risk_pct"}
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED" and funded_plan_fields.intersection(values):
        raise HTTPException(status_code=400, detail="Use the funded-risk-plan endpoint to update funded risk controls safely.")

    _validate_safe_deployment_values(values, row)
    if values.get("auto_runner_enabled") is True and not bool(getattr(row, "auto_runner_enabled", False)):
        await _reject_auto_runner_on_follower(db, row)
    if values.get("auto_trade_enabled") is True and not bool(getattr(row, "auto_trade_enabled", False)):
        evidence = await require_compatibility_evidence(db, row, values)
        # Authoritative server check retained. When the evidence step itself
        # just ran a fresh lightweight check (or the approval was minted
        # moments ago by one), repeating it adds only broker latency.
        compatibility = None if evidence == 'FRESH' else await run_live_compatibility_check(db, row.id, deep_strategy_check=False)
        if compatibility is not None and compatibility_failed(compatibility):
            failing = [c for c in compatibility.get("checks", []) if c.get("status") == "FAIL"]
            detail = failing[0].get("message") if failing else "Live compatibility check failed. Fix compatibility before enabling Auto Trade."
            raise HTTPException(status_code=400, detail=detail)
    await _guard_running_deployment_update(db, row, values)
    target_mode = str(values.get("mode", row.mode) or "DEMO").upper()
    target_broker_account_id = values.get("broker_account_id", row.broker_account_id)
    if "mode" in values:
        if target_mode == "PAPER":
            raise HTTPException(status_code=400, detail="PAPER deployments are deprecated. Use DEMO or LIVE broker deployment.")
        await get_deployable_strategy_or_400(db, row.strategy_id, target_mode)
        if target_mode in {"DEMO", "LIVE"} and not target_broker_account_id:
            raise HTTPException(status_code=400, detail="Broker account is required for DEMO and LIVE deployments.")
    if any(k in values for k in ["broker_account_id", "mode", "instrument", "exchange", "segment", "broker_symbol", "instrument_key"]):
        broker = await get_broker_account_or_404(db, target_broker_account_id, current_user) if target_broker_account_id else None
        merged_mapping = {
            "instrument": values.get("instrument", row.instrument),
            "exchange": values.get("exchange", row.exchange),
            "segment": values.get("segment", row.segment),
            "broker_symbol": values.get("broker_symbol", row.broker_symbol),
            "instrument_key": values.get("instrument_key", row.instrument_key),
        }
        if target_mode in {"DEMO", "LIVE"}:
            await _resolve_and_validate_broker_mapping(db, merged_mapping, broker)
            for key, value in merged_mapping.items():
                if key in values or not getattr(row, key, None):
                    values[key] = value
        await _validate_broker_for_user(db, target_broker_account_id, current_user, target_mode, values.get("instrument", row.instrument), values.get("broker_symbol", row.broker_symbol), values.get("instrument_key", row.instrument_key))
        if hasattr(row, "live_approved"):
            row.live_approved = True
        if hasattr(row, "live_approved_at"):
            row.live_approved_at = datetime.now(timezone.utc)
    for key, value in values.items():
        if key != "status" and hasattr(row, key):
            setattr(row, key, value)
    await _write_log(db, row, "DEPLOYMENT_UPDATED", "Deployment updated")
    await db.commit()
    await db.refresh(row)
    return success_response(dump_one(StrategyDeploymentOut, row), "Deployment updated")


@router.post("/{deployment_id}/start")
async def start_deployment(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":
        await require_active_paid_subscription_for_funded_live_trading(db, user_id_from(current_user))
    else:
        await require_active_subscription_for_live_trading(db, user_id_from(current_user))
        await _reject_funded_assigned_accounts(db, [row.broker_account_id])
    if str(row.mode or "").upper() == "PAPER":
        raise HTTPException(status_code=400, detail="PAPER deployments are deprecated. Please create a DEMO or LIVE broker deployment.")
    platform_check = await check_platform_mode_allowed(db, row.mode)
    if not platform_check.allowed:
        raise HTTPException(status_code=400, detail=platform_check.reason)
    await get_deployable_strategy_or_400(db, row.strategy_id, row.mode)
    if row.mode in {"DEMO", "LIVE"}:
        if hasattr(row, "live_approved"):
            row.live_approved = True
        if hasattr(row, "live_approved_at"):
            row.live_approved_at = datetime.now(timezone.utc)
    if str(getattr(row, "account_policy_type", "STANDARD") or "STANDARD").upper() == "FUNDED":
        from app.services.live.funded_account_state_service import FundedAccountStateError, ensure_account_state_for_deployment
        await _verify_deferred_in_progress_at_start(db, row)
        try:
            await ensure_account_state_for_deployment(db, row)
            await db.commit()
        except FundedAccountStateError as exc:
            await db.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await _refresh_stale_in_progress_initialization(db, row)
        try:
            await sync_deployment_broker_state(db, row.id)
            row = await get_deployment_or_404(db, deployment_id, current_user)
            funded_decision = await evaluate_funded_guard(db, row, purpose="START", persist_decision=True, auto_pause_on_breach=False)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=f"Funded guard is not ready: {exc}") from exc
        if not funded_decision.allowed_new_entry:
            await db.commit()
            raise HTTPException(status_code=400, detail=funded_decision.reason or "Funded guard blocked deployment start.")
    now = datetime.now(timezone.utc)
    row.status = "RUNNING"
    row.live_sync_enabled = True
    row.live_sync_error_count = 0
    row.live_sync_last_error = None
    row.started_at = now
    row.stopped_at = None
    row.last_heartbeat_at = now
    if bool(getattr(row, "auto_runner_enabled", False)) or getattr(row, "next_run_at", None) is None:
        row.next_run_at = calculate_next_runner_at(now, row.timeframe, 1)
    await _write_log(db, row, "DEPLOYMENT_STARTED", "Deployment started", metadata={"next_run_at": row.next_run_at.isoformat() if row.next_run_at else None})
    await db.commit()
    await db.refresh(row)
    return success_response(dump_one(StrategyDeploymentOut, row), "Deployment started")


@router.post("/{deployment_id}/pause")
async def pause_deployment(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    row.status = "PAUSED"
    await _write_log(db, row, "DEPLOYMENT_PAUSED", "Deployment paused")
    await db.commit()
    await db.refresh(row)
    return success_response(dump_one(StrategyDeploymentOut, row), "Deployment paused")


@router.post("/{deployment_id}/stop")
async def stop_deployment(deployment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    row = await get_deployment_or_404(db, deployment_id, current_user)
    row.status = "STOPPED"
    row.stopped_at = datetime.now(timezone.utc)
    await _write_log(db, row, "DEPLOYMENT_STOPPED", "Deployment stopped")
    await db.commit()
    await db.refresh(row)
    return success_response(dump_one(StrategyDeploymentOut, row), "Deployment stopped")

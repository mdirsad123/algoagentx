from __future__ import annotations

import json
import logging
import time as time_module
from io import BytesIO
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from math import ceil
from uuid import UUID, uuid4
from typing import Any

import pandas as pd
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import String, and_, cast, desc, func, or_, select, text, update
from sqlalchemy.orm import load_only
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import (
    backtest_limits_from_features,
    count_active_backtests,
    count_backtests_today,
    enforce_backtest_plan_limits,
    get_current_user,
    get_db,
    get_user_entitlements,
    require_feature,
)
from .strategies import VERSION_CHANGED_DETAIL, assert_strategy_backtest_access, backtest_option_meta, user_strategy_backtestable
from ...core.logging_config import get_activity_logger
from ...db.compat import as_uuid_or_str
from ...db.models import (
    CreditTransaction,
    CreditTransactionType,
    EquityCurve,
    Instrument,
    Timeframe,
    JobStatus,
    MarketData,
    PerformanceMetric,
    PnLCalendar,
    Strategy,
    StrategyRequest,
    Trade,
)
from ...schemas.backtests import BacktestCostPreviewRequest, BacktestRunRequest
from ...services.trading.cost_settings import TRADE_COST_FIELDS, trade_cost_fields
from ...services.backtest_service import BacktestError, BacktestService
from ...services.instrument_eligibility import backtest_block_reason
from ...services.credits.management import CreditManagementService
from ...services.metrics import MetricsCalculator
from ...services.notification_service import NotificationService
from ...services.pricing.backtest_pricing_service import BacktestPricingService
from ...services.billing.credit_cost_service import CreditCostService
from ...services.backtest_advanced_filters import apply_advanced_filters, build_filter_summary
from ...services.trade_chart_context import load_trade_chart_candles
from ...services.backtest_equity import iter_equity_events, equity_preview, persist_equity_events
from ...services.backtest_jobs import register_job, dispatch_job, guard_finalization, current_claim
from ...services.backtest_control import checkpoint
from ...utils.api_response import success_response
from ...utils.timezone import ensure_utc, iso_utc, format_kolkata_datetime, kolkata_date_key

router = APIRouter()
logger = logging.getLogger(__name__)
activity_logger = get_activity_logger()

# Large backtests can generate tens of thousands of trades. Persisting the full
# trade payload twice (dedicated trades rows + performance_metrics.trade_details)
# can create 100MB+ single INSERT parameters and cause asyncpg/Postgres connections
# to be closed mid-operation. Keep the legacy JSON fallback only for modest runs.
TRADE_DETAILS_FALLBACK_MAX_TRADES = 2000
TRADE_INSERT_BATCH_SIZE = 500
JOB_EQUITY_PREVIEW_MAX_POINTS = 5000



def _to_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def _to_int(value, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except Exception:
        return default


def _is_connection_closed_error(exc: Exception) -> bool:
    text_value = f"{exc.__class__.__name__}: {exc}".lower()
    markers = (
        "connectiondoesnotexisterror",
        "connection was closed",
        "underlying connection is closed",
        "connection is closed",
        "connection reset",
        "connection terminated",
    )
    return any(marker in text_value for marker in markers)


def _equity_point_value(point, default: float = 0.0) -> float:
    if isinstance(point, dict):
        return _to_float(point.get("equity", point.get("value")), default)
    if hasattr(point, "equity"):
        return _to_float(getattr(point, "equity", None), default)
    return _to_float(point, default)


def _equity_point_timestamp(point, fallback: datetime) -> datetime:
    raw = None
    if isinstance(point, dict):
        raw = point.get("timestamp") or point.get("time") or point.get("date")
    else:
        raw = getattr(point, "timestamp", None) or getattr(point, "time", None) or getattr(point, "date", None)
    if raw is not None:
        try:
            parsed = pd.to_datetime(raw, errors="coerce")
            if not pd.isna(parsed):
                return parsed.to_pydatetime()
        except Exception:
            pass
    return fallback


def _equity_point_json(point, fallback: datetime) -> dict:
    ts = _equity_point_timestamp(point, fallback)
    return {"timestamp": _ensure_aware_datetime(ts).isoformat() if ts is not None else None, "equity": _equity_point_value(point)}


def _parse_dt_or_none(value):
    if value in (None, ""):
        return None
    try:
        parsed = pd.to_datetime(value, errors="coerce")
        if pd.isna(parsed):
            return None
        dt = parsed.to_pydatetime()
        return dt.replace(tzinfo=None) if getattr(dt, "tzinfo", None) is not None else dt
    except Exception:
        return None


def _compute_running_capital(trades_data: list[dict], initial_capital: float) -> list[dict]:
    running = _to_float(initial_capital, 0.0)
    for trade in trades_data or []:
        pnl = _to_float(trade.get("pnl"), 0.0)
        running += pnl
        trade["final_capital_after_trade"] = running
        trade["running_capital"] = running
        trade["capital_after_trade"] = running
    return trades_data


def _trade_running_capital_value(trade: dict):
    for key in ("final_capital_after_trade", "running_capital", "capital_after_trade"):
        if trade.get(key) is not None:
            return trade.get(key)
    return None


def _equity_dates_look_synthetic(equity_data: list[dict], summary_start, summary_end, trades_data: list[dict]) -> bool:
    if not equity_data:
        return False
    first_eq = _parse_dt_or_none(equity_data[0].get("timestamp"))
    last_eq = _parse_dt_or_none(equity_data[-1].get("timestamp"))
    if not first_eq or not last_eq:
        return False
    start_dt = _parse_dt_or_none(summary_start)
    end_dt = _parse_dt_or_none(summary_end)
    trade_times = []
    for trade in trades_data or []:
        dt = _parse_dt_or_none(trade.get("exit_time") or trade.get("entry_time"))
        if dt:
            trade_times.append(dt)
    if not start_dt or not end_dt or not trade_times:
        return False
    selected_span_days = abs((end_dt - start_dt).days)
    equity_span_days = abs((last_eq - first_eq).days)
    trade_span_days = abs((max(trade_times) - min(trade_times)).days)
    if selected_span_days > 60 and equity_span_days < 30 and trade_span_days > 60:
        return True
    if selected_span_days > 60 and last_eq < max(trade_times) - timedelta(days=30):
        return True
    return False


def _rebuild_equity_from_trades(summary: dict, trades_data: list[dict]) -> list[dict]:
    initial = _to_float(summary.get("initial_capital"), 0.0)
    running = initial
    start_dt = _parse_dt_or_none(summary.get("start_date")) or datetime.utcnow()
    end_dt = _parse_dt_or_none(summary.get("end_date"))
    rows = [{"timestamp": _ensure_aware_datetime(datetime.combine(start_dt.date(), time(0, 0, 0))).isoformat(), "equity": running}]
    sorted_trades = sorted(trades_data or [], key=lambda t: _parse_dt_or_none(t.get("exit_time") or t.get("entry_time")) or datetime.max)
    for trade in sorted_trades:
        running += _to_float(trade.get("pnl"), 0.0)
        trade["final_capital_after_trade"] = running
        trade["running_capital"] = running
        trade["capital_after_trade"] = running
        ts = _parse_dt_or_none(trade.get("exit_time") or trade.get("entry_time"))
        if ts:
            rows.append({"timestamp": _ensure_aware_datetime(ts).isoformat(), "equity": running})
    final_cap = _to_float(summary.get("final_capital"), running)
    if end_dt:
        rows.append({"timestamp": _ensure_aware_datetime(datetime.combine(end_dt.date(), time(23, 59, 59))).isoformat(), "equity": final_cap})
    return rows




READY_BACKTEST_LIFECYCLES = {"PUBLISHED", "DEPLOYED", "BACKTEST_READY", "LIVE_APPROVED", "PRIVATE_DEPLOYED", "PRIVATE"}
BLOCKED_BACKTEST_LIFECYCLES = {"UNDER_DEVELOPMENT", "DRAFT", "WORKSPACE_CREATED", "NEEDS_CLARIFICATION", "SUBMITTED", "UNDER_REVIEW", "REJECTED", "ARCHIVED", "CANCELLED"}
READY_REQUEST_STATUSES = {"DEPLOYED", "PUBLISHED"}
BLOCKED_REQUEST_STATUSES = {"UNDER_DEVELOPMENT", "DRAFT", "WORKSPACE_CREATED", "NEEDS_CLARIFICATION", "SUBMITTED", "UNDER_REVIEW", "REJECTED", "ARCHIVED", "CANCELLED", "PENDING"}


_BACKTEST_TIMEFRAME_MINUTES = {
    "1m": 1, "3m": 3, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "45m": 45,
    "60m": 60, "1h": 60, "2h": 120, "4h": 240, "1d": 1440, "1w": 10080,
}


def _timeframe_minutes_for_coverage(timeframe: str) -> int | None:
    tf = str(timeframe or "").strip().lower()
    if tf in _BACKTEST_TIMEFRAME_MINUTES:
        return _BACKTEST_TIMEFRAME_MINUTES[tf]
    return None


def _expected_candles_for_range(start_dt: datetime, end_dt: datetime, timeframe: str, *, crypto_24_7: bool = False) -> int | None:
    minutes = _timeframe_minutes_for_coverage(timeframe)
    if not minutes or end_dt <= start_dt:
        return None
    # Daily/weekly estimates are intentionally not used for blocking intraday coverage.
    if minutes >= 1440:
        return None
    if crypto_24_7:
        return max(1, int((end_dt - start_dt).total_seconds() // (minutes * 60)) + 1)
    return None


def _strategy_has_backtest_code(strategy: Strategy) -> bool:
    params = strategy.parameters if isinstance(strategy.parameters, dict) else {}
    return bool(str(params.get("source_code") or "").strip() or params.get("code_attached") or params.get("codeAttached") or params.get("engine_mode") != "DYNAMIC_DB")


def _is_backtest_dropdown_eligible(strategy: Strategy, user_id: Any, request_status_by_id: dict[str, str]) -> bool:
    visibility = str(getattr(strategy, "visibility", "") or "PRIVATE").upper()
    lifecycle = str(getattr(strategy, "lifecycle_status", "") or "").upper()
    source_request_id = getattr(strategy, "source_request_id", None)
    request_status = str(request_status_by_id.get(str(source_request_id), "") or "").upper()

    if not _strategy_has_backtest_code(strategy):
        return False
    if lifecycle in BLOCKED_BACKTEST_LIFECYCLES or request_status in BLOCKED_REQUEST_STATUSES:
        return False
    # User-authored strategies: only while the exact current content is verified.
    if not user_strategy_backtestable(strategy):
        return False
    if visibility == "PUBLIC":
        return lifecycle in READY_BACKTEST_LIFECYCLES or not lifecycle
    if visibility == "PRIVATE" and str(getattr(strategy, "created_by", "")) == str(user_id):
        return lifecycle in READY_BACKTEST_LIFECYCLES or request_status in READY_REQUEST_STATUSES
    return False


async def _request_status_map_for_backtest_strategies(db: AsyncSession, strategies: list[Strategy]) -> dict[str, str]:
    request_ids = [getattr(strategy, "source_request_id", None) for strategy in strategies if getattr(strategy, "source_request_id", None)]
    if not request_ids:
        return {}
    try:
        rows = (await db.execute(select(StrategyRequest.id, StrategyRequest.status).where(StrategyRequest.id.in_(request_ids)))).all()
        return {str(req_id): str(status or "").upper() for req_id, status in rows}
    except Exception:
        return {}


def _advanced_filters_to_json(value) -> dict | None:
    if value is None or not bool(getattr(value, "enabled", False)):
        return None
    try:
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="json")
        if isinstance(value, dict):
            return value
    except Exception:
        return None
    return None


def _filter_meta_from_impact(impact: dict | None, payload_filters=None) -> dict:
    filters_json = _advanced_filters_to_json(payload_filters)
    if not impact and not filters_json:
        return {
            "advanced_filters": None,
            "filter_summary": None,
            "candles_before_filter": None,
            "candles_after_filter": None,
            "filter_reduction_pct": None,
        }

    return {
        "advanced_filters": filters_json,
        "filter_summary": (impact or {}).get("summary") or (build_filter_summary(payload_filters) if filters_json else None),
        "candles_before_filter": _to_int((impact or {}).get("total_candles_before_filter"), None),
        "candles_after_filter": _to_int((impact or {}).get("total_candles_after_filter"), None),
        "filter_reduction_pct": _to_float((impact or {}).get("filter_reduction_pct"), None),
    }


async def _get_backtest_filter_meta(db: AsyncSession, backtest_id: str) -> dict:
    columns = [
        "advanced_filters",
        "filter_summary",
        "candles_before_filter",
        "candles_after_filter",
        "filter_reduction_pct",
    ]
    available = []
    for column in columns:
        if await _column_exists(db, "performance_metrics", column):
            available.append(column)
    if not available:
        return _filter_meta_from_impact(None, None)

    select_sql = ", ".join(available)
    try:
        result = await db.execute(
            text(f"SELECT {select_sql} FROM performance_metrics WHERE id::text = :backtest_id LIMIT 1"),
            {"backtest_id": str(backtest_id)},
        )
        row = result.mappings().first()
        if not row:
            return _filter_meta_from_impact(None, None)
        data = dict(row)
        advanced_filters = data.get("advanced_filters")
        if isinstance(advanced_filters, str):
            try:
                advanced_filters = json.loads(advanced_filters)
            except Exception:
                advanced_filters = None
        return {
            "advanced_filters": advanced_filters,
            "filter_summary": data.get("filter_summary"),
            "candles_before_filter": _to_int(data.get("candles_before_filter"), None),
            "candles_after_filter": _to_int(data.get("candles_after_filter"), None),
            "filter_reduction_pct": _to_float(data.get("filter_reduction_pct"), None),
        }
    except Exception as exc:
        logger.warning("Unable to load advanced filter metadata for backtest %s: %s", backtest_id, exc)
        return _filter_meta_from_impact(None, None)

def _decimal(value, fallback: Decimal = Decimal("0")) -> Decimal:
    try:
        if value is None:
            return fallback
        return Decimal(str(value))
    except Exception:
        return fallback


def _as_uuid(value: str) -> UUID:
    return UUID(str(value))


def _parse_date_param(value, field_name: str = "date") -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    raw = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise HTTPException(status_code=422, detail=f"Invalid {field_name}. Use yyyy-mm-dd or dd-mm-yyyy.")


def _ensure_aware_datetime(value):
    """Return the canonical UTC instant for backtest/market timestamps.

    Older AlgoAgentX schemas may expose TIMESTAMP values without tzinfo even
    though those values represent UTC. Treating those values as Kolkata time
    shifts every trade by 5h30m, so naive timestamps are normalized as UTC.
    """
    return ensure_utc(value)


def _db_datetime_for_column(value, meta: dict | None):
    """Coerce a datetime to the physical PostgreSQL column's timezone contract.

    AlgoAgentX has legacy databases where ``trades.entry_time`` / ``exit_time``
    are ``timestamp without time zone`` even though the current SQLAlchemy model
    declares ``DateTime(timezone=True)``. asyncpg rejects an aware datetime for
    a timezone-naive PostgreSQL column (and vice versa).

    All AlgoAgentX market/backtest timestamps represent UTC. For a legacy naive
    column we therefore remove tzinfo *after* canonicalizing the instant to UTC;
    for ``timestamptz`` columns we keep the UTC-aware datetime. This makes the
    persistence layer safe before and after a schema migration.
    """
    dt = _ensure_aware_datetime(value)
    if dt is None:
        return None
    # pandas.Timestamp is a datetime subclass, but converting to a plain Python
    # datetime avoids driver-specific adaptation surprises in asyncpg.
    if hasattr(dt, "to_pydatetime"):
        dt = dt.to_pydatetime()

    meta = meta or {}
    data_type = str(meta.get("data_type") or "").strip().lower()
    udt_name = str(meta.get("udt_name") or "").strip().lower()

    # PostgreSQL reports:
    #   timestamp without time zone -> udt_name = timestamp
    #   timestamp with time zone    -> udt_name = timestamptz
    if "timestamp without time zone" in data_type or udt_name == "timestamp":
        return dt.replace(tzinfo=None)

    if data_type == "date":
        return dt.date()

    return dt


async def _table_exists(db: AsyncSession, table_name: str) -> bool:
    try:
        bind = db.get_bind()
        dialect = bind.dialect.name if bind is not None else ""
        if dialect == "sqlite":
            result = await db.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table' AND name = :name"),
                {"name": table_name},
            )
            return result.scalar() is not None

        result = await db.execute(
            text(
                """
                SELECT 1
                FROM information_schema.tables
                WHERE table_schema = current_schema()
                  AND table_name = :table_name
                LIMIT 1
                """
            ),
            {"table_name": table_name},
        )
        return result.scalar() is not None
    except Exception:
        return False




async def _column_exists(db: AsyncSession, table_name: str, column_name: str) -> bool:
    try:
        bind = db.get_bind()
        dialect = bind.dialect.name if bind is not None else ""
        if dialect == "sqlite":
            result = await db.execute(text(f"PRAGMA table_info({table_name})"))
            return any(row[1] == column_name for row in result.fetchall())

        result = await db.execute(
            text(
                """
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = :table_name
                  AND column_name = :column_name
                LIMIT 1
                """
            ),
            {"table_name": table_name, "column_name": column_name},
        )
        return result.scalar() is not None
    except Exception:
        return False
async def _column_udt_name(db: AsyncSession, table_name: str, column_name: str) -> str | None:
    try:
        bind = db.get_bind()
        dialect = bind.dialect.name if bind is not None else ""
        if dialect == "sqlite":
            result = await db.execute(text(f"PRAGMA table_info({table_name})"))
            for row in result.fetchall():
                if row[1] == column_name:
                    return str(row[2]).lower()
            return None

        result = await db.execute(
            text(
                """
                SELECT udt_name
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = :table_name
                  AND column_name = :column_name
                LIMIT 1
                """
            ),
            {"table_name": table_name, "column_name": column_name},
        )
        value = result.scalar()
        return str(value).lower() if value else None
    except Exception:
        return None


async def _table_columns_meta(db: AsyncSession, table_name: str) -> list[dict[str, str]]:
    bind = db.get_bind()
    dialect = bind.dialect.name if bind is not None else ""
    if dialect == "sqlite":
        result = await db.execute(text(f"PRAGMA table_info({table_name})"))
        rows = []
        for row in result.fetchall():
            rows.append({
                "column_name": row[1],
                "is_nullable": "NO" if row[3] else "YES",
                "data_type": str(row[2]).lower(),
                "udt_name": str(row[2]).lower(),
                "column_default": row[4],
            })
        return rows

    result = await db.execute(
        text(
            """
            SELECT
                column_name,
                is_nullable,
                data_type,
                udt_name,
                column_default
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = :table_name
            ORDER BY ordinal_position
            """
        ),
        {"table_name": table_name},
    )
    return [dict(row._mapping) for row in result]


def _default_perf_metric_value(
    column_name: str,
    payload: BacktestRunRequest,
    service_response,
    metrics: dict,
    winning_trades: int,
    losing_trades: int,
    total_trades: int,
):
    final_capital = _to_float(service_response.final_capital, 0.0)
    initial_capital = _to_float(payload.capital, 0.0)
    net_profit = _to_float(metrics.get("net_profit"), 0.0)
    trade_pnls = [_to_float(getattr(trade, "pnl", 0.0), 0.0) for trade in (service_response.result.trades or [])]
    wins = [p for p in trade_pnls if p > 0]
    losses = [abs(p) for p in trade_pnls if p < 0]
    return_pct = ((final_capital - initial_capital) / initial_capital * 100.0) if initial_capital else 0.0
    expectancy = (net_profit / total_trades) if total_trades else 0.0

    special_values = {
        "id": None,
        "user_id": as_uuid_or_str(payload.user_id) if hasattr(payload, "user_id") else None,
        "period": f"{payload.start_date.isoformat()} to {payload.end_date.isoformat()}",
        "strategy_id": payload.strategy_id,
        "instrument_id": payload.instrument_id,
        "timeframe": payload.timeframe,
        "start_date": payload.start_date,
        "end_date": payload.end_date,
        "initial_capital": _decimal(initial_capital),
        "final_capital": _decimal(final_capital),
        "net_profit": _decimal(net_profit),
        "max_drawdown": _decimal(metrics.get("max_drawdown", 0.0)),
        "sharpe_ratio": _decimal(metrics.get("sharpe_ratio", 0.0)),
        "sortino_ratio": _decimal(metrics.get("sortino_ratio", 0.0)),
        "calmar_ratio": _decimal(metrics.get("calmar_ratio", 0.0)),
        "win_rate": _decimal(metrics.get("win_rate", 0.0)),
        "total_trades": total_trades,
        "winning_trades": winning_trades,
        "losing_trades": losing_trades,
        "profit_factor": _decimal(metrics.get("profit_factor", 0.0)),
        "avg_win": _decimal((sum(wins) / len(wins)) if wins else 0.0),
        "avg_loss": _decimal((sum(losses) / len(losses)) if losses else 0.0),
        "expectancy": _decimal(expectancy),
        "return_pct": _decimal(return_pct),
        "status": "completed",
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    return special_values.get(column_name)


async def _resolve_backtest_fk_value(db: AsyncSession, table_name: str, backtest_id: str):
    udt_name = await _column_udt_name(db, table_name, "backtest_id")
    if udt_name in {"uuid"}:
        return _as_uuid(backtest_id)
    return backtest_id


def _uuid_or_bigint_for_column(meta: dict):
    """Return a safe primary-key value for legacy trades schemas.

    Some AlgoAgentX databases were created with trades.id as BIGINT while other
    migrations used UUID/TEXT.  The report must not lose the entire trade list
    because one legacy id type differs, so generate the id based on the real DB
    column type instead of the SQLAlchemy model assumption.
    """
    data_type = str(meta.get("data_type") or meta.get("udt_name") or "").lower()
    udt_name = str(meta.get("udt_name") or "").lower()
    if udt_name == "uuid" or data_type == "uuid":
        return uuid4()
    if any(token in data_type for token in ["bigint", "integer", "smallint", "int"]):
        return int(uuid4().int % 9_000_000_000_000_000_000)
    return str(uuid4())


def _default_trade_value(
    column_name: str,
    meta: dict,
    *,
    backtest_id: str,
    trades_fk_value,
    user_id: str,
    payload: BacktestRunRequest,
    trade,
):
    """Safe fallback for NOT NULL legacy columns on the trades table."""
    name = str(column_name).lower()
    udt_name = str(meta.get("udt_name") or "").lower()
    data_type = str(meta.get("data_type") or udt_name or "").lower()

    if name == "id":
        return _uuid_or_bigint_for_column(meta)
    if name == "backtest_id":
        return trades_fk_value
    if name == "user_id":
        return _as_uuid(user_id) if udt_name == "uuid" else str(user_id)
    if name == "strategy_id":
        return _as_uuid(payload.strategy_id) if udt_name == "uuid" else str(payload.strategy_id)
    if name == "instrument_id":
        return payload.instrument_id
    if name in {"created_at", "updated_at"} or "time" in data_type:
        if name in {"entry_time", "entry_datetime", "opened_at", "open_time"}:
            return _db_datetime_for_column(getattr(trade, "entry_datetime", None), meta)
        if name in {"exit_time", "exit_datetime", "closed_at", "close_time"}:
            return _db_datetime_for_column(getattr(trade, "exit_datetime", None), meta)
        return datetime.utcnow()
    if name == "side":
        return str(getattr(trade, "direction", "") or "")
    if name in {"direction", "trade_side"}:
        return str(getattr(trade, "direction", "") or "")
    if name == "symbol":
        return ""
    if name == "timeframe":
        return payload.timeframe
    if name in {"qty", "quantity", "volume", "lots", "lot_size"}:
        return int(_to_float(getattr(trade, "quantity", 0), 0))
    if name in {"entry_price", "open_price"}:
        return _decimal(getattr(trade, "entry_price", 0))
    if name in {"exit_price", "close_price"}:
        return _decimal(getattr(trade, "exit_price", 0))
    if name in {"pnl", "profit", "net_pnl"}:
        return _decimal(getattr(trade, "pnl", 0))
    if name in {"exit_type", "exit_reason", "status"}:
        return str(getattr(trade, "exit_reason", "closed") or "closed")
    if any(token in data_type for token in ["numeric", "decimal", "double", "real", "float"]):
        return Decimal("0")
    if any(token in data_type for token in ["bigint", "integer", "smallint", "int"]):
        return 0
    if data_type == "date":
        return payload.start_date
    if "bool" in data_type:
        return False
    if udt_name == "uuid":
        return uuid4()
    return ""


def _build_trade_insert_values(
    trade_columns_meta: list[dict],
    *,
    base_values: dict,
    backtest_id: str,
    trades_fk_value,
    user_id: str,
    payload: BacktestRunRequest,
    trade,
) -> dict:
    """Build a DB-compatible trade insert row.

    This keeps Phase 1 compatible with old AlgoAgentX DBs that have extra
    NOT NULL columns on trades. Without this, the insert fails silently inside
    the nested transaction and the report shows 0 trades while equity/PnL exist.
    """
    final_values = {}
    meta_by_column = {meta["column_name"]: meta for meta in trade_columns_meta}
    for column, meta in meta_by_column.items():
        if column in base_values:
            final_values[column] = base_values[column]
            continue
        if str(meta.get("is_nullable", "YES")).upper() == "NO" and not meta.get("column_default"):
            fallback = _default_trade_value(
                column,
                meta,
                backtest_id=backtest_id,
                trades_fk_value=trades_fk_value,
                user_id=user_id,
                payload=payload,
                trade=trade,
            )
            if fallback is not None:
                final_values[column] = fallback
    return final_values


def _trade_transparency_values(trade) -> dict:
    entry_price = _to_float(getattr(trade, "entry_price", None), 0.0)
    exit_price = _to_float(getattr(trade, "exit_price", None), 0.0)
    stop_loss = _to_float(getattr(trade, "stop_loss", None), 0.0)
    target = _to_float(getattr(trade, "target", None), 0.0)
    quantity = _to_float(getattr(trade, "quantity", None), 0.0)
    pnl = _to_float(getattr(trade, "pnl", None), 0.0)
    risk_points = _to_float(getattr(trade, "risk_points", None), 0.0) or abs(entry_price - stop_loss)
    reward_points = _to_float(getattr(trade, "reward_points", None), 0.0) or abs(target - entry_price)
    rr_ratio = _to_float(getattr(trade, "rr_ratio", None), 0.0) or ((reward_points / risk_points) if risk_points > 0 else 0.0)
    risk_amount = _to_float(getattr(trade, "risk_amount", None), 0.0) or (risk_points * quantity)
    reward_amount = _to_float(getattr(trade, "reward_amount", None), 0.0) or (reward_points * quantity)
    r_multiple = _to_float(getattr(trade, "r_multiple", None), 0.0) or ((pnl / risk_amount) if risk_amount > 0 else 0.0)
    return {
        "stop_loss": stop_loss or None,
        "target": target or None,
        "risk_points": risk_points or None,
        "reward_points": reward_points or None,
        "rr_ratio": rr_ratio or None,
        "risk_amount": risk_amount or None,
        "reward_amount": reward_amount or None,
        "r_multiple": r_multiple,
        "signal_reason": getattr(trade, "signal_reason", None),
    }



def _trade_json_from_service(service_response) -> list[dict]:
    """Return complete trade rows as JSON-safe data for report fallback.

    Some deployed databases still have legacy constraints on the trades table.
    Even when the dedicated trades insert fails, the report must not lose trade
    visibility, so we also persist a compact copy in performance_metrics.trade_details.
    """
    rows: list[dict] = []
    for trade in (getattr(getattr(service_response, "result", None), "trades", None) or []):
        risk_values = _trade_transparency_values(trade)
        row = {
            "entry_time": iso_utc(getattr(trade, "entry_datetime", None)),
            "exit_time": iso_utc(getattr(trade, "exit_datetime", None)),
            "side": getattr(trade, "direction", None),
            "quantity": _to_float(getattr(trade, "quantity", 0), None),
            "lot_size": _to_float(getattr(trade, "lot_size", None), None),
            "entry_price": _to_float(getattr(trade, "entry_price", None), None),
            "exit_price": _to_float(getattr(trade, "exit_price", None), None),
            "pnl": _to_float(getattr(trade, "pnl", None), None),
            "final_capital_after_trade": _to_float(getattr(trade, "capital_after_trade", None), None),
            "running_capital": _to_float(getattr(trade, "capital_after_trade", None), None),
            "capital_after_trade": _to_float(getattr(trade, "capital_after_trade", None), None),
            "exit_type": getattr(trade, "exit_reason", None),
            "exit_reason": getattr(trade, "exit_reason", None),
            "account_currency": getattr(trade, "account_currency", None),
            "currency_symbol": getattr(trade, "currency_symbol", None),
            "asset_class": getattr(trade, "asset_class", None),
            "quantity_mode": getattr(trade, "quantity_mode", None),
            "actual_risk_amount": _to_float(getattr(trade, "actual_risk_amount", None), None),
            "risk_ticks": _to_float(getattr(trade, "risk_ticks", None), None),
            "risk_pips": _to_float(getattr(trade, "risk_pips", None), None),
            "reward_ticks": _to_float(getattr(trade, "reward_ticks", None), None),
            "expected_reward_amount": _to_float(getattr(trade, "expected_reward_amount", None), None),
            "sl_mode": getattr(trade, "sl_mode", None),
            "position_size_mode": getattr(trade, "position_size_mode", None),
            "runtime_config_snapshot": getattr(trade, "runtime_config_snapshot", None),
            "instrument_spec_snapshot": getattr(trade, "instrument_spec_snapshot", None),
            "lifecycle_events": getattr(trade, "lifecycle_events", None) or [],
            **trade_cost_fields(trade),
            **{key: (_to_float(value, None) if key != "signal_reason" else value) for key, value in risk_values.items()},
        }
        rows.append(row)
    return rows


def _normalise_trade_detail_rows(value) -> list[dict]:
    """Decode trade_details JSONB/text into report-compatible rows."""
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return []
    if not isinstance(value, list):
        return []
    rows: list[dict] = []
    for trade_index, item in enumerate(value):
        if not isinstance(item, dict):
            continue
        row = _normalise_chart_trade_aliases(item, trade_index=trade_index)
        row["id"] = str(row.get("id")) if row.get("id") is not None else None
        row["quantity"] = _to_float(row.get("quantity"), None)
        for key in ["entry_price", "exit_price", "stop_loss", "target", "risk_points", "risk_ticks", "risk_pips", "reward_points", "reward_ticks", "rr_ratio", "risk_amount", "actual_risk_amount", "reward_amount", "expected_reward_amount", "r_multiple", "pnl", "lot_size", "final_capital_after_trade", "running_capital", "capital_after_trade"]:
            row[key] = _to_float(row.get(key), None)
        row["entry_time"] = _chart_iso_datetime(row.get("entry_time"))
        row["exit_time"] = _chart_iso_datetime(row.get("exit_time"))
        row["lifecycle_events"] = _jsonish(row.get("lifecycle_events")) or []
        if not row.get("risk_points") or not row.get("reward_points") or not row.get("risk_amount"):
            row.update(_risk_values_from_row(row))
        rows.append(row)
    return rows

def _risk_values_from_row(row: dict) -> dict:
    entry_price = _to_float(row.get("entry_price"), 0.0)
    stop_loss = _to_float(row.get("stop_loss"), 0.0)
    target = _to_float(row.get("target"), 0.0)
    quantity = _to_float(row.get("quantity"), 0.0)
    pnl = _to_float(row.get("pnl"), 0.0)
    risk_points = _to_float(row.get("risk_points"), 0.0) or (abs(entry_price - stop_loss) if stop_loss else 0.0)
    reward_points = _to_float(row.get("reward_points"), 0.0) or (abs(target - entry_price) if target else 0.0)
    rr_ratio = _to_float(row.get("rr_ratio"), 0.0) or ((reward_points / risk_points) if risk_points > 0 else 0.0)
    risk_amount = _to_float(row.get("risk_amount"), 0.0) or (risk_points * quantity)
    reward_amount = _to_float(row.get("reward_amount"), 0.0) or (reward_points * quantity)
    r_multiple = _to_float(row.get("r_multiple"), 0.0) or ((pnl / risk_amount) if risk_amount > 0 else 0.0)
    return {
        "stop_loss": _to_float(row.get("stop_loss"), None),
        "target": _to_float(row.get("target"), None),
        "risk_points": risk_points if risk_points else None,
        "reward_points": reward_points if reward_points else None,
        "rr_ratio": rr_ratio if rr_ratio else None,
        "risk_amount": risk_amount if risk_amount else None,
        "reward_amount": reward_amount if reward_amount else None,
        "r_multiple": r_multiple if risk_amount else None,
        "signal_reason": row.get("signal_reason"),
    }


def _trade_df_from_service(service_response) -> pd.DataFrame:
    if not service_response.result.trades:
        return pd.DataFrame(columns=["entry_time", "exit_time", "pnl"])
    return pd.DataFrame(
        [
            {
                "entry_time": trade.entry_datetime,
                "exit_time": trade.exit_datetime,
                "pnl": _to_float(trade.pnl),
            }
            for trade in service_response.result.trades
        ]
    )




def _service_equity_rows(service_response, start_date: date) -> list[dict]:
    return [{**row, "timestamp": row["timestamp"].isoformat()}
            for row in iter_equity_events(service_response.result)]


def _legacy_service_equity_rows(service_response, start_date: date) -> list[dict]:
    """Build API/DB equity rows while keeping engine equity_curve as List[float].

    BACKTEST-EQUITY-REGRESSION-FIX-1 restores the stable engine contract:
    result.equity_curve is a plain float list and result.equity_timestamps carries
    the matching real candle timestamps. This helper also remains backward
    compatible with older object/dict equity points.
    """
    result = getattr(service_response, "result", None)
    values = list(getattr(result, "equity_curve", []) or [])
    timestamps = list(getattr(result, "equity_timestamps", []) or [])

    rows: list[dict] = []
    fallback_base = datetime.combine(start_date, time(0, 0, 0))
    previous_ts = fallback_base

    for idx, value in enumerate(values):
        raw_ts = timestamps[idx] if idx < len(timestamps) else None
        if raw_ts is None and isinstance(value, dict):
            raw_ts = value.get("timestamp") or value.get("time") or value.get("date")
        elif raw_ts is None and hasattr(value, "timestamp"):
            raw_ts = getattr(value, "timestamp", None)

        fallback_ts = previous_ts + timedelta(minutes=1 if idx else 0)
        ts = _equity_point_timestamp({"timestamp": raw_ts}, fallback_ts)
        previous_ts = ts

        rows.append({
            "timestamp": _ensure_aware_datetime(ts).isoformat(),
            "equity": _equity_point_value(value),
        })
    # The engine may emit initial capital and the first equity change at the
    # same candle timestamp.  The DB primary key is (backtest_id, timestamp),
    # so persist the LAST point for each actual timestamp without inventing
    # artificial candle times or changing the underlying equity calculations.
    # Sort by real timestamp for a deterministic equity time series.
    latest_by_timestamp = {row["timestamp"]: row for row in rows}
    return [latest_by_timestamp[key] for key in sorted(latest_by_timestamp)]


def _equity_json_from_service(service_response, start_date: date) -> list[dict]:
    return _service_equity_rows(service_response, start_date)


def _downsample_rows(rows: list[dict], max_points: int = JOB_EQUITY_PREVIEW_MAX_POINTS) -> list[dict]:
    """Return an evenly sampled preview while preserving first/last points.

    Full equity data is still persisted in equity_curve. This only keeps the
    background job payload small enough for reliable polling and final commit.
    """
    if max_points <= 0 or len(rows) <= max_points:
        return rows
    if max_points == 1:
        return [rows[-1]]
    last = len(rows) - 1
    indexes = sorted({round(i * last / (max_points - 1)) for i in range(max_points)})
    return [rows[i] for i in indexes]


def _equity_df_from_service(service_response, start_date: date) -> pd.DataFrame:
    result = service_response.result
    if not result.equity_curve:
        return pd.DataFrame(columns=["timestamp", "equity"])
    return pd.DataFrame({"timestamp": pd.to_datetime(result.equity_timestamps),
                         "equity": result.equity_curve})


async def _quote_backtest_cost(
    db: AsyncSession,
    plan_code: str | None,
    strategy_id: str | None,
    instrument_id: int | None,
    timeframe: str,
    start_date: date,
    end_date: date,
    use_actual_candle_count: bool,
    candle_count_override: int | None = None,
    candle_count_mode_override: str | None = None,
    advanced_filters=None,
) -> dict:
    """PAY-BILL-5: admin-managed credit expense rules.

    Keep the legacy BacktestPricingService import untouched for compatibility, but
    route backtest debit/preview amounts through the new rule engine.
    """
    if candle_count_override is not None:
        candle_count = int(candle_count_override or 0)
    else:
        try:
            quote = await BacktestPricingService.quote_backtest_cost(
                db,
                timeframe=timeframe,
                start_date=start_date,
                end_date=end_date,
                instrument_id=instrument_id,
                strategy_parameters=None,
                use_actual_candle_count=use_actual_candle_count,
                plan_code=plan_code,
                candle_count_override=None,
                candle_count_mode_override=candle_count_mode_override,
            )
            candle_count = _to_int((quote.get("breakdown") or {}).get("candle_count"), 0)
        except Exception:
            candle_count = 0

    estimate = await CreditCostService.calculate_backtest_credit_cost(
        db,
        user_id=None,
        instrument_id=instrument_id,
        timeframe=timeframe,
        start_date=start_date,
        end_date=end_date,
        candle_count=candle_count,
        advanced_filters=advanced_filters,
    )
    estimate["breakdown"]["candle_count_mode"] = candle_count_mode_override or ("actual" if use_actual_candle_count else "estimated")
    return estimate




async def _advanced_filter_preview(
    db: AsyncSession,
    *,
    instrument_id: int | None,
    timeframe: str,
    start_date: date,
    end_date: date,
    advanced_filters,
) -> dict | None:
    """Calculate AF-2 preview details using the same filter path as actual runs."""
    if instrument_id is None or advanced_filters is None or not bool(getattr(advanced_filters, "enabled", False)):
        return None

    market_data_df = await BacktestService._fetch_market_data(db, instrument_id, timeframe, start_date, end_date)
    instrument_symbol, instrument_market = await BacktestService._get_instrument_details(db, instrument_id)
    _, impact = apply_advanced_filters(
        market_data_df,
        advanced_filters,
        timeframe=timeframe,
        instrument_symbol=instrument_symbol,
        instrument_market=instrument_market,
    )

    filters = impact.get("filters") or {}
    before_count = _to_int(impact.get("total_candles_before_filter"), 0)
    after_count = _to_int(impact.get("total_candles_after_filter"), before_count)
    removed = _to_int(impact.get("candles_removed"), max(before_count - after_count, 0))
    warnings = list(impact.get("warnings") or [])

    return {
        "enabled": True,
        "days_of_week": filters.get("days_of_week") or [],
        "session": filters.get("session") or "ALL",
        "custom_start_time": filters.get("custom_start_time"),
        "custom_end_time": filters.get("custom_end_time"),
        "timezone": filters.get("timezone") or "Asia/Kolkata",
        "summary": build_filter_summary(advanced_filters),
        "status": impact.get("status") or "ok",
        "total_candles_before_filter": before_count,
        "total_candles_after_filter": after_count,
        "candles_removed": removed,
        "filter_reduction_pct": float(impact.get("filter_reduction_pct") or 0.0),
        "minimum_candles_required": _to_int(impact.get("minimum_candles_required"), 0),
        "warning": impact.get("warning"),
        "warnings": warnings,
        "raw_impact": impact,
    }


async def _get_market_data_availability_guard(
    db: AsyncSession,
    instrument_id: int,
    timeframe: str,
    start_date: date,
    end_date: date,
) -> dict:
    requested_start = datetime.combine(start_date, time.min)
    requested_end = datetime.combine(end_date, time.max)

    instrument = await db.get(Instrument, instrument_id)
    symbol = str(getattr(instrument, "symbol", "") or "").upper()
    exchange = str(getattr(instrument, "exchange", "") or "").upper()
    market = str(getattr(instrument, "market", "") or "").upper()
    is_crypto = market == "CRYPTO" or exchange == "BINANCE" or any(token in symbol for token in ["BTC", "ETH", "USDT"])
    is_forex_like = market == "FOREX" or any(token in symbol for token in ["XAU", "XAG", "EUR", "GBP", "JPY", "USD"])
    boundary_tolerance_days = 3 if (is_forex_like or is_crypto) else 1

    overall = (
        await db.execute(
            select(
                func.min(MarketData.timestamp).label("available_start"),
                func.max(MarketData.timestamp).label("available_end"),
                func.count().label("total_count"),
            ).where(
                MarketData.instrument_id == instrument_id,
                MarketData.timeframe == timeframe,
            )
        )
    ).first()

    ranged = (
        await db.execute(
            select(
                func.min(MarketData.timestamp).label("range_start"),
                func.max(MarketData.timestamp).label("range_end"),
                func.count().label("record_count"),
            ).where(
                MarketData.instrument_id == instrument_id,
                MarketData.timeframe == timeframe,
                MarketData.timestamp >= requested_start,
                MarketData.timestamp <= requested_end,
            )
        )
    ).first()

    available_start = getattr(overall, "available_start", None) if overall else None
    available_end = getattr(overall, "available_end", None) if overall else None
    total_count = int(getattr(overall, "total_count", 0) or 0) if overall else 0
    range_start = getattr(ranged, "range_start", None) if ranged else None
    range_end = getattr(ranged, "range_end", None) if ranged else None
    record_count = int(getattr(ranged, "record_count", 0) or 0) if ranged else 0

    range_start_date = range_start.date() if range_start else None
    range_end_date = range_end.date() if range_end else None
    dataset_start_date = available_start.date() if available_start else None
    dataset_end_date = available_end.date() if available_end else None

    missing_before = False
    missing_after = False
    if record_count > 0 and range_start_date:
        missing_before = (range_start_date - start_date).days > boundary_tolerance_days
    elif dataset_start_date:
        missing_before = (dataset_start_date - start_date).days > boundary_tolerance_days

    if record_count > 0 and range_end_date:
        missing_after = (end_date - range_end_date).days > boundary_tolerance_days
    elif dataset_end_date:
        missing_after = (end_date - dataset_end_date).days > boundary_tolerance_days

    expected_count = _expected_candles_for_range(requested_start, requested_end, timeframe, crypto_24_7=is_crypto)
    missing_candles_estimate = max((expected_count or 0) - record_count, 0) if expected_count else 0
    coverage_pct = round((record_count / expected_count) * 100, 2) if expected_count else None
    has_large_intraday_gap = bool(expected_count and expected_count >= 100 and record_count > 0 and coverage_pct is not None and coverage_pct < 95)

    dataset_missing = total_count <= 0 or available_start is None or available_end is None
    blocked = dataset_missing or record_count <= 0 or missing_before or missing_after or has_large_intraday_gap

    if dataset_missing:
        message = "Market data is missing for this instrument/timeframe. Ask admin to import candles first."
        status_value = "error"
    elif record_count <= 0:
        message = (
            f"No candles found inside the selected range. DB dataset is available from "
            f"{available_start.date() if available_start else '—'} to {available_end.date() if available_end else '—'}. "
            "Import the missing date range or choose a date range inside available coverage."
        )
        status_value = "error"
    elif missing_before:
        message = (
            f"Selected start date is before available DB coverage. Requested {start_date.isoformat()}, "
            f"but first matched candle is {range_start.date() if range_start else available_start.date()}. "
            "Import older candles or move the start date forward."
        )
        status_value = "error"
    elif missing_after:
        message = (
            f"Selected end date is after available DB coverage. Requested {end_date.isoformat()}, "
            f"but last matched candle is {range_end.date() if range_end else available_end.date()}. "
            "Refresh missing candles or move the end date back."
        )
        status_value = "error"
    elif has_large_intraday_gap:
        message = (
            f"Market data has large gaps for {symbol or instrument_id} {timeframe}. "
            f"Found {record_count:,} candles, expected about {expected_count:,} for this 24/7 crypto range "
            f"({coverage_pct}% coverage). Refresh/import missing candles before running this backtest."
        )
        status_value = "error"
    else:
        message = "Market data available for selected range."
        status_value = "ok"

    return {
        "status": status_value,
        "available": not blocked,
        "blocked": blocked,
        "message": message,
        "instrument_id": instrument_id,
        "timeframe": timeframe,
        "requested_start": requested_start,
        "requested_end": requested_end,
        "requested_start_iso": requested_start.isoformat(),
        "requested_end_iso": requested_end.isoformat(),
        "available_start": range_start,
        "available_end": range_end,
        "available_start_iso": range_start.isoformat() if range_start else None,
        "available_end_iso": range_end.isoformat() if range_end else None,
        "dataset_start_iso": available_start.isoformat() if available_start else None,
        "dataset_end_iso": available_end.isoformat() if available_end else None,
        "missing_before": missing_before,
        "missing_after": missing_after,
        "record_count": record_count,
        "total_count": total_count,
        "boundary_tolerance_days": boundary_tolerance_days,
        "is_forex_like": is_forex_like,
        "is_crypto": is_crypto,
        "expected_candle_count": expected_count,
        "missing_candles_estimate": missing_candles_estimate,
        "coverage_pct": coverage_pct,
        "has_large_intraday_gap": has_large_intraday_gap,
    }


def _raise_market_data_unavailable(availability: dict) -> None:
    raise HTTPException(
        status_code=400,
        detail={
            "code": "MARKET_DATA_UNAVAILABLE",
            "message": availability.get("message") or (
                "Market data is missing for this instrument/timeframe/date range. "
                "Ask admin to import missing candles."
            ),
            "available_start": availability.get("available_start_iso"),
            "available_end": availability.get("available_end_iso"),
            "dataset_start": availability.get("dataset_start_iso"),
            "dataset_end": availability.get("dataset_end_iso"),
            "requested_start": availability.get("requested_start_iso"),
            "requested_end": availability.get("requested_end_iso"),
            "missing_before": bool(availability.get("missing_before")),
            "missing_after": bool(availability.get("missing_after")),
            "record_count": int(availability.get("record_count") or 0),
            "expected_candle_count": availability.get("expected_candle_count"),
            "missing_candles_estimate": availability.get("missing_candles_estimate"),
            "coverage_pct": availability.get("coverage_pct"),
            "has_large_intraday_gap": bool(availability.get("has_large_intraday_gap")),
            "action": "Ask admin to import/refresh missing candles for this instrument/timeframe/date range.",
        },
    )


async def _get_backtest_debit_map(db: AsyncSession, backtest_ids: list[str]) -> dict[str, dict]:
    if not backtest_ids:
        return {}

    rows = (
        await db.execute(
            select(
                CreditTransaction.backtest_id,
                CreditTransaction.id,
                CreditTransaction.amount,
                CreditTransaction.transaction_type,
                CreditTransaction.source,
            )
            .where(CreditTransaction.backtest_id.in_(backtest_ids))
            .order_by(CreditTransaction.created_at.desc())
        )
    ).all()

    debit_map: dict[str, dict] = {}
    for backtest_id, txn_id, amount, transaction_type, source in rows:
        key = str(backtest_id)
        if key not in debit_map:
            debit_map[key] = {
                "debit_transaction_id": None,
                "credit_cost": 0.0,
                "included_debited": 0.0,
                "wallet_debited": 0.0,
                "included_refunded": 0.0,
                "wallet_refunded": 0.0,
                "effective_credit_cost": 0.0,
            }

        tx_type = transaction_type.name if hasattr(transaction_type, "name") else str(transaction_type).upper()
        tx_source = str(source or "").lower()
        tx_amount = _to_float(amount)

        if tx_type == CreditTransactionType.DEBIT.name:
            if debit_map[key]["debit_transaction_id"] is None:
                debit_map[key]["debit_transaction_id"] = str(txn_id)

            debit_map[key]["credit_cost"] += tx_amount
            if tx_source == CreditManagementService.SOURCE_BACKTEST_INCLUDED_DEBIT:
                debit_map[key]["included_debited"] += tx_amount
            else:
                debit_map[key]["wallet_debited"] += tx_amount

        if tx_type == CreditTransactionType.REFUND.name:
            if tx_source == CreditManagementService.SOURCE_BACKTEST_INCLUDED_REFUND:
                debit_map[key]["included_refunded"] += tx_amount
            else:
                debit_map[key]["wallet_refunded"] += tx_amount

    for key in debit_map.keys():
        debit_total = float(debit_map[key]["credit_cost"])
        refund_total = float(debit_map[key]["included_refunded"] + debit_map[key]["wallet_refunded"])
        debit_map[key]["effective_credit_cost"] = max(debit_total - refund_total, 0.0)

    return debit_map


async def _serialize_summary(
    db: AsyncSession,
    row: PerformanceMetric,
    strategy_name: str | None = None,
    instrument_symbol: str | None = None,
    credit_cost: float | None = None,
    debit_transaction_id: str | None = None,
) -> dict:
    if strategy_name is None and row.strategy_id:
        strategy_name = (
            await db.execute(select(Strategy.name).where(Strategy.id == row.strategy_id))
        ).scalar_one_or_none()
    instrument_meta = None
    if row.instrument_id:
        instrument_meta = (
            await db.execute(
                select(Instrument).where(Instrument.id == row.instrument_id)
            )
        ).scalars().first()
        if instrument_symbol is None and instrument_meta is not None:
            instrument_symbol = instrument_meta.symbol

    filter_meta = await _get_backtest_filter_meta(db, str(row.id))

    overlay = await _professional_summary_overlay(db, str(row.id), [])
    instrument_spec = overlay.get("instrument_spec_snapshot") if isinstance(overlay.get("instrument_spec_snapshot"), dict) else {}
    if instrument_meta is not None:
        instrument_spec = {
            **(instrument_spec or {}),
            "symbol": getattr(instrument_meta, "symbol", None),
            "asset_class": getattr(instrument_meta, "asset_class", None),
            "account_currency": getattr(instrument_meta, "account_currency", None),
            "currency_symbol": getattr(instrument_meta, "currency_symbol", None),
            "quantity_mode": getattr(instrument_meta, "quantity_mode", None),
        }
    currency_payload = _infer_currency_payload(
        instrument_symbol=instrument_symbol,
        asset_class=overlay.get("asset_class") or (instrument_spec or {}).get("asset_class"),
        account_currency=overlay.get("account_currency") or (instrument_spec or {}).get("account_currency"),
        currency_symbol=overlay.get("currency_symbol") or (instrument_spec or {}).get("currency_symbol"),
        quantity_mode=overlay.get("quantity_mode") or (instrument_spec or {}).get("quantity_mode"),
        instrument_spec=instrument_spec,
    )

    return {
        "id": str(row.id),
        "strategy_id": row.strategy_id,
        "strategy_name": strategy_name,
        "instrument_id": row.instrument_id,
        "instrument_symbol": instrument_symbol,
        "timeframe": row.timeframe,
        "start_date": row.start_date.isoformat() if row.start_date else None,
        "end_date": row.end_date.isoformat() if row.end_date else None,
        "initial_capital": _to_float(row.initial_capital),
        "final_capital": _to_float(row.final_capital),
        "net_profit": _to_float(row.net_profit),
        "max_drawdown": _to_float(row.max_drawdown),
        "sharpe_ratio": _to_float(row.sharpe_ratio),
        "win_rate": _to_float(row.win_rate),
        "total_trades": _to_int(row.total_trades),
        "winning_trades": _to_int(getattr(row, "winning_trades", 0)),
        "losing_trades": _to_int(getattr(row, "losing_trades", 0)),
        "profit_factor": _to_float(getattr(row, "profit_factor", None)),
        "credit_cost": credit_cost,
        "effective_credit_cost": credit_cost,
        "debit_transaction_id": debit_transaction_id,
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": (row.__dict__.get("updated_at").isoformat() if row.__dict__.get("updated_at") else None),
        "return_pct": _to_float(getattr(row, "return_pct", None), None),
        "avg_win": _to_float(getattr(row, "avg_win", None), None),
        "avg_loss": _to_float(getattr(row, "avg_loss", None), None),
        "expectancy": _to_float(getattr(row, "expectancy", None), None),
        "account_currency": currency_payload.get("account_currency"),
        "currency_symbol": currency_payload.get("currency_symbol"),
        "asset_class": currency_payload.get("asset_class"),
        "quantity_mode": currency_payload.get("quantity_mode"),
        "is_legacy_currency": currency_payload.get("is_legacy_currency"),
        "position_size_mode": overlay.get("position_size_mode"),
        "sl_mode": overlay.get("sl_mode"),
        "rr_ratio": _to_float(overlay.get("rr_ratio"), None),
        "risk_percent": _to_float(overlay.get("risk_percent"), None),
        "avg_lot_size": _to_float(overlay.get("avg_lot_size"), None),
        "avg_quantity": _to_float(overlay.get("avg_quantity"), None),
        **{key: overlay[key] for key in COST_SUMMARY_KEYS if key in overlay},
        # asyncpg expects JSON/JSONB values passed through raw text() SQL to be
        # JSON-encoded strings. Passing a Python dict here raises:
        #   dict object has no attribute encode
        # Keep reads backward-compatible by decoding strings in _get_backtest_filter_meta().
        "advanced_filters": json.dumps(filter_meta.get("advanced_filters")) if filter_meta.get("advanced_filters") is not None else None,
        "filter_summary": filter_meta.get("filter_summary"),
        "candles_before_filter": filter_meta.get("candles_before_filter"),
        "candles_after_filter": filter_meta.get("candles_after_filter"),
        "filter_reduction_pct": filter_meta.get("filter_reduction_pct"),
        "runtime_config_snapshot": overlay.get("runtime_config_snapshot"),
        "instrument_spec_snapshot": overlay.get("instrument_spec_snapshot"),
        "runtime_summary": _runtime_summary_text(overlay.get("runtime_config_snapshot"), filter_meta.get("filter_summary")),
        "strategy_version": overlay.get("strategy_version"),
    }


async def _save_backtest_payload(
    db: AsyncSession,
    *,
    user_id: str,
    payload: BacktestRunRequest,
    service_response,
    metrics: dict,
) -> str:
    backtest_uuid = uuid4()
    backtest_id = str(backtest_uuid)

    win_rate = Decimal(str(metrics.get("win_rate", 0.0)))
    total_trades = int(service_response.total_trades or 0)
    winning_trades = int(round(total_trades * float(win_rate))) if total_trades > 0 else 0
    losing_trades = max(total_trades - winning_trades, 0)

    filter_meta = _filter_meta_from_impact(service_response.advanced_filter_impact, payload.advanced_filters)

    insert_values = {
        "id": backtest_id,
        "user_id": as_uuid_or_str(user_id),
        "strategy_id": payload.strategy_id,
        "instrument_id": payload.instrument_id,
        "timeframe": payload.timeframe,
        "period": f"{payload.start_date.isoformat()} to {payload.end_date.isoformat()}",
        "start_date": payload.start_date,
        "end_date": payload.end_date,
        "initial_capital": _decimal(payload.capital),
        "final_capital": _decimal(service_response.final_capital),
        "net_profit": _decimal(metrics.get("net_profit")),
        "max_drawdown": _decimal(metrics.get("max_drawdown")),
        "sharpe_ratio": _decimal(metrics.get("sharpe_ratio")),
        "win_rate": win_rate,
        "total_trades": total_trades,
        "winning_trades": winning_trades,
        "losing_trades": losing_trades,
        "profit_factor": _decimal(metrics.get("profit_factor")),
        "return_pct": _decimal(metrics.get("return_pct")),
        "avg_win": _decimal(metrics.get("avg_win")),
        "avg_loss": _decimal(metrics.get("avg_loss")),
        "expectancy": _decimal(metrics.get("expectancy")),
        # asyncpg JSONB raw text() inserts require a JSON-encoded string, not a Python dict.
        # Without this, advanced filter runs fail with: dict object has no attribute encode.
        "advanced_filters": json.dumps(filter_meta.get("advanced_filters")) if filter_meta.get("advanced_filters") is not None else None,
        "filter_summary": filter_meta.get("filter_summary"),
        "candles_before_filter": filter_meta.get("candles_before_filter"),
        "candles_after_filter": filter_meta.get("candles_after_filter"),
        "filter_reduction_pct": _decimal(filter_meta.get("filter_reduction_pct"), Decimal("0")) if filter_meta.get("filter_reduction_pct") is not None else None,
        "account_currency": getattr(service_response.result, "account_currency", None),
        "currency_symbol": getattr(service_response.result, "currency_symbol", None),
        "quantity_mode": getattr(service_response.result, "quantity_mode", None),
        "runtime_config_snapshot": json.dumps(getattr(service_response, "runtime_config", None)) if getattr(service_response, "runtime_config", None) is not None else None,
        "instrument_spec_snapshot": json.dumps(getattr(service_response, "instrument_spec", None)) if getattr(service_response, "instrument_spec", None) is not None else None,
        "professional_summary": json.dumps(getattr(service_response.result, "summary", {}) or {}),
        "risk_engine_version": (getattr(service_response.result, "summary", {}) or {}).get("risk_engine_version"),
        "pnl_engine_version": (getattr(service_response.result, "summary", {}) or {}).get("pnl_engine_version"),
        "warnings": json.dumps(service_response.warnings or []),
        "rejected_trade_count": int(getattr(service_response, "rejected_trade_count", 0) or 0),
        "rejection_reasons": json.dumps(getattr(service_response, "rejection_reasons", {}) or {}),
        "trade_details": (
            json.dumps(_trade_json_from_service(service_response))
            if total_trades <= TRADE_DETAILS_FALLBACK_MAX_TRADES
            else json.dumps([])
        ),
        "status": "completed",
    }

    column_meta = await _table_columns_meta(db, "performance_metrics")
    available_columns = [meta["column_name"] for meta in column_meta]
    missing_columns = sorted(set(insert_values.keys()) - set(available_columns))
    if missing_columns:
        logger.warning(
            "performance_metrics is missing columns %s; persisting compatible subset only",
            ", ".join(missing_columns),
        )

    if not available_columns:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "DB_MIGRATION_REQUIRED",
                "message": "performance_metrics table is missing required backtest columns. Run scripts/backtest_performance_metrics_safe_migration.sql and retry.",
                "migration": "scripts/backtest_performance_metrics_safe_migration.sql",
            },
        )

    final_insert_values = {column: insert_values[column] for column in available_columns if column in insert_values}
    class _PayloadShim:
        pass
    payload_shim = _PayloadShim()
    payload_shim.user_id = user_id
    payload_shim.strategy_id = payload.strategy_id
    payload_shim.instrument_id = payload.instrument_id
    payload_shim.timeframe = payload.timeframe
    payload_shim.start_date = payload.start_date
    payload_shim.end_date = payload.end_date
    payload_shim.capital = payload.capital

    for meta in column_meta:
        column = meta["column_name"]
        if column in final_insert_values:
            continue
        if str(meta.get("is_nullable", "YES")).upper() == "NO" and not meta.get("column_default"):
            fallback = _default_perf_metric_value(
                column,
                payload_shim,
                service_response,
                metrics,
                winning_trades,
                losing_trades,
                total_trades,
            )
            if fallback is None:
                data_type = str(meta.get("data_type") or meta.get("udt_name") or "").lower()
                if any(token in data_type for token in ["int", "numeric", "double", "real", "decimal"]):
                    fallback = 0
                elif data_type == "date":
                    fallback = payload.start_date
                elif "time" in data_type:
                    fallback = datetime.utcnow()
                elif meta.get("udt_name") == "uuid":
                    fallback = None
                else:
                    fallback = ""
            if fallback is not None:
                final_insert_values[column] = fallback

    columns_sql = ", ".join(final_insert_values.keys())
    values_sql = ", ".join(f":{column}" for column in final_insert_values.keys())
    await db.execute(
        text(f"INSERT INTO performance_metrics ({columns_sql}) VALUES ({values_sql})"),
        final_insert_values,
    )
    await db.flush()

    trades_fk_value = await _resolve_backtest_fk_value(db, "trades", backtest_id)
    equity_fk_value = await _resolve_backtest_fk_value(db, "equity_curve", backtest_id)
    pnl_fk_value = await _resolve_backtest_fk_value(db, "pnl_calendar", backtest_id)

    if await _table_exists(db, "metrics"):
        try:
            async with db.begin_nested():
                for metric_name in ["net_profit", "win_rate", "max_drawdown", "sharpe_ratio", "profit_factor"]:
                    await db.execute(
                        text(
                            """
                            INSERT INTO metrics (id, backtest_id, name, value)
                            VALUES (:id, :backtest_id, :name, :value)
                            """
                        ),
                        {
                            "id": str(uuid4()),
                            "backtest_id": backtest_id,
                            "name": metric_name,
                            "value": _to_float(metrics.get(metric_name)),
                        },
                    )
        except Exception as exc:
            logger.warning("Failed to persist metrics rows for backtest %s: %s", backtest_id, exc)

    if service_response.result.trades:
        try:
            async with db.begin_nested():
                trade_columns_meta = await _table_columns_meta(db, "trades")
                trade_columns = {meta["column_name"] for meta in trade_columns_meta}
                trade_meta_by_column = {meta["column_name"]: meta for meta in trade_columns_meta}
                pending_rows: list[dict] = []
                pending_keys: tuple[str, ...] | None = None

                async def flush_trade_batch() -> None:
                    nonlocal pending_rows, pending_keys
                    if not pending_rows or not pending_keys:
                        return
                    columns_sql = ", ".join(pending_keys)
                    values_sql = ", ".join(f":{column}" for column in pending_keys)
                    await db.execute(
                        text(f"INSERT INTO trades ({columns_sql}) VALUES ({values_sql})"),
                        pending_rows,
                    )
                    pending_rows = []
                    pending_keys = None

                for trade in service_response.result.trades:
                    base_values = {
                        "id": _uuid_or_bigint_for_column(next((meta for meta in trade_columns_meta if meta["column_name"] == "id"), {"data_type": "bigint", "udt_name": "int8"})),
                        "backtest_id": trades_fk_value,
                        "instrument_id": payload.instrument_id,
                        "entry_time": _db_datetime_for_column(
                            trade.entry_datetime, trade_meta_by_column.get("entry_time")
                        ),
                        "exit_time": _db_datetime_for_column(
                            trade.exit_datetime, trade_meta_by_column.get("exit_time")
                        ),
                        "side": trade.direction,
                        "quantity": _decimal(getattr(trade, "quantity", 0.0)),
                        "lot_size": _decimal(getattr(trade, "lot_size", None)),
                        "account_currency": getattr(trade, "account_currency", None),
                        "currency_symbol": getattr(trade, "currency_symbol", None),
                        "asset_class": getattr(trade, "asset_class", None),
                        "quantity_mode": getattr(trade, "quantity_mode", None),
                        "entry_price": _decimal(trade.entry_price),
                        "exit_price": _decimal(trade.exit_price),
                        "pnl": _decimal(trade.pnl),
                        "final_capital_after_trade": _decimal(getattr(trade, "capital_after_trade", None)),
                        "running_capital": _decimal(getattr(trade, "capital_after_trade", None)),
                        "capital_after_trade": _decimal(getattr(trade, "capital_after_trade", None)),
                        "exit_type": trade.exit_reason,
                        "exit_reason": trade.exit_reason,
                        "actual_risk_amount": _decimal(getattr(trade, "actual_risk_amount", None)),
                        "risk_ticks": _decimal(getattr(trade, "risk_ticks", None)),
                        "risk_pips": _decimal(getattr(trade, "risk_pips", None)),
                        "reward_ticks": _decimal(getattr(trade, "reward_ticks", None)),
                        "expected_reward_amount": _decimal(getattr(trade, "expected_reward_amount", None)),
                        "sl_mode": getattr(trade, "sl_mode", None),
                        "position_size_mode": getattr(trade, "position_size_mode", None),
                        "runtime_config_snapshot": json.dumps(getattr(trade, "runtime_config_snapshot", None)) if getattr(trade, "runtime_config_snapshot", None) is not None else None,
                        "instrument_spec_snapshot": json.dumps(getattr(trade, "instrument_spec_snapshot", None)) if getattr(trade, "instrument_spec_snapshot", None) is not None else None,
                        "lifecycle_events": json.dumps(getattr(trade, "lifecycle_events", None) or []),
                    }
                    base_values.update({key: (_decimal(value) if isinstance(value, (int, float)) else value) for key, value in _trade_transparency_values(trade).items()})
                    base_values.update({key: (None if value is None else _decimal(value)) for key, value in trade_cost_fields(trade).items()})
                    insert_trade_values = _build_trade_insert_values(
                        trade_columns_meta,
                        base_values={key: value for key, value in base_values.items() if key in trade_columns},
                        backtest_id=backtest_id,
                        trades_fk_value=trades_fk_value,
                        user_id=user_id,
                        payload=payload,
                        trade=trade,
                    )
                    if not insert_trade_values:
                        continue

                    row_keys = tuple(insert_trade_values.keys())
                    if pending_keys is not None and row_keys != pending_keys:
                        await flush_trade_batch()
                    if pending_keys is None:
                        pending_keys = row_keys
                    pending_rows.append(insert_trade_values)
                    if len(pending_rows) >= TRADE_INSERT_BATCH_SIZE:
                        await flush_trade_batch()

                await flush_trade_batch()
        except Exception as exc:
            if total_trades > TRADE_DETAILS_FALLBACK_MAX_TRADES:
                logger.exception(
                    "Failed to persist trades for large backtest %s. The legacy JSON fallback was intentionally skipped to avoid an oversized DB payload. Error: %s",
                    backtest_id,
                    exc,
                )
                raise
            logger.exception("Failed to persist trades for backtest %s. Report will use performance_metrics.trade_details fallback when available. Error: %s", backtest_id, exc)

    if service_response.result.equity_curve:
        try:
            async with db.begin_nested():
                checkpoint("equity_persistence")
                await persist_equity_events(db, equity_fk_value, service_response.result)
        except Exception:
            # An incomplete equity history must not be silently reported as a
            # successful saved backtest.  The enclosing transaction decides
            # whether to fail/rollback the backtest, rather than hiding this.
            logger.exception("Failed to persist required equity curve for backtest %s", backtest_id)
            raise

    if service_response.result.trades:
        try:
            pnl_map: dict[date, Decimal] = {}
            for trade in service_response.result.trades:
                if not trade.exit_datetime:
                    continue
                day_key = kolkata_date_key(trade.exit_datetime)
                if not day_key:
                    continue
                day = date.fromisoformat(day_key)
                pnl_map[day] = pnl_map.get(day, Decimal("0")) + _decimal(trade.pnl)

            if pnl_map:
                async with db.begin_nested():
                    for day, pnl in pnl_map.items():
                        db.add(PnLCalendar(backtest_id=pnl_fk_value, date=day, pnl=pnl))
        except Exception as exc:
            logger.warning("Failed to persist pnl calendar for backtest %s: %s", backtest_id, exc)

    return backtest_id



def _runtime_section_rows(runtime_config: dict | None) -> list[list[Any]]:
    cfg = runtime_config if isinstance(runtime_config, dict) else {}
    if not cfg:
        return [["Snapshot Status", "Runtime settings snapshot was not available for this older backtest."]]
    risk = cfg.get("risk") if isinstance(cfg.get("risk"), dict) else {}
    sl_tp = cfg.get("sl_tp") if isinstance(cfg.get("sl_tp"), dict) else {}
    execution = cfg.get("execution") if isinstance(cfg.get("execution"), dict) else {}
    tm = cfg.get("trade_management") if isinstance(cfg.get("trade_management"), dict) else {}
    params = cfg.get("strategy_params") if isinstance(cfg.get("strategy_params"), dict) else {}

    def yn(value: Any) -> str:
        return "ON" if bool(value) else "OFF"

    rows: list[list[Any]] = [
        ["Risk · Initial Capital", risk.get("initial_capital")],
        ["Risk · Capital Risk %", risk.get("risk_percent")],
        ["Risk · Position Size Mode", risk.get("position_size_mode")],
        ["Risk · Fixed Lot Size", risk.get("fixed_lot_size")],
        ["Risk · Max Lot Cap", risk.get("max_lot_cap")],
        ["Risk · Max Quantity Cap", risk.get("max_quantity_cap")],
        ["SL/TP · RR Ratio", sl_tp.get("rr_ratio")],
        ["SL/TP · SL Mode", sl_tp.get("sl_mode")],
        ["SL/TP · Fixed Price Risk %", sl_tp.get("fixed_price_risk_pct")],
        ["SL/TP · ATR Period", sl_tp.get("atr_period")],
        ["SL/TP · ATR Multiplier", sl_tp.get("atr_multiplier")],
        ["SL/TP · Swing Lookback", sl_tp.get("swing_lookback")],
        ["Execution · Entry Mode", execution.get("entry_mode")],
        ["Execution · Exit On Opposite Signal", yn(execution.get("exit_on_opposite_signal"))],
        ["Execution · Allow Long", yn(execution.get("allow_long"))],
        ["Execution · Allow Short", yn(execution.get("allow_short"))],
        ["Execution · Max Trades Per Day", execution.get("max_trades_per_day")],
        ["Execution · Max Open Positions", execution.get("max_open_positions")],
        ["Trade Mgmt · Break Even Enabled", yn(tm.get("break_even_enabled"))],
        ["Trade Mgmt · Break Even Trigger R", tm.get("break_even_trigger_r")],
        ["Trade Mgmt · Trailing Stop Enabled", yn(tm.get("trailing_enabled"))],
        ["Trade Mgmt · Trailing Mode", tm.get("trailing_mode")],
        ["Trade Mgmt · Trail Start R", tm.get("trail_start_r")],
        ["Trade Mgmt · Trail ATR Multiplier", tm.get("trail_atr_multiplier")],
        ["Trade Mgmt · Partial Exit Enabled", yn(tm.get("partial_exit_enabled"))],
        ["Trade Mgmt · Partial Exit At R", tm.get("partial_exit_at_r")],
        ["Trade Mgmt · Partial Exit Percent", tm.get("partial_exit_percent")],
    ]
    for key, value in params.items():
        rows.append([f"Strategy Params · {key}", value])
    return rows


def _runtime_summary_text(runtime_config: dict | None, filter_summary: str | None = None) -> str:
    cfg = runtime_config if isinstance(runtime_config, dict) else {}
    if not cfg:
        base = "Runtime snapshot unavailable"
    else:
        risk = cfg.get("risk") if isinstance(cfg.get("risk"), dict) else {}
        sl_tp = cfg.get("sl_tp") if isinstance(cfg.get("sl_tp"), dict) else {}
        tm = cfg.get("trade_management") if isinstance(cfg.get("trade_management"), dict) else {}
        parts: list[str] = []
        risk_value = risk.get("risk_percent")
        if risk_value is not None:
            try:
                rv = float(risk_value)
                risk_label = f"Risk {rv * 100:g}%" if abs(rv) <= 1 else f"Risk {rv:g}%"
            except Exception:
                risk_label = f"Risk {risk_value}"
            parts.append(risk_label)
        rr_value = sl_tp.get("rr_ratio")
        if rr_value is not None:
            parts.append(f"RR 1:{rr_value}")
        sl_mode = sl_tp.get("sl_mode")
        if sl_mode:
            parts.append(f"{str(sl_mode).replace('_', ' ').title()} SL")
        pos_mode = risk.get("position_size_mode")
        if pos_mode:
            if str(pos_mode).upper() == "FIXED_LOT" and risk.get("fixed_lot_size") is not None:
                parts.append(f"Fixed Lot {risk.get('fixed_lot_size')}")
            else:
                parts.append(str(pos_mode).replace('_', ' ').title())
        if tm.get("break_even_enabled"):
            parts.append("Breakeven ON")
        if tm.get("trailing_enabled"):
            parts.append("Trail ON")
        if tm.get("partial_exit_enabled"):
            parts.append("Partial Exit ON")
        base = " · ".join(parts) if parts else "Runtime snapshot captured"
    if filter_summary:
        base = f"{base} · Advanced Filters: {filter_summary}"
    return base


def _excel_percent_value(value):
    """Return a workbook-friendly percent fraction while preserving missing values."""
    numeric = _to_float(value, None)
    if numeric is None:
        return None
    return numeric / 100.0 if abs(numeric) > 1 else numeric


def _excel_result_label(value) -> str:
    numeric = _to_float(value, 0.0)
    if numeric > 0:
        return "Green"
    if numeric < 0:
        return "Red"
    return "Neutral"


def _date_key_from_trade(trade: dict) -> str | None:
    """Return the reporting day in Asia/Kolkata for a trade instant.

    Trade timestamps remain canonical UTC. Daily/monthly report buckets are
    display/report concepts and therefore use the product display timezone.
    """
    raw = (trade or {}).get("exit_time") or (trade or {}).get("entry_time")
    if not raw:
        return None
    key = kolkata_date_key(raw)
    return key or None


def _month_key_from_date(value) -> str | None:
    try:
        parsed = pd.to_datetime(value, errors="coerce")
        if pd.isna(parsed):
            return None
        return parsed.strftime("%Y-%m")
    except Exception:
        return None


def _excel_cell_value(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, default=str, ensure_ascii=False)
        except Exception:
            return str(value)
    return value


def _excel_safe_dataframe(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return frame
    return frame.map(_excel_cell_value) if hasattr(frame, "map") else frame.applymap(_excel_cell_value)


def _json_flat_rows(value: Any, prefix: str = "") -> list[list[Any]]:
    rows: list[list[Any]] = []
    if isinstance(value, dict):
        for key, child in value.items():
            label = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(child, (dict, list)):
                rows.extend(_json_flat_rows(child, label))
            else:
                rows.append([label, child])
    elif isinstance(value, list):
        for index, child in enumerate(value):
            label = f"{prefix}[{index}]" if prefix else f"[{index}]"
            if isinstance(child, (dict, list)):
                rows.extend(_json_flat_rows(child, label))
            else:
                rows.append([label, child])
    elif prefix:
        rows.append([prefix, value])
    return rows


def _build_detail_export_frames(detail: dict):
    summary = detail.get("summary", {}) if isinstance(detail, dict) else {}
    trades = detail.get("trades", []) if isinstance(detail, dict) else []
    pnl_calendar = detail.get("pnl_calendar", []) if isinstance(detail, dict) else []
    equity_curve = detail.get("equity_curve", []) if isinstance(detail, dict) else []

    date_range = ""
    if summary.get("start_date") or summary.get("end_date"):
        date_range = f"{summary.get('start_date') or '-'} to {summary.get('end_date') or '-'}"

    summary_rows = [
        ["Backtest ID", summary.get("id")],
        ["Strategy", summary.get("strategy_name")],
        ["Instrument", summary.get("instrument_symbol")],
        ["Asset Class", summary.get("asset_class")],
        ["Timeframe", summary.get("timeframe")],
        ["Date Range", date_range],
        ["Initial Capital", summary.get("initial_capital")],
        ["Final Capital", summary.get("final_capital")],
        ["Net PnL", summary.get("net_profit")],
        ["Return %", _excel_percent_value(summary.get("return_pct"))],
        ["Win Rate", _excel_percent_value(summary.get("win_rate"))],
        ["Drawdown", _excel_percent_value(summary.get("max_drawdown"))],
        ["Profit Factor", summary.get("profit_factor")],
        ["Sharpe", summary.get("sharpe_ratio")],
        ["Total Trades", summary.get("total_trades")],
        ["Created At", summary.get("created_at")],
    ]
    strategy_version = summary.get("strategy_version") if isinstance(summary.get("strategy_version"), dict) else None
    if strategy_version:
        # Reproducibility record of user-authored strategy runs (no source code).
        summary_rows[2:2] = [
            ["Strategy Version (content SHA-256)", strategy_version.get("content_sha256")],
            ["Strategy Verification ID", strategy_version.get("verification_id")],
        ]
    summary_df = pd.DataFrame(summary_rows, columns=["Metric", "Value"])

    performance_rows = [
        ["Initial Capital", summary.get("initial_capital")],
        ["Final Capital", summary.get("final_capital")],
        ["Gross Profit", summary.get("gross_profit")],
        ["Gross Loss", summary.get("gross_loss")],
        ["Net PnL", summary.get("net_profit")],
        ["Return %", _excel_percent_value(summary.get("return_pct"))],
        ["Win Rate", _excel_percent_value(summary.get("win_rate"))],
        ["Max Drawdown", _excel_percent_value(summary.get("max_drawdown"))],
        ["Profit Factor", summary.get("profit_factor")],
        ["Sharpe", summary.get("sharpe_ratio")],
        ["Avg Win", summary.get("avg_win")],
        ["Avg Loss", summary.get("avg_loss")],
        ["Expectancy", summary.get("expectancy")],
        ["Avg Actual Risk", summary.get("avg_actual_risk")],
    ]
    performance_df = pd.DataFrame(performance_rows, columns=["Metric", "Value"])

    outcome_rows = [
        ["Winning Trades", summary.get("winning_trades_count")],
        ["Losing Trades", summary.get("losing_trades_count")],
        ["Breakeven Trades", summary.get("breakeven_trades_count")],
        ["TP Hits", summary.get("tp_hit_count")],
        ["SL Hits", summary.get("sl_hit_count")],
        ["Other Exits", summary.get("other_exit_count")],
        ["Best Trade", summary.get("best_trade_pnl")],
        ["Worst Trade", summary.get("worst_trade_pnl")],
        ["Avg R", summary.get("avg_r_multiple")],
        ["Best R", summary.get("best_r_multiple")],
        ["Worst R", summary.get("worst_r_multiple")],
        ["Gross Profit", summary.get("gross_profit")],
        ["Gross Loss", summary.get("gross_loss")],
        ["Avg Win", summary.get("avg_win")],
        ["Avg Loss", summary.get("avg_loss")],
        ["Expectancy", summary.get("expectancy")],
    ]
    outcome_df = pd.DataFrame(outcome_rows, columns=["Metric", "Value"])

    runtime_config = _jsonish(summary.get("runtime_config_snapshot"))
    runtime_rows = _runtime_section_rows(runtime_config) if isinstance(runtime_config, dict) else []
    if not runtime_rows and isinstance(runtime_config, dict):
        runtime_rows = _json_flat_rows(runtime_config)
    runtime_rows.append(["Advanced Filters", summary.get("filter_summary") or "Not used"])
    runtime_rows.append(["Candles Before Filter", summary.get("candles_before_filter")])
    runtime_rows.append(["Candles After Filter", summary.get("candles_after_filter")])
    runtime_rows.append(["Filter Reduction %", _excel_percent_value(summary.get("filter_reduction_pct"))])
    runtime_df = pd.DataFrame(runtime_rows, columns=["Runtime Setting", "Value"])

    trade_rows: list[dict[str, Any]] = []
    trade_count_by_date: dict[str, dict[str, int]] = defaultdict(lambda: {"Trades": 0, "Wins": 0, "Losses": 0})
    for index, trade in enumerate(trades or [], start=1):
        if not isinstance(trade, dict):
            continue
        pnl = _to_float(trade.get("pnl"), 0.0)
        date_key = _date_key_from_trade(trade)
        if date_key:
            trade_count_by_date[date_key]["Trades"] += 1
            if pnl > 0:
                trade_count_by_date[date_key]["Wins"] += 1
            elif pnl < 0:
                trade_count_by_date[date_key]["Losses"] += 1
        trade_rows.append(
            {
                "Trade #": index,
                "Entry Time": format_kolkata_datetime(trade.get("entry_time"), fallback=""),
                "Exit Time": format_kolkata_datetime(trade.get("exit_time"), fallback=""),
                "Side": trade.get("side"),
                "Size / Lot / Qty": trade.get("lot_size") if trade.get("lot_size") is not None else trade.get("quantity"),
                "Entry": trade.get("entry_price"),
                "Exit": trade.get("exit_price"),
                "SL": trade.get("stop_loss"),
                "TP": trade.get("target"),
                "Risk Amount": trade.get("risk_amount"),
                "Actual Risk": trade.get("actual_risk_amount"),
                "PnL": trade.get("pnl"),
                "Final Capital": _trade_running_capital_value(trade),
                "R": trade.get("r_multiple"),
                "Exit Reason": trade.get("exit_reason") or trade.get("exit_type"),
                "Signal Reason": trade.get("signal_reason"),
            }
        )
    trades_df = pd.DataFrame(trade_rows, columns=[
        "Trade #", "Entry Time", "Exit Time", "Side", "Size / Lot / Qty", "Entry", "Exit", "SL", "TP",
        "Risk Amount", "Actual Risk", "PnL", "Final Capital", "R", "Exit Reason", "Signal Reason",
    ])

    daily_rows: list[dict[str, Any]] = []
    for row in pnl_calendar or []:
        if not isinstance(row, dict):
            continue
        date_key = str(row.get("date") or "")[:10]
        if not date_key:
            continue
        counts = trade_count_by_date.get(date_key, {"Trades": 0, "Wins": 0, "Losses": 0})
        pnl_value = _to_float(row.get("pnl"), 0.0)
        daily_rows.append({
            "Date": date_key,
            "Trades": counts.get("Trades", 0),
            "Wins": counts.get("Wins", 0),
            "Losses": counts.get("Losses", 0),
            "Net PnL": pnl_value,
            "Result": _excel_result_label(pnl_value),
        })

    if not daily_rows and trade_count_by_date:
        pnl_by_date: dict[str, float] = defaultdict(float)
        for trade in trades or []:
            if isinstance(trade, dict):
                key = _date_key_from_trade(trade)
                if key:
                    pnl_by_date[key] += _to_float(trade.get("pnl"), 0.0)
        for date_key in sorted(trade_count_by_date):
            counts = trade_count_by_date[date_key]
            pnl_value = pnl_by_date.get(date_key, 0.0)
            daily_rows.append({
                "Date": date_key,
                "Trades": counts.get("Trades", 0),
                "Wins": counts.get("Wins", 0),
                "Losses": counts.get("Losses", 0),
                "Net PnL": pnl_value,
                "Result": _excel_result_label(pnl_value),
            })
    daily_df = pd.DataFrame(daily_rows, columns=["Date", "Trades", "Wins", "Losses", "Net PnL", "Result"])

    monthly_rows: list[dict[str, Any]] = []
    if not daily_df.empty:
        temp = daily_df.copy()
        temp["Month"] = temp["Date"].map(_month_key_from_date)
        for month, group in temp.groupby("Month", dropna=True):
            pnls = pd.to_numeric(group["Net PnL"], errors="coerce").fillna(0.0)
            monthly_rows.append({
                "Month": month,
                "Trading Days": int(len(group)),
                "Green Days": int((pnls > 0).sum()),
                "Red Days": int((pnls < 0).sum()),
                "Net PnL": float(pnls.sum()),
                "Best Day": float(pnls.max()) if len(pnls) else None,
                "Worst Day": float(pnls.min()) if len(pnls) else None,
            })
    monthly_df = pd.DataFrame(monthly_rows, columns=["Month", "Trading Days", "Green Days", "Red Days", "Net PnL", "Best Day", "Worst Day"])

    equity_df = pd.DataFrame(equity_curve or [])
    if not equity_df.empty:
        equity_df = equity_df.rename(columns={"timestamp": "Timestamp", "equity": "Equity"})
        equity_df = equity_df[[col for col in ["Timestamp", "Equity"] if col in equity_df.columns]]
    else:
        equity_df = pd.DataFrame(columns=["Timestamp", "Equity"])

    side_breakdown, _, highlights_df = _build_trade_analysis_frames(detail)
    breakdown_sections = []
    if not side_breakdown.empty:
        breakdown_sections.append(side_breakdown.rename(columns={"side": "Side", "trades": "Trades", "total_pnl": "Total PnL", "avg_pnl": "Avg PnL"}))
    if not highlights_df.empty:
        breakdown_sections.append(highlights_df)
    breakdown_df = pd.concat(breakdown_sections, ignore_index=True, sort=False) if breakdown_sections else pd.DataFrame(columns=["Metric", "Value"])

    readme_rows = [
        ["Sheet", "Description"],
        ["Summary", "High-level identity, scope, and primary performance metrics."],
        ["Performance", "Capital, return, risk, profit quality, and expectancy metrics."],
        ["Trade Outcome", "Winning/losing trade counts, TP/SL hit counts, R-multiple stats, and win/loss quality."],
        ["Runtime Settings", "Runtime configuration snapshot and advanced filter impact used for this backtest."],
        ["Trades Full", "Complete audit trade list with entry, exit, levels, risk, PnL, R, exit reason, and signal reason."],
        ["Daily PnL", "Daily profit/loss with trade, win, and loss counts."],
        ["Monthly PnL", "Monthly grouped daily PnL summary."],
        ["Equity Curve", "Saved equity timeline for charting or audit review."],
        ["Trade Breakdown", "Side-based and highlight trade analytics."],
        ["README", "Workbook guide."],
    ]
    readme_df = pd.DataFrame(readme_rows[1:], columns=readme_rows[0])

    return {
        "Summary": summary_df,
        "Performance": performance_df,
        "Trade Outcome": outcome_df,
        "Runtime Settings": runtime_df,
        "Trades Full": trades_df,
        "Daily PnL": daily_df,
        "Monthly PnL": monthly_df,
        "Equity Curve": equity_df,
        "Trade Breakdown": breakdown_df,
        "README": readme_df,
    }


async def _detail_payload_for_export(backtest_id: str, db: AsyncSession, current_user: dict) -> dict:
    response = await get_backtest_detail(backtest_id=backtest_id, db=db, current_user=current_user)
    payload = response.get("data") if isinstance(response, dict) and "data" in response else response
    return payload



def _format_excel_sheet(ws):
    """Fast professional styling without expensive full-sheet autosize scans."""
    header_fill = PatternFill(fill_type="solid", fgColor="2F1B57")
    header_font = Font(color="FFFFFF", bold=True)
    header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    if ws.max_row >= 1:
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = header_alignment

    header_by_col = {cell.column: str(cell.value or "") for cell in ws[1]}
    currency_headers = {
        "Initial Capital", "Final Capital", "Net PnL", "Gross Profit", "Gross Loss", "Avg Win", "Avg Loss",
        "Expectancy", "Best Trade", "Worst Trade", "Risk Amount", "Actual Risk", "PnL", "Total PnL",
        "Avg PnL", "Best Day", "Worst Day", "Equity",
    }
    percent_metric_names = {"Return %", "Win Rate", "Drawdown", "Max Drawdown", "Filter Reduction %"}
    currency_metric_names = {
        "Initial Capital", "Final Capital", "Net PnL", "Gross Profit", "Gross Loss", "Avg Win", "Avg Loss",
        "Expectancy", "Avg Actual Risk", "Best Trade", "Worst Trade"
    }
    integer_metric_names = {"Total Trades", "Winning Trades", "Losing Trades", "Breakeven Trades", "TP Hits", "SL Hits", "Other Exits", "Candles Before Filter", "Candles After Filter"}
    decimal_metric_names = {"Profit Factor", "Sharpe", "RR Ratio", "Risk %", "Avg R", "Best R", "Worst R"}
    integer_headers = {"Trade #", "Trades", "Wins", "Losses", "Trading Days", "Green Days", "Red Days", "Total Trades"}
    decimal_headers = {"Entry", "Exit", "SL", "TP", "R", "Avg R", "Best R", "Worst R", "Profit Factor", "Sharpe", "Size / Lot / Qty"}

    # Limit autosize to the first 200 rows and cap width to avoid slow exports and oversized columns.
    max_scan_row = min(ws.max_row, 201)
    for col_idx in range(1, ws.max_column + 1):
        header = header_by_col.get(col_idx, "")
        max_len = len(header)
        for row_idx in range(2, max_scan_row + 1):
            value = ws.cell(row=row_idx, column=col_idx).value
            if value is not None:
                max_len = max(max_len, len(str(value)))
        width = max(12, min(max_len + 2, 42))
        if header in {"Signal Reason", "Description", "Runtime Setting"}:
            width = min(max(width, 28), 50)
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
        metric_label = str(row[0].value or "") if row else ""
        for cell in row:
            header = header_by_col.get(cell.column, "")
            cell.alignment = Alignment(vertical="top", wrap_text=header in {"Signal Reason", "Description", "Runtime Setting"})
            if header in integer_headers:
                cell.number_format = '#,##0'
            elif header in decimal_headers:
                cell.number_format = '#,##0.00'
            elif header == "Value":
                if metric_label in percent_metric_names:
                    cell.number_format = '0.00%'
                elif metric_label in integer_metric_names:
                    cell.number_format = '#,##0'
                elif metric_label in decimal_metric_names:
                    cell.number_format = '#,##0.00'
                elif metric_label in currency_metric_names and isinstance(cell.value, (int, float)):
                    cell.number_format = '$#,##0.00;-$#,##0.00;0.00'
            elif header in currency_headers and isinstance(cell.value, (int, float)):
                cell.number_format = '$#,##0.00;-$#,##0.00;0.00'
            if header in {"Return %", "Win Rate", "Drawdown", "Max Drawdown", "Filter Reduction %"}:
                cell.number_format = '0.00%'
            if header in {"Entry Time", "Exit Time", "Created At", "Timestamp"}:
                cell.number_format = 'yyyy-mm-dd hh:mm'
            if header == "Date":
                cell.number_format = 'yyyy-mm-dd'


def _build_trade_analysis_frames(detail: dict):
    trades = detail.get("trades", []) if isinstance(detail, dict) else []
    if not trades:
        empty = pd.DataFrame(columns=["label", "value"])
        return empty, empty, empty

    trades_df = pd.DataFrame(trades)
    if not trades_df.empty:
        trades_df["entry_time"] = pd.to_datetime(trades_df.get("entry_time"), errors="coerce")
        trades_df["exit_time"] = pd.to_datetime(trades_df.get("exit_time"), errors="coerce")
        trades_df["pnl"] = pd.to_numeric(trades_df.get("pnl"), errors="coerce").fillna(0.0)
        trades_df["quantity"] = pd.to_numeric(trades_df.get("quantity"), errors="coerce").fillna(0)
        trades_df["duration_minutes"] = ((trades_df["exit_time"] - trades_df["entry_time"]).dt.total_seconds() / 60.0).fillna(0.0)

    if not trades_df.empty and "_trade_count" not in trades_df.columns:
        trades_df["_trade_count"] = 1

    side_breakdown = (
        trades_df.groupby("side", dropna=False)
        .agg(trades=("_trade_count", "sum"), total_pnl=("pnl", "sum"), avg_pnl=("pnl", "mean"))
        .reset_index()
    ) if not trades_df.empty else pd.DataFrame(columns=["side", "trades", "total_pnl", "avg_pnl"])

    daily_trades = pd.DataFrame(columns=["date", "trade_count", "daily_pnl"])
    if not trades_df.empty and "exit_time" in trades_df.columns:
        temp = trades_df.copy()
        temp["date"] = temp["exit_time"].dt.date
        daily_trades = temp.groupby("date").agg(trade_count=("_trade_count", "sum"), daily_pnl=("pnl", "sum")).reset_index()

    highlights = pd.DataFrame([
        ["Largest Win", float(trades_df["pnl"].max()) if not trades_df.empty else 0.0],
        ["Largest Loss", float(trades_df["pnl"].min()) if not trades_df.empty else 0.0],
        ["Average Duration (min)", float(trades_df["duration_minutes"].mean()) if not trades_df.empty else 0.0],
        ["Median Duration (min)", float(trades_df["duration_minutes"].median()) if not trades_df.empty else 0.0],
        ["Average Position Size", float(trades_df["quantity"].mean()) if not trades_df.empty else 0.0],
    ], columns=["Metric", "Value"])

    return side_breakdown, daily_trades, highlights



@router.get("/{backtest_id}/export/excel", dependencies=[Depends(require_feature("advanced_exports"))])
async def export_backtest_excel(backtest_id: str, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    request_id = str(uuid4())
    try:
        detail = await _detail_payload_for_export(backtest_id, db, current_user)
        frames_by_sheet = _build_detail_export_frames(detail)
        output = BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            for sheet_name, frame in frames_by_sheet.items():
                safe_frame = frame if isinstance(frame, pd.DataFrame) else pd.DataFrame(frame)
                safe_frame = _excel_safe_dataframe(safe_frame)
                safe_frame.to_excel(writer, sheet_name=sheet_name[:31], index=False)

            workbook = writer.book
            # Apply formatting directly before saving, avoiding a second load_workbook pass.
            for worksheet in workbook.worksheets:
                _format_excel_sheet(worksheet)

        output.seek(0)
        filename = f"backtest-{backtest_id}-professional-report.xlsx"
        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Excel export failed for backtest %s request_id=%s", backtest_id, request_id)
        raise HTTPException(
            status_code=500,
            detail=f"Excel export failed. Please retry or contact support with request ID {request_id}.",
        ) from exc


@router.get("/{backtest_id}/export/pdf", dependencies=[Depends(require_feature("advanced_exports"))])
async def export_backtest_pdf(
    backtest_id: str,
    mode: str = Query("executive"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    request_id = str(uuid4())
    try:
        from ...services.reports.backtest_pdf_report import build_backtest_pdf

        detail = await _detail_payload_for_export(backtest_id, db, current_user)
        output, filename = build_backtest_pdf(detail, mode=mode)
        return StreamingResponse(
            output,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("PDF export failed for backtest %s mode=%s request_id=%s", backtest_id, mode, request_id)
        raise HTTPException(
            status_code=500,
            detail=f"PDF export failed. Please retry or contact support with request ID {request_id}.",
        ) from exc


@router.get("/config")
async def get_backtest_config(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
    entitlements: dict = Depends(get_user_entitlements),
):
    user_id = current_user["user_id"]
    uid = as_uuid_or_str(user_id)

    strategies = (
        await db.execute(
            select(Strategy)
            .where(or_(Strategy.visibility == "PUBLIC", Strategy.created_by == uid))
            .order_by(Strategy.created_at.desc())
        )
    ).scalars().all()
    request_status_by_id = await _request_status_map_for_backtest_strategies(db, strategies)
    strategies = [s for s in strategies if _is_backtest_dropdown_eligible(s, uid, request_status_by_id)]
    # Only instruments the Market Master marks active AND backtest-tradeable are offered.
    instruments = (await db.execute(select(Instrument).where(
        Instrument.is_active.is_(True), Instrument.is_tradeable_backtest.is_(True)
    ).order_by(Instrument.symbol.asc()))).scalars().all()
    timeframes = (
        await db.execute(
            select(Timeframe.code)
            .where(Timeframe.is_active.is_(True))
            .order_by(Timeframe.display_order.asc(), Timeframe.id.asc())
        )
    ).scalars().all()
    if not timeframes:
        timeframes = (
            await db.execute(
                select(MarketData.timeframe)
                .where(MarketData.timeframe.is_not(None))
                .distinct()
                .order_by(MarketData.timeframe.asc())
            )
        ).scalars().all()

    try:

        capacity = await CreditManagementService.get_credit_capacity(db, str(user_id), for_update=False)
    except Exception:
        capacity = {
            "wallet_balance": 0,
            "included_balance": 0,
            "total_available": 0,
            "subscription_state": "NONE",
            "subscription_id": None,
            "refill_applied": False,
            "next_refill_at": None,
        }

    try:
        daily_backtest_count = await count_backtests_today(db, str(user_id))
        active_backtest_count = await count_active_backtests(db, str(user_id))
    except Exception:
        await db.rollback()
        daily_backtest_count = None
        active_backtest_count = None

    return success_response(
        {
            "strategies": [
                {"id": str(s.id), "name": s.name, **backtest_option_meta(s, uid)}
                for s in strategies
            ],
            "instruments": [
                {
                    "id": i.id,
                    "symbol": i.symbol,
                    "exchange": i.exchange,
                    "market": i.market,
                    "instrument_type": i.instrument_type,
                }
                for i in instruments
            ],
            "timeframes": [tf for tf in timeframes if tf],
            "credits": {
                "balance": _to_float(capacity.get("total_available") or 0),
                "current_balance": _to_float(capacity.get("total_available") or 0),
                "wallet_balance": _to_int(capacity.get("wallet_balance") or 0),
                "included": _to_int(capacity.get("included_balance") or 0),
                "included_balance": _to_int(capacity.get("included_balance") or 0),
                "total_available": _to_int(capacity.get("total_available") or 0),
                "subscription_state": capacity.get("subscription_state"),
                "next_refill_at": capacity.get("next_refill_at").isoformat() if capacity.get("next_refill_at") else None,
                "deduction_order": ["subscription", "wallet"],
            },
            "limits": {
                **backtest_limits_from_features(entitlements.get("features", {})),
                "daily_backtest_count": daily_backtest_count,
                "active_backtests": active_backtest_count,
                # Daily quota resets at 00:00 UTC; concurrent capacity frees when a job finishes.
                "daily_resets_at": (datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).isoformat(),
                "plan_code": str(entitlements.get("plan_code") or "FREE").upper(),
            },
        }
    )


@router.get("/timeframes")
async def get_backtest_timeframes(
    instrument_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    # Timeframe dropdown must come from the master `timeframes` table, not only
    # from existing market_data rows. This allows 1m/3m/30m/4h etc. to appear
    # before candles are imported for every instrument. `instrument_id` is kept
    # for backward compatibility with the frontend, but does not limit the
    # master timeframe list.
    rows = (
        await db.execute(
            select(Timeframe.code)
            .where(Timeframe.is_active.is_(True))
            .order_by(Timeframe.display_order.asc(), Timeframe.id.asc())
        )
    ).scalars().all()
    if not rows:
        stmt = select(MarketData.timeframe).where(MarketData.timeframe.is_not(None)).distinct().order_by(MarketData.timeframe.asc())
        if instrument_id is not None:
            stmt = stmt.where(MarketData.instrument_id == instrument_id)
        rows = (await db.execute(stmt)).scalars().all()
    return success_response({"timeframes": [tf for tf in rows if tf]})


@router.get("/data-availability")
async def get_data_availability(
    instrument_id: int,
    timeframe: str,
    start_date: str | None = None,
    end_date: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    parsed_start_date = _parse_date_param(start_date, "start_date")
    parsed_end_date = _parse_date_param(end_date, "end_date")

    summary = (
        await db.execute(
            select(
                func.min(MarketData.timestamp).label("min_ts"),
                func.max(MarketData.timestamp).label("max_ts"),
                func.count().label("count"),
            ).where(MarketData.instrument_id == instrument_id, MarketData.timeframe == timeframe)
        )
    ).first()

    if not summary or summary.min_ts is None:
        return success_response(
            {
                "instrument_id": instrument_id,
                "timeframe": timeframe,
                "status": "error",
                "available": False,
                "coverage_status": "BLOCKED",
                "message": "Market data is missing for this instrument/timeframe/date range. Ask admin to import missing candles.",
                "candle_count": 0,
                "total_candles": 0,
                "matched_candles": 0,
                "min_timestamp": None,
                "max_timestamp": None,
                "requested_candle_count": 0,
            }
        )

    requested_count = None
    range_min = None
    range_max = None
    missing_before = False
    missing_after = False
    coverage_status = "AVAILABLE"
    message = "Market data available for selected range."

    if parsed_start_date and parsed_end_date:
        guard = await _get_market_data_availability_guard(db, instrument_id, timeframe, parsed_start_date, parsed_end_date)
        requested_count = guard["record_count"]
        range_min = guard.get("available_start")
        range_max = guard.get("available_end")
        missing_before = bool(guard.get("missing_before"))
        missing_after = bool(guard.get("missing_after"))
        coverage_status = "BLOCKED" if guard.get("blocked") else "AVAILABLE"
        message = str(guard.get("message") or message)

    return success_response(
        {
            "instrument_id": instrument_id,
            "timeframe": timeframe,
            "status": "ok" if coverage_status == "AVAILABLE" else "error",
            "available": coverage_status == "AVAILABLE",
            "coverage_status": coverage_status,
            "message": message,
            "candle_count": _to_int(summary.count),
            "total_candles": _to_int(summary.count),
            "matched_candles": _to_int(requested_count, 0),
            "min_timestamp": summary.min_ts.isoformat() if summary.min_ts else None,
            "max_timestamp": summary.max_ts.isoformat() if summary.max_ts else None,
            "available_start": range_min.isoformat() if range_min else None,
            "available_end": range_max.isoformat() if range_max else None,
            "requested_start": datetime.combine(parsed_start_date, time.min).isoformat() if parsed_start_date else None,
            "requested_end": datetime.combine(parsed_end_date, time.max).isoformat() if parsed_end_date else None,
            "missing_before": missing_before,
            "missing_after": missing_after,
            "requested_candle_count": _to_int(requested_count, 0),
            "expected_candle_count": guard.get("expected_candle_count") if parsed_start_date and parsed_end_date else None,
            "missing_candles_estimate": guard.get("missing_candles_estimate") if parsed_start_date and parsed_end_date else None,
            "coverage_pct": guard.get("coverage_pct") if parsed_start_date and parsed_end_date else None,
            "has_large_intraday_gap": bool(guard.get("has_large_intraday_gap")) if parsed_start_date and parsed_end_date else False,
            "dataset_start": summary.min_ts.isoformat() if summary.min_ts else None,
            "dataset_end": summary.max_ts.isoformat() if summary.max_ts else None,
        }
    )


@router.post("/cost-preview")
async def preview_backtest_cost(
    payload: BacktestCostPreviewRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
    entitlements: dict = Depends(get_user_entitlements),
):
    plan_code = str(entitlements.get("plan_code") or "").upper() if entitlements else None

    # Same authorization as /run, so a preview cannot probe other users' private
    # strategies and the UI learns about an unverified version before charging.
    strategy_meta = None
    if payload.strategy_id:
        strategy = await db.get(Strategy, payload.strategy_id)
        if not strategy:
            raise HTTPException(status_code=404, detail="Strategy not found")
        strategy_pin = await assert_strategy_backtest_access(db, strategy, current_user)
        strategy_meta = {
            "id": str(strategy.id),
            "name": strategy.name,
            **backtest_option_meta(strategy, as_uuid_or_str(current_user["user_id"])),
            "strategy_version": strategy_pin,
        }

    advanced_filter_preview = await _advanced_filter_preview(
        db,
        instrument_id=payload.instrument_id,
        timeframe=payload.timeframe,
        start_date=payload.start_date,
        end_date=payload.end_date,
        advanced_filters=payload.advanced_filters,
    )

    filtered_candle_override = None
    candle_count_mode_override = None
    if advanced_filter_preview is not None:
        filtered_candle_override = _to_int(advanced_filter_preview.get("total_candles_after_filter"), 0)
        candle_count_mode_override = "filtered_actual"

    estimate = await _quote_backtest_cost(
        db,
        plan_code=plan_code,
        strategy_id=payload.strategy_id,
        instrument_id=payload.instrument_id,
        timeframe=payload.timeframe,
        start_date=payload.start_date,
        end_date=payload.end_date,
        use_actual_candle_count=bool(payload.instrument_id),
        candle_count_override=filtered_candle_override,
        candle_count_mode_override=candle_count_mode_override,
        advanced_filters=payload.advanced_filters,
    )

    capacity = await CreditManagementService.get_credit_capacity(db, str(current_user["user_id"]), for_update=False)
    total_available = int(capacity.get("total_available") or 0)
    can_run = float(total_available) >= estimate["total_cost"]

    # Trading costs: same resolution and validation as Run (effective dataset price basis).
    trading_costs = None
    if payload.instrument_id and isinstance((payload.runtime_config or {}).get("costs"), dict):
        cost_instrument = await db.get(Instrument, payload.instrument_id)
        cost_check = await BacktestService.check_trading_costs(
            db, payload.runtime_config["costs"], cost_instrument, None,
            timeframe=payload.timeframe, start_date=payload.start_date, end_date=payload.end_date,
        )
        trading_costs = BacktestService.trading_costs_preview(cost_check)
    elif payload.instrument_id:
        # No costs requested: still report the verified dataset basis (informational only).
        trading_costs = await BacktestService.dataset_price_basis_preview(
            db, await db.get(Instrument, payload.instrument_id),
            timeframe=payload.timeframe, start_date=payload.start_date, end_date=payload.end_date,
        )

    warnings: list[str] = []
    if trading_costs and not trading_costs["valid"]:
        warnings.extend(trading_costs["errors"])
    if advanced_filter_preview is not None:
        warnings.extend([str(item) for item in advanced_filter_preview.get("warnings") or [] if str(item).strip()])

    before_count = _to_int(
        advanced_filter_preview.get("total_candles_before_filter") if advanced_filter_preview else estimate.get("breakdown", {}).get("candle_count"),
        0,
    )
    after_count = _to_int(
        advanced_filter_preview.get("total_candles_after_filter") if advanced_filter_preview else before_count,
        before_count,
    )
    removed = _to_int(
        advanced_filter_preview.get("candles_removed") if advanced_filter_preview else 0,
        0,
    )
    reduction_pct = float(
        advanced_filter_preview.get("filter_reduction_pct") if advanced_filter_preview else 0.0
        or 0.0
    )

    data_coverage = {
        "status": (advanced_filter_preview or {}).get("status", "ok"),
        "range_start": payload.start_date.isoformat(),
        "range_end": payload.end_date.isoformat(),
        "total_candles": before_count,
        "filtered_candles": after_count,
        "candles_removed": removed,
        "filter_reduction_pct": reduction_pct,
    }

    response_payload = {
        "instrument_id": payload.instrument_id,
        "timeframe": payload.timeframe,
        "date_range": {
            "start_date": payload.start_date.isoformat(),
            "end_date": payload.end_date.isoformat(),
        },
        "total_cost": estimate["total_cost"],
        "estimated_run_cost": estimate["total_cost"],
        "estimated_candles": estimate.get("estimated_candles") or after_count or before_count,
        "credit_cost": estimate["total_cost"],
        "credit_balance": float(total_available),
        "has_enough_credits": can_run,
        "pricing_rule": estimate.get("pricing_rule") or estimate.get("breakdown", {}).get("rule_set_name"),
        "breakdown": estimate["breakdown"],
        "pricing_rule_set": {
            "id": estimate.get("breakdown", {}).get("rule_set_id"),
            "name": estimate.get("breakdown", {}).get("rule_set_name"),
            "version": estimate.get("breakdown", {}).get("pricing_version"),
        },
        "current_balance": float(total_available),
        "wallet_balance": int(capacity.get("wallet_balance") or 0),
        "included_balance": int(capacity.get("included_balance") or 0),
        "balances": {
            "wallet_balance": int(capacity.get("wallet_balance") or 0),
            "included_balance": int(capacity.get("included_balance") or 0),
            "total_available": int(capacity.get("total_available") or 0),
        },
        "subscription_state": capacity.get("subscription_state"),
        "can_run": can_run and data_coverage["status"] != "error" and not (trading_costs and not trading_costs["valid"]),
        "cost_feasible": can_run,
        "trading_costs": trading_costs,
        "data_coverage": data_coverage,
        "advanced_filters": advanced_filter_preview or {
            "enabled": False,
            "summary": "Advanced filters disabled",
            "total_candles_before_filter": before_count,
            "total_candles_after_filter": before_count,
            "candles_removed": 0,
            "filter_reduction_pct": 0.0,
            "warnings": [],
        },
        "warnings": warnings,
        # Pricing is identical for every strategy (one credit engine); this only
        # tells the UI which strategy/version the quote was produced for.
        "strategy": strategy_meta,
    }

    return success_response(response_payload)


STRATEGY_PIN_KEY = "_strategy_pin"


def _durable_strategy_pin(job: JobStatus) -> dict | None:
    """Pinned strategy version stored by /run in the job row (None for legacy jobs)."""
    try:
        data = json.loads(job.job_data or "{}")
    except (TypeError, ValueError):
        return None
    pin = data.get(STRATEGY_PIN_KEY) if isinstance(data, dict) else None
    return pin if isinstance(pin, dict) else None


INSUFFICIENT_CREDITS_MESSAGE = "Your backtest credits are insufficient."


class _InsufficientBacktestCredits(Exception):
    """Raised when the finalization charge cannot be covered."""


def _insufficient_credits_detail(cost, capacity: dict | None) -> dict:
    capacity = capacity or {}
    return {
        "code": "INSUFFICIENT_CREDITS",
        "message": INSUFFICIENT_CREDITS_MESSAGE,
        "needed": _to_int(cost) if cost is not None else None,
        "balance": float(int(capacity.get("total_available") or 0)),
        "wallet_balance": int(capacity.get("wallet_balance") or 0),
        "included_balance": int(capacity.get("included_balance") or 0),
        "subscription_state": capacity.get("subscription_state"),
        "action": {
            "plans_url": "/pricing",
            "upgrade_url": "/pricing",
            "topup_url": "/credits",
            "balance_url": "/credits",
        },
    }


async def _execute_backtest_sync(
    payload: BacktestRunRequest,
    db: AsyncSession,
    current_user: dict,
    entitlements: dict,
    execution_job_id: str | None = None,
    progress_callback=None,
):
    execution_started = time_module.perf_counter()
    durable_pin = None
    if execution_job_id:
        # Worker path. Identity and the strategy version come from the durable job row
        # written by the API, never from task arguments or the browser.
        durable_job = await db.get(JobStatus, str(execution_job_id))
        if durable_job is None:
            raise HTTPException(status_code=404, detail="Queued backtest job not found")
        if str(durable_job.user_id) != str(current_user["user_id"]):
            raise HTTPException(status_code=403, detail="Queued backtest job does not belong to this user")
        durable_pin = _durable_strategy_pin(durable_job)
    strategy = await db.get(Strategy, payload.strategy_id)
    if not strategy:
        raise HTTPException(status_code=404, detail="Strategy not found")
    # Re-authorize as the job owner at execution time (ownership/visibility may have
    # changed since the request) and re-validate the pinned verified version.
    strategy_pin = await assert_strategy_backtest_access(db, strategy, current_user, pin=durable_pin)
    if strategy_pin and not execution_job_id and payload.strategy_version and payload.strategy_version != strategy_pin["content_sha256"]:
        raise HTTPException(status_code=409, detail=VERSION_CHANGED_DETAIL)

    instrument = await db.get(Instrument, payload.instrument_id)
    if not instrument:
        raise HTTPException(status_code=404, detail="Instrument not found")

    activity_logger.info(
        "STANDARD BACKTEST start | job=%s | strategy=%s | instrument=%s | timeframe=%s | range=%s..%s",
        str(execution_job_id or "direct"),
        getattr(strategy, "name", payload.strategy_id),
        getattr(instrument, "symbol", payload.instrument_id),
        payload.timeframe,
        payload.start_date,
        payload.end_date,
    )

    availability = await _get_market_data_availability_guard(
        db,
        instrument_id=payload.instrument_id,
        timeframe=payload.timeframe,
        start_date=payload.start_date,
        end_date=payload.end_date,
    )
    if availability.get("blocked"):
        _raise_market_data_unavailable(availability)

    plan_code = str(entitlements.get("plan_code") or "").upper() if entitlements else None
    advanced_filter_preview = await _advanced_filter_preview(
        db,
        instrument_id=payload.instrument_id,
        timeframe=payload.timeframe,
        start_date=payload.start_date,
        end_date=payload.end_date,
        advanced_filters=payload.advanced_filters,
    )
    filtered_candle_override = None
    candle_count_mode_override = None
    if advanced_filter_preview is not None:
        filtered_candle_override = _to_int(advanced_filter_preview.get("total_candles_after_filter"), 0)
        candle_count_mode_override = "filtered_actual"

    estimate = await _quote_backtest_cost(
        db,
        plan_code=plan_code,
        strategy_id=payload.strategy_id,
        instrument_id=payload.instrument_id,
        timeframe=payload.timeframe,
        start_date=payload.start_date,
        end_date=payload.end_date,
        use_actual_candle_count=True,
        candle_count_override=filtered_candle_override,
        candle_count_mode_override=candle_count_mode_override,
        advanced_filters=payload.advanced_filters,
    )
    cost = Decimal(str(estimate["total_cost"]))


    capacity = await CreditManagementService.get_credit_capacity(db, str(current_user["user_id"]), for_update=False)
    total_available = int(capacity.get("total_available") or 0)
    if total_available < _to_int(cost):
        raise HTTPException(status_code=402, detail=_insufficient_credits_detail(cost, capacity))
    if not await _column_exists(db, "job_status", "debit_txn_id"):
        raise HTTPException(
            status_code=500,
            detail={
                "code": "DB_MIGRATION_REQUIRED",
                "message": "Database schema is missing job_status.debit_txn_id required for backtest credit tracking. Run scripts/backtest_job_status_credit_link_safe_migration.sql and retry.",
                "migration": "scripts/backtest_job_status_credit_link_safe_migration.sql",
            },
        )

    if not await _column_exists(db, "performance_metrics", "instrument_id"):
        logger.warning(
            "performance_metrics.instrument_id missing; history/detail pages will be limited until scripts/backtest_performance_metrics_safe_migration.sql is applied"
        )

    if execution_job_id:
        job_id = str(execution_job_id)
        job = await db.get(JobStatus, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Queued backtest job not found")
        if str(job.user_id) != str(current_user["user_id"]):
            raise HTTPException(status_code=403, detail="Queued backtest job does not belong to this user")
        job.status = "running"
        job.progress = max(int(job.progress or 0), 10)
        job.message = "Running backtest in background"
        # Keep the original durable request, including its billing plan.
        job.started_at = job.started_at or datetime.utcnow()
    else:
        job_id = str(uuid4())
        job = JobStatus(
            id=job_id,
            user_id=as_uuid_or_str(current_user["user_id"]),
            job_type="backtest",
            status="running",
            progress=10,
            message="Running backtest",
            job_data=json.dumps(payload.model_dump(mode="json")),
            started_at=datetime.utcnow(),
        )
        db.add(job)
    await db.flush()
    if execution_job_id:
        # Publish RUNNING before the long transaction starts. Credits/results remain
        # atomic below and are still rolled back together on execution failure.
        await db.commit()

    debit_txn = None
    included_txn = None
    consumption = None
    charge_description = (
        f"Backtest run: {getattr(instrument, 'symbol', payload.instrument_id)} {payload.timeframe} "
        f"{payload.start_date.isoformat()} to {payload.end_date.isoformat()} | "
        f"candles: {estimate.get('estimated_candles') or estimate.get('breakdown', {}).get('candle_count') or 0} | "
        f"rule: {estimate.get('pricing_rule') or estimate.get('breakdown', {}).get('rule_set_name') or 'Credit expense rule'}"
    )
    try:
        # Credits are charged at finalization (below), not here. Charging locks the
        # users and user_credits rows FOR UPDATE until commit; doing it before a
        # multi-hour engine run blocked login, payment verification and every other
        # wallet change for that user for the whole run. The charge, the saved
        # result and the COMPLETED status still commit in one transaction, so a
        # failed or cancelled run is never charged and needs no refund.

        # IMPORTANT: do not dirty/flush the JobStatus row before the long engine
        # run. Progress is published from a separate short-lived DB session. If
        # this session updates JobStatus first, PostgreSQL holds a row lock and
        # the progress session blocks forever while this coroutine awaits it.
        # Link the debit transaction only after strategy execution/persistence.
        progress_message = "Loading candles and executing strategy. Large ranges may take a long time."
        if progress_callback is not None:
            await progress_callback(30, progress_message)
        else:
            job.progress = 30
            job.message = progress_message

        service_response = await BacktestService.run_backtest(
            db=db,
            strategy_id=payload.strategy_id,
            instrument_id=payload.instrument_id,
            timeframe=payload.timeframe,
            start_date=payload.start_date,
            end_date=payload.end_date,
            initial_capital=payload.capital,
            advanced_filters=payload.advanced_filters,
            runtime_config=payload.runtime_config,
            strategy_preset_id=payload.strategy_preset_id,
            timeframe_id=payload.timeframe_id,
            progress_callback=progress_callback,
            activity_label=f"STANDARD BACKTEST job={job_id}",
            warmup_candles=BacktestService.HISTORICAL_WARMUP_CANDLES,
            strategy_pin=strategy_pin,
        )

        progress_message = "Strategy execution finished. Calculating metrics."
        if progress_callback is not None:
            await progress_callback(80, progress_message)
        else:
            job.progress = 80
            job.message = progress_message

        trade_df = _trade_df_from_service(service_response)
        equity_df = _equity_df_from_service(service_response, payload.start_date)
        metrics = MetricsCalculator.calculate_all_metrics(
            equity_curve=equity_df,
            trades=trade_df,
            initial_capital=_to_float(payload.capital),
        )
        del trade_df, equity_df

        progress_message = "Saving backtest result and trade history."
        if progress_callback is not None:
            await progress_callback(90, progress_message)
        else:
            job.progress = 90
            job.message = progress_message

        save_started = time_module.perf_counter()
        activity_logger.info(
            "STANDARD BACKTEST saving | job=%s | trades=%s",
            job_id,
            _to_int(service_response.total_trades),
        )
        backtest_id = await _save_backtest_payload(
            db,
            user_id=str(current_user["user_id"]),
            payload=payload,
            service_response=service_response,
            metrics=metrics,
        )
        activity_logger.info(
            "STANDARD BACKTEST saved | job=%s | backtest=%s | %.2fs",
            job_id,
            backtest_id,
            time_module.perf_counter() - save_started,
        )

        # Charge now, atomically with the saved result. Pricing is the quote computed
        # before the run (the same amount the user was shown). Job-scoped idempotency
        # in consume_credits_for_backtest prevents a second charge for this job, the
        # row locks serialise concurrent jobs, and a balance that can no longer cover
        # the cost raises instead of going negative.
        try:
            consumption = await CreditManagementService.consume_credits_for_backtest(
                db=db,
                user_id=str(current_user["user_id"]),
                total_cost=cost,
                description=charge_description,
                job_id=job_id,
                auto_commit=False,
            )
        except ValueError as credit_exc:
            raise _InsufficientBacktestCredits(str(credit_exc)) from credit_exc
        included_txn = consumption.get("included_transaction")
        debit_txn = consumption.get("wallet_transaction")

        # The long-running phase is finished, so it is now safe to update the
        # JobStatus row in this transaction without blocking progress updates.
        if debit_txn is not None:
            job.debit_txn_id = str(debit_txn.id)
        elif included_txn is not None:
            job.debit_txn_id = str(included_txn.id)

        for txn in [included_txn, debit_txn]:
            if txn is None:
                continue
            await db.execute(
                update(CreditTransaction)
                .where(CreditTransaction.id == txn.id)
                .values(backtest_id=backtest_id)
            )

        result_summary = getattr(service_response.result, "summary", {}) or {}
        result_warnings = list(service_response.warnings or [])
        signal_count = int(result_summary.get("signal_count") or 0)
        rejected_trade_count = int(getattr(service_response, "rejected_trade_count", 0) or 0)
        if signal_count > 0 and int(service_response.total_trades or 0) == 0:
            zero_trade_warning = "Strategy generated signals, but no trades were opened. Check SL/TP mode, risk sizing, max trades per day, and rejection reasons."
            if zero_trade_warning not in result_warnings:
                result_warnings.append(zero_trade_warning)

        result_data = {
            "backtest_id": backtest_id,
            "strategy_name": service_response.strategy_name,
            "instrument_symbol": service_response.instrument_symbol,
            "timeframe": service_response.timeframe,
            "start_date": service_response.start_date.isoformat(),
            "end_date": service_response.end_date.isoformat(),
            "initial_capital": _to_float(service_response.initial_capital),
            "final_capital": _to_float(service_response.final_capital),
            "net_profit": _to_float(metrics.get("net_profit")),
            "max_drawdown": _to_float(metrics.get("max_drawdown")),
            "sharpe_ratio": _to_float(metrics.get("sharpe_ratio")),
            "win_rate": _to_float(metrics.get("win_rate")),
            "profit_factor": _to_float(metrics.get("profit_factor")),
            "return_pct": _to_float(metrics.get("return_pct")),
            "avg_win": _to_float(metrics.get("avg_win")),
            "avg_loss": _to_float(metrics.get("avg_loss")),
            "expectancy": _to_float(metrics.get("expectancy")),
            "total_trades": _to_int(service_response.total_trades),
            "credit_cost": _to_float(cost),
            "included_credits_used": int((consumption or {}).get("effective_included_debited") or 0),
            "wallet_credits_used": int((consumption or {}).get("effective_wallet_debited") or 0),
            "wallet_balance_after": int((consumption or {}).get("wallet_balance_after") or 0),
            "included_balance_after": int((consumption or {}).get("included_balance_after") or 0),
            "total_balance_after": int((consumption or {}).get("wallet_balance_after") or 0) + int((consumption or {}).get("included_balance_after") or 0),
            "subscription_state": (consumption or {}).get("subscription_state"),
            "charge_idempotent": bool((consumption or {}).get("idempotent", False)),
            "included_debit_transaction_id": str(included_txn.id) if included_txn is not None else None,
            "debit_transaction_id": str(debit_txn.id) if debit_txn is not None else None,
            "pricing": estimate.get("breakdown", {}),
            "advanced_filters": _filter_meta_from_impact(service_response.advanced_filter_impact, payload.advanced_filters),
            "advanced_filter_impact": service_response.advanced_filter_impact,
            "warnings": result_warnings,
            "signal_count": result_summary.get("signal_count"),
            "generated_buy_signals": result_summary.get("generated_buy_signals"),
            "generated_sell_signals": result_summary.get("generated_sell_signals"),
            "rejected_trade_count": rejected_trade_count,
            "rejection_reasons": getattr(service_response, "rejection_reasons", {}) or result_summary.get("rejection_reasons") or {},
            "forced_end_of_backtest_exits": result_summary.get("forced_end_of_backtest_exits"),
            "risk_engine_version": result_summary.get("risk_engine_version"),
            "pnl_engine_version": result_summary.get("pnl_engine_version"),
            "account_currency": getattr(service_response.result, "account_currency", None),
            "currency_symbol": getattr(service_response.result, "currency_symbol", None),
            "asset_class": result_summary.get("asset_class"),
            "quantity_mode": getattr(service_response.result, "quantity_mode", None),
            "position_size_mode": result_summary.get("position_size_mode"),
            "sl_mode": result_summary.get("sl_mode"),
            "rr_ratio": result_summary.get("rr_ratio"),
            "risk_percent": result_summary.get("risk_percent"),
            "avg_lot_size": result_summary.get("avg_lot_size"),
            "avg_quantity": result_summary.get("avg_quantity"),
            "professional_summary": result_summary,
            "strategy_version": result_summary.get("strategy_version"),
            "equity_curve": equity_preview(service_response.result, JOB_EQUITY_PREVIEW_MAX_POINTS),
            "saved": True,
        }

        job.status = "completed"
        job.progress = 100
        job.message = "Backtest completed"
        job.result_data = json.dumps(result_data)
        job.completed_at = datetime.utcnow()
        await guard_finalization(db)
        await db.commit()

        try:
            await NotificationService.create_notification(
                db,
                user_id=str(current_user["user_id"]),
                title="Backtest completed",
                message=f"{service_response.strategy_name} backtest completed on {service_response.instrument_symbol} ({service_response.timeframe}).",
                notification_type="BACKTEST_COMPLETED",
                severity="success",
                entity_type="backtest",
                entity_id=str(backtest_id),
                action_url=f"/backtest-history?backtestId={backtest_id}",
                metadata={"job_id": str(job_id), "net_profit": _to_float(metrics.get("net_profit")), "total_trades": _to_int(service_response.total_trades)},
                auto_commit=True,
            )
        except Exception:
            await db.rollback()
            logger.exception("Failed to create backtest completion notification for %s", backtest_id)

        activity_logger.info(
            "STANDARD BACKTEST completed | job=%s | backtest=%s | trades=%s | total=%.2fs",
            job_id,
            backtest_id,
            _to_int(service_response.total_trades),
            time_module.perf_counter() - execution_started,
        )

        return success_response(
            {
                "job_id": job_id,
                "status": "completed",
                "backtest_id": backtest_id,
                "result": result_data,
                "credits": {
                    "debited": _to_int(cost),
                    "included_debited": int((consumption or {}).get("effective_included_debited") or 0),
                    "wallet_debited": int((consumption or {}).get("effective_wallet_debited") or 0),
                    "charge_idempotent": bool((consumption or {}).get("idempotent", False)),
                    "included_debit_transaction_id": str(included_txn.id) if included_txn is not None else None,
                    "wallet_debit_transaction_id": str(debit_txn.id) if debit_txn is not None else None,
                    "balance_after": float((consumption or {}).get("wallet_balance_after") or 0),
                    "included_balance_after": int((consumption or {}).get("included_balance_after") or 0),
                    "total_balance_after": float(
                        int((consumption or {}).get("wallet_balance_after") or 0)
                        + int((consumption or {}).get("included_balance_after") or 0)
                    ),
                    "subscription_state": (consumption or {}).get("subscription_state"),
                    "deduction_order": ["subscription", "wallet"],
                },
            },
            "Backtest completed successfully",
        )
    except BacktestError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    except _InsufficientBacktestCredits:
        # Whole transaction (result + charge) rolls back: nothing is charged.
        await db.rollback()
        capacity = await CreditManagementService.get_credit_capacity(db, str(current_user["user_id"]), for_update=False)
        raise HTTPException(status_code=402, detail=_insufficient_credits_detail(cost, capacity))
    except ValueError as exc:
        # Engine/validation ValueErrors are not credit problems (they used to be
        # reported as "insufficient credits"). Rolled back, never charged.
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc) or "Backtest could not be executed")
    except Exception as exc:
        if current_claim.get() is not None:
            # Durable owner handles failures only after this entire transaction
            # rolls back. Never let a stale owner overwrite a newer job state.
            await db.rollback()
            raise
        logger.exception("Backtest run failed for user %s", current_user["user_id"])
        rollback_ok = True
        try:
            await db.rollback()
        except Exception:
            rollback_ok = False
            logger.exception("Rollback failed after backtest error for job %s", job_id)

        if consumption is not None and not rollback_ok:
            try:
                refund_result = await CreditManagementService.restore_consumed_credits(
                    db=db,
                    user_id=str(current_user["user_id"]),
                    included_amount=0,
                    wallet_amount=0,
                    description=f"Refund for failed backtest job {job_id}",
                    job_id=job_id,
                    auto_commit=False,
                )
                logger.info(
                    "Refunded failed backtest credits for job %s (included=%s, wallet=%s)",
                    job_id,
                    int((refund_result or {}).get("included_refunded") or 0),
                    int((refund_result or {}).get("wallet_refunded") or 0),
                )
            except Exception as refund_exc:
                logger.error("Failed to refund credits for job %s: %s", job_id, refund_exc)

        try:
            await db.execute(
                update(JobStatus)
                .where(JobStatus.id == job_id)
                .values(
                    status="failed",
                    progress=0,
                    message=str(exc),
                    completed_at=datetime.utcnow(),
                )
            )
            await db.commit()
            try:
                await NotificationService.create_notification(
                    db,
                    user_id=str(current_user["user_id"]),
                    title="Backtest failed",
                    message="Your backtest could not be completed. Please review the error and try again.",
                    notification_type="BACKTEST_FAILED",
                    severity="error",
                    entity_type="backtest_job",
                    entity_id=str(job_id),
                    action_url="/backtest",
                    metadata={"job_id": str(job_id), "error": str(exc)},
                    auto_commit=True,
                )
            except Exception:
                await db.rollback()
                logger.exception("Failed to create backtest failure notification for job %s", job_id)
        except Exception:
            await db.rollback()
            logger.exception("Failed to persist failed job status for job %s", job_id)

        detail = str(exc)
        lowered_detail = detail.lower()
        schema_error_markers = (
            "undefinedcolumn",
            "undefinedtable",
            "notnullviolation",
            "null value in column",
            "column does not exist",
            "relation does not exist",
        )
        if "performance_metrics" in lowered_detail and any(marker in lowered_detail for marker in schema_error_markers):
            detail = (
                "Backtest execution failed because performance_metrics schema is outdated or has legacy NOT NULL columns. "
                "Run scripts/backtest_performance_metrics_safe_migration.sql and retry."
            )
        raise HTTPException(status_code=500, detail=detail)


@router.post("/run", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_feature("backtesting"))])
async def run_backtest(
    payload: BacktestRunRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
    entitlements: dict = Depends(get_user_entitlements),
):
    """Queue every Standard Backtest so browser/proxy timeouts cannot kill long runs.

    The heavy strategy execution happens outside the request. The client polls
    /api/v1/jobs/{job_id}. Small and large backtests use the same execution
    implementation, credit rules, persistence and reports.
    """
    strategy = await db.get(Strategy, payload.strategy_id)
    if not strategy:
        raise HTTPException(status_code=404, detail="Strategy not found")
    # Authorize and pin the exact verified version now. The pin is stored server-side
    # in the durable job; the worker re-authorizes and executes only that version.
    strategy_pin = await assert_strategy_backtest_access(db, strategy, current_user)
    if strategy_pin and payload.strategy_version and payload.strategy_version != strategy_pin["content_sha256"]:
        raise HTTPException(status_code=409, detail=VERSION_CHANGED_DETAIL)
    instrument = await db.get(Instrument, payload.instrument_id)
    if not instrument:
        raise HTTPException(status_code=404, detail="Instrument not found")
    # New runs only for instruments enabled for backtesting in Market Master.
    # (Already-queued jobs are not re-gated here; execution logic is unchanged.)
    blocked = backtest_block_reason(instrument)
    if blocked:
        raise HTTPException(status_code=409, detail=blocked)

    # Plan limits (historical range, daily and concurrent backtests) are enforced server-side
    # under a per-user transaction lock held until the job row commits (no quota bypass).
    await enforce_backtest_plan_limits(
        db,
        user_id=str(current_user["user_id"]),
        entitlements=entitlements or {},
        start_date=payload.start_date,
        end_date=payload.end_date,
    )

    # Invalid trading costs (settings or a non-BID dataset price basis) can never execute:
    # reject before anything is queued or charged, with the same message as the worker.
    run_costs = (getattr(payload, "runtime_config", None) or {}).get("costs")
    if isinstance(run_costs, dict):
        cost_check = await BacktestService.check_trading_costs(
            db, run_costs, instrument, None,
            timeframe=payload.timeframe, start_date=payload.start_date, end_date=payload.end_date,
        )
        # Costs must match the current Preview exactly (409 PREVIEW_STALE) and be valid (422).
        gate = BacktestService.preview_gate_error(run_costs, cost_check)
        if gate is not None:
            raise HTTPException(status_code=gate[0], detail=gate[1])

    # Cheap enqueue guard: an account with no usable credits can never pay for a
    # run, so reject before queueing. The exact cost check (actual candle count,
    # filters) and the charge itself happen in the worker.
    enqueue_capacity = await CreditManagementService.get_credit_capacity(db, str(current_user["user_id"]), for_update=False)
    if int(enqueue_capacity.get("total_available") or 0) <= 0:
        try:
            enqueue_estimate = await _quote_backtest_cost(
                db,
                plan_code=str((entitlements or {}).get("plan_code") or "").upper() or None,
                strategy_id=payload.strategy_id,
                instrument_id=payload.instrument_id,
                timeframe=payload.timeframe,
                start_date=payload.start_date,
                end_date=payload.end_date,
                use_actual_candle_count=False,
                advanced_filters=payload.advanced_filters,
            )
            enqueue_cost = enqueue_estimate.get("total_cost")
        except Exception:
            enqueue_cost = None  # cannot price cheaply: let the worker decide
        if enqueue_cost is not None and _to_int(enqueue_cost) > 0:
            raise HTTPException(status_code=402, detail=_insufficient_credits_detail(enqueue_cost, enqueue_capacity))

    # Keep the HTTP request lightweight. Full market-data coverage, exact candle
    # counts, advanced filters and billing are validated inside the background
    # worker by _execute_backtest_sync(). The UI already requires Preview Data
    # before Run, and direct API callers receive any validation failure through
    # the persisted JobStatus instead of holding this request open for minutes.
    job_id = str(uuid4())
    plan_code = str((entitlements or {}).get("plan_code") or "").upper() or None
    job_payload = payload.model_dump(mode="json")
    job_payload["_plan_code"] = plan_code
    if strategy_pin:
        job_payload[STRATEGY_PIN_KEY] = strategy_pin
    job = JobStatus(
        id=job_id,
        user_id=as_uuid_or_str(current_user["user_id"]),
        job_type="backtest",
        status="queued",
        progress=0,
        message="Backtest queued. You can leave this page; the job will continue in the background.",
        job_data=json.dumps(job_payload),
        max_retries=0,
    )
    db.add(job)
    try:
        await db.flush()
        await register_job(db, job_id)
        await db.commit()
    except Exception as exc:
        if not _is_connection_closed_error(exc):
            raise
        # A dependency may have checked out a connection before the request and
        # the server/network can close it while a previous heavy DB operation is
        # in flight. Roll back so SQLAlchemy discards the broken connection, then
        # retry the tiny JobStatus write on a fresh pooled connection.
        logger.warning("Backtest queue JobStatus commit lost its DB connection; retrying once for job %s", job_id)
        await db.rollback()
        existing_job = await db.get(JobStatus, job_id)
        if existing_job is None:
            db.add(JobStatus(
                id=job_id,
                user_id=as_uuid_or_str(current_user["user_id"]),
                job_type="backtest",
                status="queued",
                progress=0,
                message="Backtest queued. You can leave this page; the job will continue in the background.",
                job_data=json.dumps(job_payload),
                max_retries=0,
            ))
        await db.flush()
        await register_job(db, job_id)
        await db.commit()

    dispatch_mode = "celery"
    try:
        await dispatch_job(job_id)
        # The durable dispatcher must not resend a task that is already waiting
        # behind a healthy, long-running backtest. Record successful publish.
        await db.execute(text("UPDATE backtest_execution SET dispatched_at=now() WHERE job_id=:job"),
                         {"job": job_id})
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("Backtest %s may need dispatcher reconciliation after enqueue", job_id)
        dispatch_mode = "durable_pending"

    activity_logger.info(
        "STANDARD BACKTEST queued | job=%s | mode=%s | strategy=%s | instrument=%s | timeframe=%s | range=%s..%s",
        job_id, dispatch_mode, getattr(strategy, "name", payload.strategy_id),
        getattr(instrument, "symbol", payload.instrument_id), payload.timeframe, payload.start_date, payload.end_date,
    )

    return success_response({
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "poll_url": f"/api/v1/jobs/{job_id}",
        "message": "Backtest queued successfully. Long date ranges can run without keeping the HTTP request open.",
        "execution_mode": dispatch_mode,
        "estimated_candles": None,
        "strategy_version": strategy_pin,
    }, "Backtest queued")


def history_filter_clauses(
    user_id: Any,
    *,
    strategy_id: str | None = None,
    instrument_id: int | None = None,
    timeframe: str | None = None,
    status_filter: str | None = None,
    start_date_from: date | None = None,
    start_date_to: date | None = None,
    min_profit: float | None = None,
    max_drawdown: float | None = None,
) -> list:
    """WHERE clauses for the Standard history filters, always scoped to the owner.

    Shared by the paginated /history listing and the full-history analytics so
    both always describe exactly the same set of backtests.
    """
    filters = [cast(PerformanceMetric.user_id, String) == str(user_id)]
    if strategy_id:
        filters.append(PerformanceMetric.strategy_id == strategy_id)
    if instrument_id is not None:
        filters.append(PerformanceMetric.instrument_id == instrument_id)
    if timeframe:
        filters.append(PerformanceMetric.timeframe == timeframe)
    if status_filter:
        filters.append(func.lower(PerformanceMetric.status) == status_filter.lower())
    if start_date_from:
        filters.append(PerformanceMetric.start_date >= start_date_from)
    if start_date_to:
        filters.append(PerformanceMetric.end_date <= start_date_to)
    if min_profit is not None:
        filters.append(PerformanceMetric.net_profit >= min_profit)
    if max_drawdown is not None:
        filters.append(PerformanceMetric.max_drawdown <= max_drawdown)
    return filters


@router.get("/")
async def get_backtests(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    return await get_backtest_history(page=page, page_size=page_size, db=db, current_user=current_user)


@router.get("/history")
async def get_backtest_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    strategy_id: str | None = Query(default=None),
    instrument_id: int | None = Query(default=None),
    timeframe: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    start_date_from: date | None = Query(default=None),
    start_date_to: date | None = Query(default=None),
    min_profit: float | None = Query(default=None),
    max_drawdown: float | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    filters = history_filter_clauses(
        current_user["user_id"],
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        timeframe=timeframe,
        status_filter=status_filter,
        start_date_from=start_date_from,
        start_date_to=start_date_to,
        min_profit=min_profit,
        max_drawdown=max_drawdown,
    )

    base_stmt = (
        select(PerformanceMetric, Strategy.name.label("strategy_name"), Instrument.symbol.label("instrument_symbol"))
        .options(load_only(PerformanceMetric.id, PerformanceMetric.user_id, PerformanceMetric.strategy_id, PerformanceMetric.instrument_id, PerformanceMetric.timeframe, PerformanceMetric.start_date, PerformanceMetric.end_date, PerformanceMetric.initial_capital, PerformanceMetric.final_capital, PerformanceMetric.net_profit, PerformanceMetric.max_drawdown, PerformanceMetric.sharpe_ratio, PerformanceMetric.sortino_ratio, PerformanceMetric.calmar_ratio, PerformanceMetric.win_rate, PerformanceMetric.total_trades, PerformanceMetric.winning_trades, PerformanceMetric.losing_trades, PerformanceMetric.profit_factor, PerformanceMetric.period, PerformanceMetric.return_pct, PerformanceMetric.avg_win, PerformanceMetric.avg_loss, PerformanceMetric.expectancy, PerformanceMetric.status, PerformanceMetric.created_at))
        .outerjoin(Strategy, Strategy.id == PerformanceMetric.strategy_id)
        .outerjoin(Instrument, Instrument.id == PerformanceMetric.instrument_id)
        .where(and_(*filters))
    )

    total = (
        await db.execute(
            select(func.count()).select_from(PerformanceMetric).where(and_(*filters))
        )
    ).scalar() or 0

    offset = (page - 1) * page_size
    rows = (
        await db.execute(base_stmt.order_by(desc(PerformanceMetric.created_at)).offset(offset).limit(page_size))
    ).all()

    backtest_ids = [str(row.id) for row, _, _ in rows]
    debit_map = await _get_backtest_debit_map(db, backtest_ids)

    items = []
    for row, strategy_name, instrument_symbol in rows:
        debit = debit_map.get(str(row.id), {})
        items.append(
            await _serialize_summary(
                db,
                row,
                strategy_name,
                instrument_symbol,
                credit_cost=debit.get("effective_credit_cost", debit.get("credit_cost")),
                debit_transaction_id=debit.get("debit_transaction_id"),
            )
        )

    total_pages = ceil(total / page_size) if total > 0 else 1
    return success_response(
        {
            "backtests": items,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total_count": int(total),
                "total_pages": int(total_pages),
            },
        }
    )


@router.get("/{backtest_id}")
async def get_backtest_by_id(
    backtest_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    row = (await db.execute(select(PerformanceMetric).options(load_only(PerformanceMetric.id, PerformanceMetric.user_id, PerformanceMetric.strategy_id, PerformanceMetric.instrument_id, PerformanceMetric.timeframe, PerformanceMetric.start_date, PerformanceMetric.end_date, PerformanceMetric.initial_capital, PerformanceMetric.final_capital, PerformanceMetric.net_profit, PerformanceMetric.max_drawdown, PerformanceMetric.sharpe_ratio, PerformanceMetric.sortino_ratio, PerformanceMetric.calmar_ratio, PerformanceMetric.win_rate, PerformanceMetric.total_trades, PerformanceMetric.winning_trades, PerformanceMetric.losing_trades, PerformanceMetric.profit_factor, PerformanceMetric.period, PerformanceMetric.return_pct, PerformanceMetric.avg_win, PerformanceMetric.avg_loss, PerformanceMetric.expectancy, PerformanceMetric.status, PerformanceMetric.created_at)).where(PerformanceMetric.id == backtest_id))).scalars().first()
    if not row or str(row.user_id) != str(current_user["user_id"]):
        raise HTTPException(status_code=404, detail="Backtest not found")
    debit = (await _get_backtest_debit_map(db, [str(row.id)])).get(str(row.id), {})
    return success_response(
        await _serialize_summary(
            db,
            row,
            credit_cost=debit.get("effective_credit_cost", debit.get("credit_cost")),
            debit_transaction_id=debit.get("debit_transaction_id"),
        )
    )




def _jsonish(value):
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return value
    return value




def _currency_symbol_for_code(code: str | None) -> str:
    normalized = (code or "").upper()
    if normalized == "USD":
        return "$"
    if normalized == "INR":
        return "₹"
    return code or "₹"


def _infer_currency_payload(*, instrument_symbol: str | None = None, asset_class: str | None = None, account_currency: str | None = None, currency_symbol: str | None = None, quantity_mode: str | None = None, instrument_spec: dict | None = None) -> dict:
    spec = instrument_spec if isinstance(instrument_spec, dict) else {}
    symbol_upper = (instrument_symbol or spec.get("symbol") or "").upper()
    asset_upper = (asset_class or spec.get("asset_class") or "").upper()
    account = account_currency or spec.get("account_currency")
    q_mode = quantity_mode or spec.get("quantity_mode")
    if not account:
        if symbol_upper in {"XAUUSD", "BTCUSD", "ETHUSD"} or asset_upper in {"METAL", "FOREX", "CRYPTO"}:
            account = "USD"
        else:
            account = "INR"
    if not currency_symbol:
        currency_symbol = spec.get("currency_symbol") or _currency_symbol_for_code(account)
    if not q_mode:
        if asset_upper in {"METAL", "FOREX", "CRYPTO"} or symbol_upper in {"XAUUSD", "BTCUSD", "ETHUSD"}:
            q_mode = "LOTS"
        elif asset_upper == "INDIAN_EQUITY":
            q_mode = "SHARES"
        else:
            q_mode = "SHARES"
    return {
        "account_currency": account,
        "currency_symbol": currency_symbol,
        "quantity_mode": q_mode,
        "asset_class": asset_class or spec.get("asset_class"),
        "is_legacy_currency": not bool(account_currency or spec.get("account_currency")),
    }



def _compute_trade_outcome_summary(trades_data: list[dict]) -> dict:
    """Compute reusable trade outcome metrics for report/detail responses.

    This is intentionally defensive so legacy runs with missing fields,
    JSON trade_details fallbacks, or partial trade rows do not crash the
    detail endpoint.
    """
    total = len(trades_data or [])
    winning = 0
    losing = 0
    breakeven = 0
    tp_hits = 0
    sl_hits = 0
    pnl_values: list[float] = []
    r_values: list[float] = []

    for trade in trades_data or []:
        if not isinstance(trade, dict):
            continue

        pnl = _to_float(trade.get("pnl"), 0.0)
        pnl_values.append(pnl)
        if pnl > 0:
            winning += 1
        elif pnl < 0:
            losing += 1
        if abs(pnl) < 0.000001:
            breakeven += 1

        exit_text = f"{trade.get('exit_reason') or ''} {trade.get('exit_type') or ''}".upper()
        if "TAKE_PROFIT" in exit_text or "TARGET" in exit_text or "TP" in exit_text:
            tp_hits += 1
        elif "STOP_LOSS" in exit_text or "SL" in exit_text:
            sl_hits += 1

        r_value = _to_float(trade.get("r_multiple"), None)
        if r_value is not None:
            r_values.append(r_value)

    return {
        "winning_trades_count": winning,
        "losing_trades_count": losing,
        "breakeven_trades_count": breakeven,
        "tp_hit_count": tp_hits,
        "sl_hit_count": sl_hits,
        "other_exit_count": max(total - tp_hits - sl_hits, 0),
        "best_trade_pnl": max(pnl_values) if pnl_values else None,
        "worst_trade_pnl": min(pnl_values) if pnl_values else None,
        "avg_r_multiple": (sum(r_values) / len(r_values)) if r_values else None,
        "total_r_multiple": sum(r_values) if r_values else None,
        "best_r_multiple": max(r_values) if r_values else None,
        "worst_r_multiple": min(r_values) if r_values else None,
    }

# Run-level trading-cost totals written by the engine into professional_summary. They exist only
# for runs that used the cost model; ``cost_model`` is {"enabled": False} for later cost-free runs
# and absent for runs that predate the cost model. Copied as stored, never reconstructed.
COST_SUMMARY_KEYS = (
    "gross_pnl", "total_spread_cost", "total_commission_cost", "total_slippage_cost",
    "total_costs", "avg_cost_per_trade", "costs_pct_of_gross_profit", "cost_model",
)


async def _professional_summary_overlay(db: AsyncSession, backtest_id: str, trades_data: list[dict]) -> dict:
    """Best-effort Phase 2F report metadata overlay for new and legacy runs."""
    overlay: dict = {}
    try:
        perf_cols = {meta["column_name"] for meta in await _table_columns_meta(db, "performance_metrics")}
        wanted = ["account_currency", "currency_symbol", "quantity_mode", "runtime_config_snapshot", "instrument_spec_snapshot", "professional_summary"]
        available = [col for col in wanted if col in perf_cols]
        if available:
            row = (await db.execute(text(f"SELECT {', '.join(available)} FROM performance_metrics WHERE id::text = :backtest_id LIMIT 1"), {"backtest_id": str(backtest_id)})).mappings().first()
            if row:
                for key in ["account_currency", "currency_symbol", "quantity_mode"]:
                    if key in row and row.get(key) is not None:
                        overlay[key] = row.get(key)
                runtime_config = _jsonish(row.get("runtime_config_snapshot")) if "runtime_config_snapshot" in row else None
                instrument_spec = _jsonish(row.get("instrument_spec_snapshot")) if "instrument_spec_snapshot" in row else None
                professional_summary = _jsonish(row.get("professional_summary")) if "professional_summary" in row else None
                if runtime_config is not None:
                    overlay["runtime_config_snapshot"] = runtime_config
                if instrument_spec is not None:
                    overlay["instrument_spec_snapshot"] = instrument_spec
                if isinstance(professional_summary, dict):
                    if isinstance(professional_summary.get("strategy_version"), dict):
                        overlay["strategy_version"] = professional_summary.get("strategy_version")
                    for key in ["asset_class", "avg_actual_risk", "avg_lot_size", "avg_quantity", "gross_profit", "gross_loss", *COST_SUMMARY_KEYS]:
                        if professional_summary.get(key) is not None:
                            overlay[key] = professional_summary.get(key)
    except Exception as exc:
        logger.warning("Unable to load professional summary overlay for backtest %s: %s", backtest_id, exc)

    first_trade = next((trade for trade in trades_data if isinstance(trade, dict)), None)
    if first_trade:
        for key in ["account_currency", "currency_symbol", "asset_class", "quantity_mode", "sl_mode", "position_size_mode"]:
            if not overlay.get(key) and first_trade.get(key) is not None:
                overlay[key] = first_trade.get(key)
        if not overlay.get("runtime_config_snapshot") and first_trade.get("runtime_config_snapshot") is not None:
            overlay["runtime_config_snapshot"] = first_trade.get("runtime_config_snapshot")
        if not overlay.get("instrument_spec_snapshot") and first_trade.get("instrument_spec_snapshot") is not None:
            overlay["instrument_spec_snapshot"] = first_trade.get("instrument_spec_snapshot")

    runtime_config = overlay.get("runtime_config_snapshot")
    if isinstance(runtime_config, dict):
        risk = runtime_config.get("risk") or {}
        sl_tp = runtime_config.get("sl_tp") or {}
        if isinstance(risk, dict):
            if not overlay.get("position_size_mode") and risk.get("position_size_mode"):
                overlay["position_size_mode"] = risk.get("position_size_mode")
            if overlay.get("risk_percent") is None and risk.get("risk_percent") is not None:
                overlay["risk_percent"] = risk.get("risk_percent")
        if isinstance(sl_tp, dict):
            if overlay.get("rr_ratio") is None and sl_tp.get("rr_ratio") is not None:
                overlay["rr_ratio"] = sl_tp.get("rr_ratio")
            if not overlay.get("sl_mode") and sl_tp.get("sl_mode"):
                overlay["sl_mode"] = sl_tp.get("sl_mode")

    instrument_spec = overlay.get("instrument_spec_snapshot")
    if isinstance(instrument_spec, dict):
        for src, dst in [("asset_class", "asset_class"), ("account_currency", "account_currency"), ("currency_symbol", "currency_symbol"), ("quantity_mode", "quantity_mode")]:
            if not overlay.get(dst) and instrument_spec.get(src) is not None:
                overlay[dst] = instrument_spec.get(src)

    if trades_data:
        actual_risks = [_to_float(t.get("actual_risk_amount"), None) for t in trades_data if _to_float(t.get("actual_risk_amount"), None) is not None]
        lot_sizes = [_to_float(t.get("lot_size"), None) for t in trades_data if _to_float(t.get("lot_size"), None) is not None]
        quantities = [_to_float(t.get("quantity"), None) for t in trades_data if _to_float(t.get("quantity"), None) is not None]
        pnls = [_to_float(t.get("pnl"), 0.0) for t in trades_data]
        if actual_risks and overlay.get("avg_actual_risk") is None:
            overlay["avg_actual_risk"] = sum(actual_risks) / len(actual_risks)
        if lot_sizes and overlay.get("avg_lot_size") is None:
            overlay["avg_lot_size"] = sum(lot_sizes) / len(lot_sizes)
        if quantities and overlay.get("avg_quantity") is None:
            overlay["avg_quantity"] = sum(quantities) / len(quantities)
        if overlay.get("gross_profit") is None:
            overlay["gross_profit"] = sum(v for v in pnls if v > 0)
        if overlay.get("gross_loss") is None:
            overlay["gross_loss"] = sum(v for v in pnls if v < 0)

    inferred = _infer_currency_payload(
        instrument_symbol=overlay.get("instrument_symbol"),
        asset_class=overlay.get("asset_class"),
        account_currency=overlay.get("account_currency"),
        currency_symbol=overlay.get("currency_symbol"),
        quantity_mode=overlay.get("quantity_mode"),
        instrument_spec=instrument_spec if isinstance(instrument_spec, dict) else None,
    )
    for key, value in inferred.items():
        if overlay.get(key) is None or overlay.get(key) == "Legacy":
            overlay[key] = value
    return overlay



def _timeframe_to_minutes(timeframe: str | None) -> int:
    value = str(timeframe or "5m").strip().lower()
    mapping = {
        "1m": 1,
        "3m": 3,
        "5m": 5,
        "15m": 15,
        "30m": 30,
        "1h": 60,
        "60m": 60,
        "4h": 240,
        "240m": 240,
        "1d": 1440,
        "d": 1440,
        "day": 1440,
    }
    if value in mapping:
        return mapping[value]
    try:
        if value.endswith("m"):
            return max(1, int(value[:-1]))
        if value.endswith("h"):
            return max(1, int(value[:-1]) * 60)
        if value.endswith("d"):
            return max(1, int(value[:-1]) * 1440)
    except Exception:
        return 5
    return 5


def _parse_chart_datetime(value: Any) -> datetime | None:
    # Chart lookups must use the same canonical UTC instant as market_data.
    return ensure_utc(value)


def _chart_iso_datetime(value: Any) -> str | None:
    # Always include timezone information so browsers never interpret a UTC
    # trade timestamp as their local wall-clock time.
    parsed = iso_utc(value)
    if parsed is not None:
        return parsed
    return str(value) if value else None


def _first_present(row: dict, *keys: str) -> Any:
    for key in keys:
        value = row.get(key)
        if value is not None and value != "":
            return value
    return None


def _normalise_chart_trade_aliases(row_dict: dict, *, backtest_id: str | None = None, instrument_id: Any = None, trade_index: int | None = None) -> dict:
    """Normalize legacy trade_details JSON rows into the same shape as saved Trade rows."""
    row = dict(row_dict or {})
    row["id"] = _first_present(row, "id", "trade_id")
    row["backtest_id"] = _first_present(row, "backtest_id") or backtest_id
    row["instrument_id"] = _first_present(row, "instrument_id") or instrument_id
    row["entry_time"] = _first_present(row, "entry_time", "entry_datetime", "entry_date", "open_time", "opened_at")
    row["exit_time"] = _first_present(row, "exit_time", "exit_datetime", "close_time", "closed_at")
    row["side"] = _first_present(row, "side", "direction", "trade_side")
    row["quantity"] = _first_present(row, "quantity", "qty", "size")
    row["lot_size"] = _first_present(row, "lot_size", "lot", "lots", "size")
    row["entry_price"] = _first_present(row, "entry_price", "entry", "open_price")
    row["exit_price"] = _first_present(row, "exit_price", "exit", "close_price")
    row["stop_loss"] = _first_present(row, "stop_loss", "sl", "stop")
    row["target"] = _first_present(row, "target", "tp", "take_profit")
    row["pnl"] = _first_present(row, "pnl", "profit", "net_pnl")
    row["r_multiple"] = _first_present(row, "r_multiple", "r", "r_value")
    row["exit_reason"] = _first_present(row, "exit_reason", "exit_type", "reason")
    row["exit_type"] = _first_present(row, "exit_type", "exit_reason", "reason")
    row["signal_reason"] = _first_present(row, "signal_reason", "entry_reason", "reason_detail", "notes")
    if trade_index is not None:
        row["trade_index"] = trade_index
        row["row_index"] = trade_index
        row["sequence"] = trade_index + 1
    return row


def _serialise_chart_trade(row_dict: dict) -> dict:
    risk_values = _risk_values_from_row(row_dict)
    return {
        "id": str(row_dict.get("id")) if row_dict.get("id") is not None else None,
        "backtest_id": str(row_dict.get("backtest_id")) if row_dict.get("backtest_id") is not None else None,
        "instrument_id": row_dict.get("instrument_id"),
        "entry_time": _chart_iso_datetime(row_dict.get("entry_time")),
        "exit_time": _chart_iso_datetime(row_dict.get("exit_time")),
        "side": row_dict.get("side"),
        "quantity": _to_float(row_dict.get("quantity"), None),
        "lot_size": _to_float(row_dict.get("lot_size"), None),
        "entry_price": _to_float(row_dict.get("entry_price"), None),
        "exit_price": _to_float(row_dict.get("exit_price"), None),
        "pnl": _to_float(row_dict.get("pnl"), None),
        "exit_type": row_dict.get("exit_type") or row_dict.get("exit_reason"),
        "exit_reason": row_dict.get("exit_reason") or row_dict.get("exit_type"),
        "account_currency": row_dict.get("account_currency"),
        "currency_symbol": row_dict.get("currency_symbol"),
        "asset_class": row_dict.get("asset_class"),
        "quantity_mode": row_dict.get("quantity_mode"),
        "actual_risk_amount": _to_float(row_dict.get("actual_risk_amount"), None),
        "risk_ticks": _to_float(row_dict.get("risk_ticks"), None),
        "risk_pips": _to_float(row_dict.get("risk_pips"), None),
        "reward_ticks": _to_float(row_dict.get("reward_ticks"), None),
        "expected_reward_amount": _to_float(row_dict.get("expected_reward_amount"), None),
        "sl_mode": row_dict.get("sl_mode"),
        "position_size_mode": row_dict.get("position_size_mode"),
        "runtime_config_snapshot": _jsonish(row_dict.get("runtime_config_snapshot")),
        "instrument_spec_snapshot": _jsonish(row_dict.get("instrument_spec_snapshot")),
        "lifecycle_events": _jsonish(row_dict.get("lifecycle_events")) or [],
        "signal_reason": row_dict.get("signal_reason"),
        **trade_cost_fields(row_dict),
        **risk_values,
    }


async def _load_backtest_for_chart(db: AsyncSession, backtest_id: str, current_user: dict):
    backtest_row = (
        await db.execute(
            select(PerformanceMetric, Instrument.symbol)
            .outerjoin(Instrument, Instrument.id == PerformanceMetric.instrument_id)
            .where(cast(PerformanceMetric.id, String) == str(backtest_id))
        )
    ).first()
    if not backtest_row:
        raise HTTPException(status_code=404, detail="Backtest or trade not found")

    performance_metric, instrument_symbol = backtest_row
    if str(performance_metric.user_id) != str(current_user["user_id"]):
        raise HTTPException(status_code=404, detail="Backtest or trade not found")
    return performance_metric, instrument_symbol


async def _trade_chart_select_columns(db: AsyncSession) -> tuple[list[str], list[str]]:
    trade_columns = [meta["column_name"] for meta in await _table_columns_meta(db, "trades")]
    wanted = [
        "id", "backtest_id", "instrument_id", "entry_time", "exit_time", "side", "quantity", "lot_size",
        "entry_price", "exit_price", "pnl", "exit_type", "exit_reason", "account_currency", "currency_symbol",
        "asset_class", "quantity_mode", "stop_loss", "target", "risk_points", "risk_ticks", "risk_pips",
        "reward_points", "reward_ticks", "rr_ratio", "risk_amount", "actual_risk_amount", "reward_amount",
        "expected_reward_amount", "r_multiple", "sl_mode", "position_size_mode", "runtime_config_snapshot",
        "instrument_spec_snapshot", "lifecycle_events", "signal_reason", *TRADE_COST_FIELDS,
    ]
    return trade_columns, [column for column in wanted if column in trade_columns]


def _trade_chart_order_sql(trade_columns: list[str]) -> str:
    order_parts = []
    if "entry_time" in trade_columns:
        order_parts.append("entry_time ASC NULLS LAST")
    if "exit_time" in trade_columns:
        order_parts.append("exit_time ASC NULLS LAST")
    if "id" in trade_columns:
        order_parts.append("id ASC")
    return ", ".join(order_parts) or "1 ASC"


async def _load_legacy_chart_trade_by_index(
    db: AsyncSession,
    backtest_id: str,
    performance_metric: PerformanceMetric,
    trade_index: int,
) -> dict | None:
    """Return a legacy trade_details row by displayed zero-based index.

    Some older backtests saved trades inside performance_metrics.trade_details instead of
    the trades table. The report page still renders those rows, so chart verification must
    use the same array index as the frontend when a database trade id is unavailable.
    """
    if trade_index < 0 or not await _column_exists(db, "performance_metrics", "trade_details"):
        return None

    fallback_row = (
        await db.execute(
            text("SELECT trade_details FROM performance_metrics WHERE id::text = :backtest_id LIMIT 1"),
            {"backtest_id": str(backtest_id)},
        )
    ).mappings().first()
    if not fallback_row:
        return None

    legacy_rows = _normalise_trade_detail_rows(fallback_row.get("trade_details"))
    if trade_index >= len(legacy_rows):
        return None

    row = _normalise_chart_trade_aliases(
        legacy_rows[trade_index],
        backtest_id=str(backtest_id),
        instrument_id=getattr(performance_metric, "instrument_id", None),
        trade_index=trade_index,
    )
    row["backtest_id"] = str(backtest_id)
    row["instrument_id"] = row.get("instrument_id") or getattr(performance_metric, "instrument_id", None)
    return row


async def _build_trade_chart_context_payload(
    *,
    db: AsyncSession,
    backtest_id: str,
    performance_metric: PerformanceMetric,
    instrument_symbol: str | None,
    trade_dict: dict,
    source: str = "id",
    trade_index: int | None = None,
) -> dict:
    trade_payload = _serialise_chart_trade(trade_dict)
    if trade_index is not None:
        trade_payload["trade_index"] = trade_index
        trade_payload["row_index"] = trade_index
        trade_payload["sequence"] = trade_index + 1
    trade_payload["backtest_id"] = str(backtest_id)
    if trade_payload.get("instrument_id") is None and trade_dict.get("instrument_id") is not None:
        trade_payload["instrument_id"] = trade_dict.get("instrument_id")

    timeframe = getattr(performance_metric, "timeframe", None) or "5m"
    instrument_id = trade_dict.get("instrument_id") or getattr(performance_metric, "instrument_id", None)
    entry_time = _parse_chart_datetime(trade_dict.get("entry_time"))
    exit_time = _parse_chart_datetime(trade_dict.get("exit_time"))
    if entry_time and not exit_time:
        exit_time = entry_time + timedelta(minutes=_timeframe_to_minutes(timeframe) * 30)

    candles: list[dict] = []
    warning = None
    lookup_meta: dict[str, Any] = {}
    if instrument_id is not None and entry_time is not None:
        try:
            candles, lookup_meta = await load_trade_chart_candles(
                db,
                instrument_id=instrument_id,
                timeframe=timeframe,
                entry_time=entry_time,
                exit_time=exit_time,
                candles_before=50,
                candles_after=30,
                allow_legacy_ist_shift_fallback=True,
            )
            warning = lookup_meta.get("warning")
        except Exception as exc:
            logger.warning(
                "Unable to load chart candles for backtest %s trade %s: %s",
                backtest_id,
                trade_dict.get("id") or trade_index,
                exc,
            )
            warning = "No candle data found for this trade context."
    else:
        warning = "No candle data found for this trade context."

    if not candles and warning is None:
        warning = "No candle data found for this trade context."

    # If a legacy IST/UTC offset fallback was required, align visual markers to
    # the recovered candle window while keeping the stored trade row unchanged.
    chart_entry_time = trade_payload.get("entry_time")
    chart_exit_time = trade_payload.get("exit_time")
    if candles and int(lookup_meta.get("lookup_shift_minutes") or 0) != 0:
        chart_entry_time = lookup_meta.get("lookup_entry_time") or chart_entry_time
        chart_exit_time = lookup_meta.get("lookup_exit_time") or chart_exit_time

    return {
        "trade": trade_payload,
        "candles": candles,
        "overlays": {
            "side": trade_payload.get("side"),
            "entry_price": trade_payload.get("entry_price"),
            "exit_price": trade_payload.get("exit_price"),
            "stop_loss": trade_payload.get("stop_loss"),
            "target": trade_payload.get("target"),
            "entry_time": chart_entry_time,
            "exit_time": chart_exit_time,
            "exit_reason": trade_payload.get("exit_reason") or trade_payload.get("exit_type"),
            "signal_reason": trade_payload.get("signal_reason"),
            "pnl": trade_payload.get("pnl"),
            "r_multiple": trade_payload.get("r_multiple"),
        },
        "meta": {
            "instrument_symbol": instrument_symbol,
            "timeframe": timeframe,
            "backtest_id": str(backtest_id),
            "candles_before": 50,
            "candles_after": 30,
            "warning": warning,
            "market_timestamp_storage": lookup_meta.get("market_timestamp_storage"),
            "lookup_shift_minutes": lookup_meta.get("lookup_shift_minutes", 0),
            "lookup_entry_time": lookup_meta.get("lookup_entry_time"),
            "lookup_exit_time": lookup_meta.get("lookup_exit_time"),
            "source": source,
            "trade_index": trade_index,
        },
    }


@router.get("/{backtest_id}/trades/{trade_id}/chart-context")
async def get_trade_chart_context(
    backtest_id: str,
    trade_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    performance_metric, instrument_symbol = await _load_backtest_for_chart(db, backtest_id, current_user)
    trade_columns, select_columns = await _trade_chart_select_columns(db)
    if not select_columns:
        raise HTTPException(status_code=404, detail="Backtest or trade not found")

    trade_row = (
        await db.execute(
            text(f"SELECT {', '.join(select_columns)} FROM trades WHERE id::text = :trade_id AND backtest_id::text = :backtest_id LIMIT 1"),
            {"trade_id": str(trade_id), "backtest_id": str(backtest_id)},
        )
    ).mappings().first()
    if not trade_row:
        raise HTTPException(status_code=404, detail="Backtest or trade not found")

    payload = await _build_trade_chart_context_payload(
        db=db,
        backtest_id=backtest_id,
        performance_metric=performance_metric,
        instrument_symbol=instrument_symbol,
        trade_dict=dict(trade_row),
        source="id",
        trade_index=None,
    )
    return success_response(payload)


@router.get("/{backtest_id}/trades/by-index/{trade_index}/chart-context")
async def get_trade_chart_context_by_index(
    backtest_id: str,
    trade_index: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Fallback chart context for legacy detail rows that do not carry a saved trade id.

    The frontend sends the zero-based row index from the displayed detail.trades array. The backend
    applies the same stable ordering used by the detail endpoint: entry_time ASC, exit_time ASC, id ASC.
    """
    if trade_index < 0:
        raise HTTPException(status_code=404, detail="Backtest or trade not found")

    performance_metric, instrument_symbol = await _load_backtest_for_chart(db, backtest_id, current_user)
    trade_columns, select_columns = await _trade_chart_select_columns(db)

    trade_row = None
    if select_columns:
        order_sql = _trade_chart_order_sql(trade_columns)
        trade_row = (
            await db.execute(
                text(
                    f"SELECT {', '.join(select_columns)} FROM trades "
                    f"WHERE backtest_id::text = :backtest_id ORDER BY {order_sql} LIMIT 1 OFFSET :trade_index"
                ),
                {"backtest_id": str(backtest_id), "trade_index": int(trade_index)},
            )
        ).mappings().first()

    if trade_row:
        trade_dict = dict(trade_row)
        source = "index"
    else:
        trade_dict = await _load_legacy_chart_trade_by_index(db, backtest_id, performance_metric, int(trade_index))
        source = "legacy_index"

    if not trade_dict:
        raise HTTPException(status_code=404, detail="Backtest or trade not found")

    payload = await _build_trade_chart_context_payload(
        db=db,
        backtest_id=backtest_id,
        performance_metric=performance_metric,
        instrument_symbol=instrument_symbol,
        trade_dict=trade_dict,
        source=source,
        trade_index=int(trade_index),
    )
    return success_response(payload)


@router.get("/{backtest_id}/detail")
async def get_backtest_detail(
    backtest_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    row = (await db.execute(select(PerformanceMetric).options(load_only(PerformanceMetric.id, PerformanceMetric.user_id, PerformanceMetric.strategy_id, PerformanceMetric.instrument_id, PerformanceMetric.timeframe, PerformanceMetric.start_date, PerformanceMetric.end_date, PerformanceMetric.initial_capital, PerformanceMetric.final_capital, PerformanceMetric.net_profit, PerformanceMetric.max_drawdown, PerformanceMetric.sharpe_ratio, PerformanceMetric.sortino_ratio, PerformanceMetric.calmar_ratio, PerformanceMetric.win_rate, PerformanceMetric.total_trades, PerformanceMetric.winning_trades, PerformanceMetric.losing_trades, PerformanceMetric.profit_factor, PerformanceMetric.period, PerformanceMetric.return_pct, PerformanceMetric.avg_win, PerformanceMetric.avg_loss, PerformanceMetric.expectancy, PerformanceMetric.status, PerformanceMetric.created_at)).where(PerformanceMetric.id == backtest_id))).scalars().first()
    if not row or str(row.user_id) != str(current_user["user_id"]):
        raise HTTPException(status_code=404, detail="Backtest not found")

    trades_data = []
    equity_data = []
    pnl_data = []

    try:
        trade_columns = [meta["column_name"] for meta in await _table_columns_meta(db, "trades")]
        if trade_columns:
            wanted = [
                "id", "backtest_id", "instrument_id", "entry_time", "exit_time", "side", "quantity", "lot_size", "entry_price", "exit_price", "pnl", "final_capital_after_trade", "running_capital", "capital_after_trade", "exit_type", "exit_reason",
                "account_currency", "currency_symbol", "asset_class", "quantity_mode",
                "stop_loss", "target", "risk_points", "risk_ticks", "risk_pips", "reward_points", "reward_ticks",
                "rr_ratio", "risk_amount", "actual_risk_amount", "reward_amount", "expected_reward_amount", "r_multiple",
                "sl_mode", "position_size_mode", "runtime_config_snapshot", "instrument_spec_snapshot", "lifecycle_events", "signal_reason",
                *TRADE_COST_FIELDS,
            ]
            select_columns = [column for column in wanted if column in trade_columns]
            select_sql = ", ".join(select_columns)
            order_parts = []
            if "entry_time" in trade_columns:
                order_parts.append("entry_time ASC NULLS LAST")
            if "exit_time" in trade_columns:
                order_parts.append("exit_time ASC NULLS LAST")
            if "id" in trade_columns:
                order_parts.append("id ASC")
            order_sql = ", ".join(order_parts) or "1 ASC"
            rows = (
                await db.execute(
                    text(f"SELECT {select_sql} FROM trades WHERE backtest_id::text = :backtest_id ORDER BY {order_sql}"),
                    {"backtest_id": str(backtest_id)},
                )
            ).mappings().all()
            for trade_index, row_map in enumerate(rows):
                row_dict = dict(row_map)
                risk_values = _risk_values_from_row(row_dict)
                trades_data.append(
                    {
                        "id": str(row_dict.get("id")) if row_dict.get("id") is not None else None,
                        "trade_index": trade_index,
                        "row_index": trade_index,
                        "sequence": trade_index + 1,
                        "backtest_id": str(row_dict.get("backtest_id")) if row_dict.get("backtest_id") is not None else str(backtest_id),
                        "instrument_id": row_dict.get("instrument_id") if row_dict.get("instrument_id") is not None else getattr(row, "instrument_id", None),
                        "entry_time": iso_utc(row_dict.get("entry_time")),
                        "exit_time": iso_utc(row_dict.get("exit_time")),
                        "side": row_dict.get("side"),
                        "quantity": _to_float(row_dict.get("quantity"), None),
                        "lot_size": _to_float(row_dict.get("lot_size"), None),
                        "entry_price": _to_float(row_dict.get("entry_price")),
                        "exit_price": _to_float(row_dict.get("exit_price")),
                        "pnl": _to_float(row_dict.get("pnl")),
                        "final_capital_after_trade": _to_float(row_dict.get("final_capital_after_trade"), None),
                        "running_capital": _to_float(row_dict.get("running_capital"), None),
                        "capital_after_trade": _to_float(row_dict.get("capital_after_trade"), None),
                        "exit_type": row_dict.get("exit_type") or row_dict.get("exit_reason"),
                        "exit_reason": row_dict.get("exit_reason") or row_dict.get("exit_type"),
                        "account_currency": row_dict.get("account_currency"),
                        "currency_symbol": row_dict.get("currency_symbol"),
                        "asset_class": row_dict.get("asset_class"),
                        "quantity_mode": row_dict.get("quantity_mode"),
                        "actual_risk_amount": _to_float(row_dict.get("actual_risk_amount"), None),
                        "risk_ticks": _to_float(row_dict.get("risk_ticks"), None),
                        "risk_pips": _to_float(row_dict.get("risk_pips"), None),
                        "reward_ticks": _to_float(row_dict.get("reward_ticks"), None),
                        "expected_reward_amount": _to_float(row_dict.get("expected_reward_amount"), None),
                        "sl_mode": row_dict.get("sl_mode"),
                        "position_size_mode": row_dict.get("position_size_mode"),
                        "runtime_config_snapshot": _jsonish(row_dict.get("runtime_config_snapshot")),
                        "instrument_spec_snapshot": _jsonish(row_dict.get("instrument_spec_snapshot")),
                        "lifecycle_events": _jsonish(row_dict.get("lifecycle_events")) or [],
                        "signal_reason": row_dict.get("signal_reason"),
                        **trade_cost_fields(row_dict),
                        **risk_values,
                    }
                )
    except Exception as exc:
        logger.warning("Unable to load trades for backtest %s: %s", backtest_id, exc)

    if not trades_data:
        try:
            if await _column_exists(db, "performance_metrics", "trade_details"):
                fallback_row = (
                    await db.execute(
                        text("SELECT trade_details FROM performance_metrics WHERE id::text = :backtest_id LIMIT 1"),
                        {"backtest_id": str(backtest_id)},
                    )
                ).mappings().first()
                if fallback_row:
                    trades_data = _normalise_trade_detail_rows(fallback_row.get("trade_details"))
        except Exception as exc:
            logger.warning("Unable to load fallback trade_details for backtest %s: %s", backtest_id, exc)

    try:
        equity_rows = (
            await db.execute(
                select(EquityCurve)
                .where(cast(EquityCurve.backtest_id, String) == str(backtest_id))
                .order_by(EquityCurve.timestamp.asc(), EquityCurve.event_sequence.asc())
            )
        ).scalars().all()
        equity_data = [
            {
                "timestamp": e.timestamp.isoformat() if e.timestamp else None,
                "equity": _to_float(e.equity),
            }
            for e in equity_rows
        ]
    except Exception as exc:
        logger.warning("Unable to load equity for backtest %s: %s", backtest_id, exc)

    try:
        pnl_rows = (
            await db.execute(
                select(PnLCalendar)
                .where(cast(PnLCalendar.backtest_id, String) == str(backtest_id))
                .order_by(PnLCalendar.date.asc())
            )
        ).scalars().all()
        pnl_data = [
            {
                "date": p.date.isoformat() if p.date else None,
                "pnl": _to_float(p.pnl),
            }
            for p in pnl_rows
        ]
    except Exception as exc:
        logger.warning("Unable to load pnl calendar for backtest %s: %s", backtest_id, exc)

    # Rebuild daily PnL from canonical trade timestamps in Asia/Kolkata. This
    # also corrects older pnl_calendar rows that were historically bucketed by
    # the raw UTC date rather than the displayed IST trading day.
    if trades_data:
        ist_pnl: dict[str, float] = {}
        for trade in trades_data:
            key = _date_key_from_trade(trade)
            if not key:
                continue
            ist_pnl[key] = ist_pnl.get(key, 0.0) + _to_float(trade.get("pnl"), 0.0)
        if ist_pnl:
            pnl_data = [{"date": key, "pnl": value} for key, value in sorted(ist_pnl.items())]

    debit = (await _get_backtest_debit_map(db, [str(row.id)])).get(str(row.id), {})
    summary = await _serialize_summary(
        db,
        row,
        credit_cost=debit.get("effective_credit_cost", debit.get("credit_cost")),
        debit_transaction_id=debit.get("debit_transaction_id"),
    )
    summary.update(await _professional_summary_overlay(db, str(backtest_id), trades_data))
    summary.update(_compute_trade_outcome_summary(trades_data))
    _compute_running_capital(trades_data, _to_float(summary.get("initial_capital"), 0.0))
    if _equity_dates_look_synthetic(equity_data, summary.get("start_date"), summary.get("end_date"), trades_data):
        equity_data = _rebuild_equity_from_trades(summary, trades_data)
    currency_payload = _infer_currency_payload(
        instrument_symbol=summary.get("instrument_symbol"),
        asset_class=summary.get("asset_class"),
        account_currency=summary.get("account_currency"),
        currency_symbol=summary.get("currency_symbol"),
        quantity_mode=summary.get("quantity_mode"),
        instrument_spec=summary.get("instrument_spec_snapshot") if isinstance(summary.get("instrument_spec_snapshot"), dict) else None,
    )
    summary.update({k: v for k, v in currency_payload.items() if summary.get(k) in (None, "Legacy")})
    for idx, trade in enumerate(trades_data):
        if trade.get("trade_index") is None:
            trade["trade_index"] = idx
        if trade.get("row_index") is None:
            trade["row_index"] = idx
        if trade.get("sequence") is None:
            trade["sequence"] = idx + 1
        if trade.get("backtest_id") is None:
            trade["backtest_id"] = str(backtest_id)
        if trade.get("instrument_id") is None:
            trade["instrument_id"] = getattr(row, "instrument_id", None)
        trade_payload = _infer_currency_payload(
            instrument_symbol=summary.get("instrument_symbol"),
            asset_class=trade.get("asset_class") or summary.get("asset_class"),
            account_currency=trade.get("account_currency") or summary.get("account_currency"),
            currency_symbol=trade.get("currency_symbol") or summary.get("currency_symbol"),
            quantity_mode=trade.get("quantity_mode") or summary.get("quantity_mode"),
            instrument_spec=trade.get("instrument_spec_snapshot") if isinstance(trade.get("instrument_spec_snapshot"), dict) else None,
        )
        for key, value in trade_payload.items():
            if trade.get(key) in (None, "Legacy"):
                trade[key] = value
    return success_response(
        {
            "summary": summary,
            "trades": trades_data,
            "equity_curve": equity_data,
            "pnl_calendar": pnl_data,
        }
    )

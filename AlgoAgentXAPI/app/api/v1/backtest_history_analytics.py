"""Standard backtest history analytics: full-history statistics and the PnL calendar.

Everything here is read-only and set-based. One query loads the filtered,
user-owned backtests; one grouped query buckets their canonical trade rows into
Asia/Kolkata trading days per currency. No per-backtest report is loaded, so
the cost does not grow with N extra round trips.

Calendar PnL is the sum of *backtest* trade results. It is not live account
profit, and overlapping runs (several backtests covering the same market
period) add their trades together on the same day.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Iterable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, desc, literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_current_user, get_db
from ...db.models import Instrument, PerformanceMetric, Strategy
from ...utils.api_response import success_response
from ...utils.timezone import DISPLAY_TIMEZONE_NAME, iso_utc, kolkata_date_key
from .backtests import (
    _column_udt_name,
    _infer_currency_payload,
    _jsonish,
    _normalise_trade_detail_rows,
    _parse_date_param,
    _table_columns_meta,
    _to_float,
    history_filter_clauses,
)

router = APIRouter()

COMPLETED_STATUS = "completed"
DAY_TRADES_LIMIT = 500
MAX_CALENDAR_RANGE_DAYS = 3660

CALENDAR_BASIS = "aggregated_backtest_results"
CALENDAR_DISCLAIMER = (
    "Calendar PnL is the sum of completed backtest trade results grouped by Asia/Kolkata trading day. "
    "It is simulated performance, not live account profit. Backtests that cover the same market period "
    "are added together, so overlapping runs can count the same market day more than once."
)

# Optional legacy/Phase 2F columns on performance_metrics that carry currency truth.
_OPTIONAL_PM_CURRENCY_COLUMNS = ("account_currency", "currency_symbol", "instrument_spec_snapshot", "professional_summary")


# --------------------------------------------------------------------------- pure helpers


def resolve_run_currency(
    *,
    pm_account_currency: Any = None,
    pm_currency_symbol: Any = None,
    instrument_spec_snapshot: Any = None,
    professional_summary: Any = None,
    instrument_symbol: str | None = None,
    instrument_asset_class: str | None = None,
    instrument_account_currency: str | None = None,
    instrument_currency_symbol: str | None = None,
) -> tuple[str, str]:
    """Return ``(currency_code, currency_symbol)`` for one backtest.

    Precedence: the run's own stored currency, then its immutable instrument
    snapshot, then the current instrument master, then the same symbol/asset
    class inference the reports use for legacy runs.
    """
    spec = _jsonish(instrument_spec_snapshot)
    spec = spec if isinstance(spec, dict) else {}
    summary = _jsonish(professional_summary)
    summary = summary if isinstance(summary, dict) else {}
    account = pm_account_currency or spec.get("account_currency") or instrument_account_currency
    symbol = pm_currency_symbol or spec.get("currency_symbol") or instrument_currency_symbol
    asset_class = spec.get("asset_class") or summary.get("asset_class") or instrument_asset_class
    payload = _infer_currency_payload(
        instrument_symbol=instrument_symbol or spec.get("symbol"),
        asset_class=asset_class,
        account_currency=account,
        currency_symbol=symbol,
        instrument_spec=spec,
    )
    code = str(payload.get("account_currency") or "INR").strip().upper()
    return code, str(payload.get("currency_symbol") or code)


def _return_pct(initial: float | None, final: float | None, net_profit: float | None) -> float | None:
    if initial is None or initial <= 0:
        return None
    if final is not None:
        return (final - initial) / initial * 100.0
    if net_profit is not None:
        return net_profit / initial * 100.0
    return None


def _run_ref(run: dict) -> dict:
    return {
        "id": run["id"],
        "net_profit": run["net_profit"],
        "strategy_name": run.get("strategy_name"),
        "instrument_symbol": run.get("instrument_symbol"),
        "timeframe": run.get("timeframe"),
    }


def build_history_aggregate(runs: list[dict]) -> dict:
    """Statistics over the complete filtered history (every page, not just one).

    Counts cover every filtered run; performance figures cover completed runs.
    PnL is reported per currency and never summed across currencies.
    """
    status_counts: dict[str, int] = defaultdict(int)
    completed = []
    for run in runs:
        status_counts[(run.get("status") or "unknown").lower()] += 1
        if (run.get("status") or "").lower() == COMPLETED_STATUS:
            completed.append(run)

    returns = [r for r in (_return_pct(c["initial_capital"], c["final_capital"], c["net_profit"]) for c in completed) if r is not None]
    drawdowns = [c["max_drawdown"] for c in completed if c["max_drawdown"] is not None]
    win_rates = [c["win_rate"] for c in completed if c["win_rate"] is not None and (c["total_trades"] or 0) > 0]

    by_currency: dict[str, dict] = {}
    for run in completed:
        code = run["currency"]
        group = by_currency.setdefault(code, {
            "currency": code,
            "currency_symbol": run["currency_symbol"],
            "runs": 0,
            "net_profit": Decimal("0"),
            "profitable_runs": 0,
            "losing_runs": 0,
            "best_run": None,
            "worst_run": None,
        })
        pnl = run["net_profit"] or 0.0
        group["runs"] += 1
        group["net_profit"] += Decimal(str(pnl))
        if pnl > 0:
            group["profitable_runs"] += 1
        elif pnl < 0:
            group["losing_runs"] += 1
        if run["net_profit"] is not None:
            if group["best_run"] is None or pnl > group["best_run"]["net_profit"]:
                group["best_run"] = _run_ref(run)
            if group["worst_run"] is None or pnl < group["worst_run"]["net_profit"]:
                group["worst_run"] = _run_ref(run)
    for group in by_currency.values():
        group["net_profit"] = float(group["net_profit"])

    return {
        "total_runs": len(runs),
        "completed_runs": len(completed),
        "status_counts": dict(status_counts),
        "profitable_runs": sum(1 for c in completed if (c["net_profit"] or 0) > 0),
        "losing_runs": sum(1 for c in completed if (c["net_profit"] or 0) < 0),
        "avg_return_pct": (sum(returns) / len(returns)) if returns else None,
        "avg_drawdown": (sum(drawdowns) / len(drawdowns)) if drawdowns else None,
        "avg_win_rate": (sum(win_rates) / len(win_rates)) if win_rates else None,
        "total_trades": sum(int(c["total_trades"] or 0) for c in completed),
        "winning_trades": sum(int(c["winning_trades"] or 0) for c in completed),
        "losing_trades": sum(int(c["losing_trades"] or 0) for c in completed),
        "by_currency": sorted(by_currency.values(), key=lambda g: g["currency"]),
    }


def bucket_fallback_trades(trades_by_run: dict[str, list[dict]], currency_by_run: dict[str, str]) -> list[dict]:
    """Bucket legacy ``trade_details`` JSON trades exactly like the report does.

    Used only for completed runs that have no rows in ``trades``. The day is
    the Asia/Kolkata date of exit time (entry time when there is no exit).
    """
    days: dict[tuple[str, str], dict] = {}
    for run_id, trades in trades_by_run.items():
        currency = currency_by_run.get(run_id)
        if not currency:
            continue
        for trade in trades or []:
            if not isinstance(trade, dict):
                continue
            key = kolkata_date_key(trade.get("exit_time") or trade.get("entry_time"))
            if not key:
                continue
            pnl = _to_float(trade.get("pnl"), 0.0)
            bucket = days.setdefault((currency, key), {
                "currency": currency, "date": key, "pnl": Decimal("0"), "trades": 0,
                "winning_trades": 0, "losing_trades": 0, "_runs": set(),
            })
            bucket["pnl"] += Decimal(str(pnl))
            bucket["trades"] += 1
            bucket["winning_trades"] += 1 if pnl > 0 else 0
            bucket["losing_trades"] += 1 if pnl < 0 else 0
            bucket["_runs"].add(run_id)
    out = []
    for bucket in days.values():
        runs = bucket.pop("_runs")
        bucket["backtests"] = len(runs)
        out.append(bucket)
    return out


def build_calendar(
    day_rows: Iterable[dict],
    currency_meta: dict[str, dict],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[dict]:
    """Group day rows into one calendar per currency with summary statistics.

    ``day_rows`` may contain the same (currency, date) more than once (SQL rows
    plus legacy JSON fallback); they are merged. Currencies are never combined.
    """
    merged: dict[str, dict[str, dict]] = defaultdict(dict)
    for row in day_rows:
        currency = str(row["currency"]).upper()
        day_key = row["date"].isoformat() if isinstance(row["date"], date) else str(row["date"])[:10]
        if date_from and day_key < date_from.isoformat():
            continue
        if date_to and day_key > date_to.isoformat():
            continue
        slot = merged[currency].setdefault(day_key, {
            "date": day_key, "pnl": Decimal("0"), "trades": 0, "winning_trades": 0, "losing_trades": 0, "backtests": 0,
        })
        slot["pnl"] += Decimal(str(row.get("pnl") or 0))
        slot["trades"] += int(row.get("trades") or 0)
        slot["winning_trades"] += int(row.get("winning_trades") or 0)
        slot["losing_trades"] += int(row.get("losing_trades") or 0)
        slot["backtests"] += int(row.get("backtests") or 0)

    calendars = []
    for currency in sorted(set(currency_meta) | set(merged)):
        days = sorted(merged.get(currency, {}).values(), key=lambda d: d["date"])
        for day in days:
            day["pnl"] = float(day["pnl"])
        pnls = [d["pnl"] for d in days]
        total = float(sum((Decimal(str(p)) for p in pnls), Decimal("0")))
        best = max(days, key=lambda d: d["pnl"]) if days else None
        worst = min(days, key=lambda d: d["pnl"]) if days else None
        meta = currency_meta.get(currency, {})
        calendars.append({
            "currency": currency,
            "currency_symbol": meta.get("currency_symbol") or currency,
            "completed_runs": int(meta.get("completed_runs") or 0),
            "summary": {
                "total_pnl": total,
                "trading_days": len(days),
                "profitable_days": sum(1 for p in pnls if p > 0),
                "losing_days": sum(1 for p in pnls if p < 0),
                "flat_days": sum(1 for p in pnls if p == 0),
                "avg_daily_pnl": (total / len(days)) if days else None,
                "best_day": {"date": best["date"], "pnl": best["pnl"]} if best and best["pnl"] > 0 else None,
                "worst_day": {"date": worst["date"], "pnl": worst["pnl"]} if worst and worst["pnl"] < 0 else None,
                "total_trades": sum(d["trades"] for d in days),
                "winning_trades": sum(d["winning_trades"] for d in days),
                "losing_trades": sum(d["losing_trades"] for d in days),
                "overlapping_days": sum(1 for d in days if d["backtests"] > 1),
            },
            "days": days,
        })
    return calendars


def kolkata_day_sql(column: str, udt_name: str | None) -> str:
    """SQL for the Asia/Kolkata calendar date of a canonical UTC timestamp column.

    ``timestamptz`` converts directly. Legacy ``timestamp`` columns hold naive
    UTC, so they are first pinned to UTC; reading them as local time would
    shift every trade by 5h30m (same rule as ``utils.timezone.ensure_utc``).
    """
    udt = (udt_name or "").lower()
    if udt == "timestamptz":
        return f"(({column}) AT TIME ZONE 'Asia/Kolkata')::date"
    if udt == "date":
        return f"({column})::date"
    if udt == "timestamp":
        return f"((({column}) AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata')::date"
    return f"((CAST({column} AS timestamptz)) AT TIME ZONE 'Asia/Kolkata')::date"


def _calendar_range(calendar_from: str | None, calendar_to: str | None) -> tuple[date | None, date | None]:
    start = _parse_date_param(calendar_from, "calendar_from")
    end = _parse_date_param(calendar_to, "calendar_to")
    if start and end:
        if start > end:
            raise HTTPException(status_code=422, detail="calendar_from must be on or before calendar_to.")
        if (end - start).days > MAX_CALENDAR_RANGE_DAYS:
            raise HTTPException(status_code=422, detail="Calendar range is limited to 10 years.")
    return start, end


# --------------------------------------------------------------------------- data access


def runs_statement(filters: list, pm_columns: Iterable[str]):
    """Every filtered backtest (no pagination), with the columns currency resolution needs."""
    pm_columns = set(pm_columns)
    optional = [
        literal_column(f"performance_metrics.{name}").label(f"pm_{name}")
        for name in _OPTIONAL_PM_CURRENCY_COLUMNS
        if name in pm_columns
    ]
    return (
        select(
            PerformanceMetric.id,
            PerformanceMetric.status,
            PerformanceMetric.timeframe,
            PerformanceMetric.initial_capital,
            PerformanceMetric.final_capital,
            PerformanceMetric.net_profit,
            PerformanceMetric.max_drawdown,
            PerformanceMetric.win_rate,
            PerformanceMetric.total_trades,
            PerformanceMetric.winning_trades,
            PerformanceMetric.losing_trades,
            Strategy.name.label("strategy_name"),
            Instrument.symbol.label("instrument_symbol"),
            Instrument.asset_class.label("instrument_asset_class"),
            Instrument.account_currency.label("instrument_account_currency"),
            Instrument.currency_symbol.label("instrument_currency_symbol"),
            *optional,
        )
        .outerjoin(Strategy, Strategy.id == PerformanceMetric.strategy_id)
        .outerjoin(Instrument, Instrument.id == PerformanceMetric.instrument_id)
        .where(and_(*filters))
        .order_by(desc(PerformanceMetric.created_at))
    )


async def load_filtered_runs(db: AsyncSession, filters: list) -> list[dict]:
    """One query: every filtered backtest owned by the user, with currency truth."""
    pm_columns = [meta["column_name"] for meta in await _table_columns_meta(db, "performance_metrics")]
    rows = (await db.execute(runs_statement(filters, pm_columns))).mappings().all()
    runs = []
    for row in rows:
        currency, symbol = resolve_run_currency(
            pm_account_currency=row.get("pm_account_currency"),
            pm_currency_symbol=row.get("pm_currency_symbol"),
            instrument_spec_snapshot=row.get("pm_instrument_spec_snapshot"),
            professional_summary=row.get("pm_professional_summary"),
            instrument_symbol=row.get("instrument_symbol"),
            instrument_asset_class=row.get("instrument_asset_class"),
            instrument_account_currency=row.get("instrument_account_currency"),
            instrument_currency_symbol=row.get("instrument_currency_symbol"),
        )
        runs.append({
            "id": str(row["id"]),
            "status": row.get("status"),
            "timeframe": row.get("timeframe"),
            "strategy_name": row.get("strategy_name"),
            "instrument_symbol": row.get("instrument_symbol"),
            "initial_capital": _to_float(row.get("initial_capital"), None),
            "final_capital": _to_float(row.get("final_capital"), None),
            "net_profit": _to_float(row.get("net_profit"), None),
            "max_drawdown": _to_float(row.get("max_drawdown"), None),
            "win_rate": _to_float(row.get("win_rate"), None),
            "total_trades": row.get("total_trades"),
            "winning_trades": row.get("winning_trades"),
            "losing_trades": row.get("losing_trades"),
            "currency": currency,
            "currency_symbol": symbol,
        })
    return runs


class _TradeScope:
    """SQL fragments that restrict ``trades`` to a fixed set of owned backtests."""

    def __init__(self, backtest_udt: str | None, run_ids: list[str], currencies: list[str]):
        udt = (backtest_udt or "").lower()
        self.as_uuid = udt == "uuid"
        ids, cur = [], []
        for run_id, currency in zip(run_ids, currencies):
            if self.as_uuid:
                try:
                    UUID(str(run_id))
                except ValueError:
                    continue
            ids.append(str(run_id))
            cur.append(currency)
        self.ids = ids
        self.currencies = cur
        array_type = "uuid[]" if self.as_uuid else "text[]"
        # uuid and varchar/text compare natively so idx on trades.backtest_id is used.
        self.backtest_col = "t.backtest_id" if udt in {"uuid", "varchar", "text", "bpchar"} else "t.backtest_id::text"
        self.cte = (
            "scope AS (SELECT s.backtest_id, s.currency FROM unnest("
            f"CAST(:scope_ids AS {array_type}), CAST(:scope_currencies AS text[])) AS s(backtest_id, currency))"
        )
        self.join = f"JOIN scope s ON {self.backtest_col} = s.backtest_id"
        self.present_sql = (
            f"WITH {self.cte} SELECT s.backtest_id::text AS backtest_id FROM scope s "
            f"WHERE EXISTS (SELECT 1 FROM trades t WHERE {self.backtest_col} = s.backtest_id)"
        )
        self.params = {"scope_ids": self.ids, "scope_currencies": self.currencies}


def _trade_day_expr(trade_columns: dict[str, str]) -> str | None:
    exprs = [
        kolkata_day_sql(f"t.{name}", trade_columns[name])
        for name in ("exit_time", "entry_time")
        if name in trade_columns
    ]
    if not exprs:
        return None
    return exprs[0] if len(exprs) == 1 else f"COALESCE({', '.join(exprs)})"


async def _trade_columns(db: AsyncSession) -> dict[str, str]:
    return {meta["column_name"]: str(meta.get("udt_name") or "").lower() for meta in await _table_columns_meta(db, "trades")}


async def load_trade_day_rows(
    db: AsyncSession,
    runs: list[dict],
    *,
    date_from: date | None,
    date_to: date | None,
) -> tuple[list[dict], set[str]]:
    """One grouped query: (currency, IST day) totals over the runs' trade rows.

    Returns the day rows and the ids of runs that have canonical trade rows.
    """
    if not runs:
        return [], set()
    trade_columns = await _trade_columns(db)
    day_expr = _trade_day_expr(trade_columns)
    if not trade_columns or day_expr is None or "backtest_id" not in trade_columns:
        return [], set()
    scope = _TradeScope(trade_columns.get("backtest_id"), [r["id"] for r in runs], [r["currency"] for r in runs])
    if not scope.ids:
        return [], set()
    pnl = "COALESCE(t.pnl, 0)" if "pnl" in trade_columns else "0"
    where = ["b.trade_day IS NOT NULL"]
    params: dict[str, Any] = dict(scope.params)
    if date_from:
        where.append("b.trade_day >= CAST(:date_from AS date)")
        params["date_from"] = date_from
    if date_to:
        where.append("b.trade_day <= CAST(:date_to AS date)")
        params["date_to"] = date_to
    sql = f"""
        WITH {scope.cte},
        bucketed AS (
            SELECT s.currency, s.backtest_id, {day_expr} AS trade_day, {pnl} AS pnl
            FROM trades t {scope.join}
        )
        SELECT b.currency AS currency, b.trade_day AS date,
               SUM(b.pnl) AS pnl,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE b.pnl > 0) AS winning_trades,
               COUNT(*) FILTER (WHERE b.pnl < 0) AS losing_trades,
               COUNT(DISTINCT b.backtest_id) AS backtests
        FROM bucketed b
        WHERE {' AND '.join(where)}
        GROUP BY b.currency, b.trade_day
        ORDER BY b.trade_day
    """
    day_rows = [dict(row) for row in (await db.execute(text(sql), params)).mappings().all()]
    with_rows = {str(row[0]) for row in (await db.execute(text(scope.present_sql), scope.params)).all()}
    return day_rows, with_rows


async def load_fallback_trades(db: AsyncSession, run_ids: list[str]) -> dict[str, list[dict]]:
    """Legacy runs persisted only ``performance_metrics.trade_details`` (one query)."""
    if not run_ids:
        return {}
    pm_columns = {meta["column_name"] for meta in await _table_columns_meta(db, "performance_metrics")}
    if "trade_details" not in pm_columns:
        return {}
    rows = (
        await db.execute(
            text(
                "SELECT id::text AS id, trade_details FROM performance_metrics "
                "WHERE id::text = ANY(CAST(:ids AS text[])) AND trade_details IS NOT NULL"
            ),
            {"ids": list(run_ids)},
        )
    ).mappings().all()
    return {str(row["id"]): _normalise_trade_detail_rows(row.get("trade_details")) for row in rows}


def _currency_meta(completed: list[dict]) -> dict[str, dict]:
    meta: dict[str, dict] = {}
    for run in completed:
        slot = meta.setdefault(run["currency"], {"currency_symbol": run["currency_symbol"], "completed_runs": 0})
        slot["completed_runs"] += 1
    return meta


def _completed(runs: list[dict]) -> list[dict]:
    return [r for r in runs if (r.get("status") or "").lower() == COMPLETED_STATUS]


# --------------------------------------------------------------------------- endpoints


def _filters_from_query(
    current_user: dict,
    strategy_id: str | None,
    instrument_id: int | None,
    timeframe: str | None,
    status_filter: str | None,
    start_date_from: date | None,
    start_date_to: date | None,
    min_profit: float | None,
    max_drawdown: float | None,
) -> list:
    return history_filter_clauses(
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


@router.get("/history/analytics")
async def get_backtest_history_analytics(
    strategy_id: str | None = Query(default=None),
    instrument_id: int | None = Query(default=None),
    timeframe: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    start_date_from: date | None = Query(default=None),
    start_date_to: date | None = Query(default=None),
    min_profit: float | None = Query(default=None),
    max_drawdown: float | None = Query(default=None),
    calendar_from: str | None = Query(default=None, description="First Asia/Kolkata trading day (yyyy-mm-dd)."),
    calendar_to: str | None = Query(default=None, description="Last Asia/Kolkata trading day (yyyy-mm-dd)."),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Full filtered-history statistics plus the per-currency daily PnL calendar."""
    date_from, date_to = _calendar_range(calendar_from, calendar_to)
    filters = _filters_from_query(current_user, strategy_id, instrument_id, timeframe, status_filter,
                                  start_date_from, start_date_to, min_profit, max_drawdown)
    runs = await load_filtered_runs(db, filters)
    completed = _completed(runs)

    day_rows, with_rows = await load_trade_day_rows(db, completed, date_from=date_from, date_to=date_to)
    currency_by_run = {r["id"]: r["currency"] for r in completed}
    fallback = await load_fallback_trades(db, [r["id"] for r in completed if r["id"] not in with_rows])
    day_rows.extend(bucket_fallback_trades(fallback, currency_by_run))

    calendars = build_calendar(day_rows, _currency_meta(completed), date_from=date_from, date_to=date_to)
    return success_response({
        "timezone": DISPLAY_TIMEZONE_NAME,
        "basis": CALENDAR_BASIS,
        "disclaimer": CALENDAR_DISCLAIMER,
        "range": {
            "from": date_from.isoformat() if date_from else None,
            "to": date_to.isoformat() if date_to else None,
        },
        "history": build_history_aggregate(runs),
        "calendars": calendars,
    })


@router.get("/history/analytics/day")
async def get_backtest_history_day_breakdown(
    day_param: str = Query(..., alias="date", description="Asia/Kolkata trading day (yyyy-mm-dd)."),
    currency: str = Query(..., min_length=1, max_length=12),
    strategy_id: str | None = Query(default=None),
    instrument_id: int | None = Query(default=None),
    timeframe: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    start_date_from: date | None = Query(default=None),
    start_date_to: date | None = Query(default=None),
    min_profit: float | None = Query(default=None),
    max_drawdown: float | None = Query(default=None),
    limit: int = Query(DAY_TRADES_LIMIT, ge=1, le=DAY_TRADES_LIMIT),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Trades that closed on one IST day for one currency, with per-backtest subtotals."""
    day = _parse_date_param(day_param, "date")
    code = currency.strip().upper()
    filters = _filters_from_query(current_user, strategy_id, instrument_id, timeframe, status_filter,
                                  start_date_from, start_date_to, min_profit, max_drawdown)
    runs = [r for r in _completed(await load_filtered_runs(db, filters)) if r["currency"] == code]
    run_by_id = {r["id"]: r for r in runs}

    trades: list[dict] = []
    with_rows: set[str] = set()
    trade_columns = await _trade_columns(db) if runs else {}
    day_expr = _trade_day_expr(trade_columns) if trade_columns else None
    if runs and day_expr and "backtest_id" in trade_columns:
        scope = _TradeScope(trade_columns.get("backtest_id"), list(run_by_id), [code] * len(run_by_id))
        if scope.ids:
            wanted = ["id", "side", "entry_time", "exit_time", "entry_price", "exit_price", "quantity", "lot_size", "pnl", "exit_type", "exit_reason", "r_multiple"]
            selected = ", ".join(f"t.{name}" for name in wanted if name in trade_columns)
            order = ", ".join(f"t.{name}" for name in ("exit_time", "entry_time", "id") if name in trade_columns) or "1"
            sql = f"""
                WITH {scope.cte}
                SELECT s.backtest_id::text AS backtest_id{', ' + selected if selected else ''}
                FROM trades t {scope.join}
                WHERE {day_expr} = CAST(:day AS date)
                ORDER BY {order}
            """
            for row in (await db.execute(text(sql), {**scope.params, "day": day})).mappings().all():
                trades.append(dict(row))
            with_rows = {str(r[0]) for r in (await db.execute(text(scope.present_sql), scope.params)).all()}

    day_key = day.isoformat()
    fallback = await load_fallback_trades(db, [rid for rid in run_by_id if rid not in with_rows])
    for run_id, rows in fallback.items():
        for trade in rows:
            if kolkata_date_key(trade.get("exit_time") or trade.get("entry_time")) == day_key:
                trades.append({**trade, "backtest_id": run_id})

    by_run: dict[str, dict] = {}
    serialised = []
    for trade in trades:
        run_id = str(trade.get("backtest_id"))
        run = run_by_id.get(run_id)
        if run is None:  # defence in depth: never return trades outside the owned scope
            continue
        pnl = _to_float(trade.get("pnl"), 0.0)
        group = by_run.setdefault(run_id, {
            "backtest_id": run_id, "strategy_name": run.get("strategy_name"), "instrument_symbol": run.get("instrument_symbol"),
            "timeframe": run.get("timeframe"), "pnl": Decimal("0"), "trades": 0, "winning_trades": 0, "losing_trades": 0,
        })
        group["pnl"] += Decimal(str(pnl))
        group["trades"] += 1
        group["winning_trades"] += 1 if pnl > 0 else 0
        group["losing_trades"] += 1 if pnl < 0 else 0
        serialised.append({
            "id": str(trade["id"]) if trade.get("id") is not None else None,
            "backtest_id": run_id,
            "strategy_name": run.get("strategy_name"),
            "instrument_symbol": run.get("instrument_symbol"),
            "timeframe": run.get("timeframe"),
            "side": trade.get("side"),
            "entry_time": iso_utc(trade.get("entry_time")),
            "exit_time": iso_utc(trade.get("exit_time")),
            "entry_price": _to_float(trade.get("entry_price"), None),
            "exit_price": _to_float(trade.get("exit_price"), None),
            "quantity": _to_float(trade.get("quantity"), None),
            "lot_size": _to_float(trade.get("lot_size"), None),
            "pnl": pnl,
            "r_multiple": _to_float(trade.get("r_multiple"), None),
            "exit_reason": trade.get("exit_reason") or trade.get("exit_type"),
        })
    serialised.sort(key=lambda t: (t["exit_time"] or t["entry_time"] or "", t["id"] or ""))
    backtests = sorted(by_run.values(), key=lambda g: g["pnl"], reverse=True)
    for group in backtests:
        group["pnl"] = float(group["pnl"])

    total = float(sum((Decimal(str(t["pnl"])) for t in serialised), Decimal("0")))
    symbol = runs[0]["currency_symbol"] if runs else code
    return success_response({
        "date": day_key,
        "timezone": DISPLAY_TIMEZONE_NAME,
        "currency": code,
        "currency_symbol": symbol,
        "basis": CALENDAR_BASIS,
        "summary": {
            "pnl": total,
            "trades": len(serialised),
            "winning_trades": sum(1 for t in serialised if t["pnl"] > 0),
            "losing_trades": sum(1 for t in serialised if t["pnl"] < 0),
            "backtests": len(backtests),
        },
        "backtests": backtests,
        "trades": serialised[:limit],
        "truncated": len(serialised) > limit,
    })

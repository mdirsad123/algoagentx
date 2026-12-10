from __future__ import annotations

import logging
import statistics
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_current_user, get_db
from ...services.credits.management import CreditManagementService
from ...services.feature_access import FEATURE_BROKERS, FEATURE_LIVE_TRADING, get_feature_states, parse_user_uuid
from ...utils.api_response import success_response

router = APIRouter()
logger = logging.getLogger(__name__)


RUNNING_STATUSES = ("RUNNING", "ACTIVE", "STARTED", "LIVE")
PAUSED_STATUSES = ("PAUSED", "STOPPED", "INACTIVE")
CONNECTED_STATUSES = ("CONNECTED", "ACTIVE", "READY")
# performance_metrics rows are written with status "completed" when a standard run finishes.
COMPLETED_STATUSES = ("COMPLETED", "SUCCESS", "DONE")
FAILED_STATUSES = ("FAILED", "ERROR", "CANCELLED")
# Funded runs: anything terminal that is not an engine error counts as a completed simulation.
FUNDED_NOT_COMPLETED_STATUSES = ("PENDING", "RUNNING", "SIMULATION_ERROR", "FUNDED_SIMULATION_ERROR", "RULES_INCOMPLETE")
FUNDED_PASSED_STATUSES = ("PASSED", "PASS_READY", "PAYOUT_ELIGIBLE", "PAYOUT_READY", "PAYOUT_REQUIREMENTS_MET")
HIDDEN_STRATEGY_LIFECYCLES = ("ARCHIVED", "CANCELLED")
OWN_REQUEST_VISIBLE_LIFECYCLES = ("PRIVATE_DEPLOYED", "PUBLISHED", "LIVE_APPROVED", "PRIVATE")
REQUEST_APPROVED_STATUSES = ("DEPLOYED", "PUBLISHED")
REQUEST_REJECTED_STATUSES = ("REJECTED",)
ACTIVE_SUBSCRIPTION_STATES = ("ACTIVE", "TRIAL")
MAX_RUNS_AGGREGATED = 2000


def _sql_in(values: tuple[str, ...]) -> str:
    """Render a constant tuple of trusted literals as a SQL IN list."""
    return "(" + ", ".join("'" + v.replace("'", "''") + "'" for v in values) + ")"


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except Exception:
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value or 0)
    except Exception:
        return default


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


async def _table_exists(db: AsyncSession, table_name: str) -> bool:
    try:
        result = await db.execute(
            text(
                """
                SELECT 1
                FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = :table_name
                LIMIT 1
                """
            ),
            {"table_name": table_name},
        )
        return result.scalar() is not None
    except Exception:
        await db.rollback()
        return False


async def _safe_scalar(db: AsyncSession, sql: str, params: dict[str, Any], default: Any = 0) -> Any:
    try:
        result = await db.execute(text(sql), params)
        value = result.scalar()
        return default if value is None else value
    except Exception:
        await db.rollback()
        return default


async def _safe_rows(db: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        result = await db.execute(text(sql), params)
        return [dict(row._mapping) for row in result.fetchall()]
    except Exception:
        await db.rollback()
        return []


async def _broker_summary(db: AsyncSession, user_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not await _table_exists(db, "broker_accounts"):
        return {"total_broker_accounts": 0, "connected_brokers": 0, "active_broker_accounts": 0, "accounts": []}, []

    total = await _safe_scalar(db, "SELECT COUNT(*) FROM broker_accounts WHERE CAST(user_id AS TEXT)=:user_id", {"user_id": user_id})
    connected = await _safe_scalar(
        db,
        """
        SELECT COUNT(*) FROM broker_accounts
        WHERE CAST(user_id AS TEXT)=:user_id AND UPPER(COALESCE(status, '')) IN ('CONNECTED','ACTIVE','READY')
        """,
        {"user_id": user_id},
    )
    active = await _safe_scalar(
        db,
        """
        SELECT COUNT(*) FROM broker_accounts
        WHERE CAST(user_id AS TEXT)=:user_id AND UPPER(COALESCE(status, '')) NOT IN ('DISCONNECTED','ERROR','FAILED')
        """,
        {"user_id": user_id},
    )
    accounts = await _safe_rows(
        db,
        """
        SELECT id, broker_name, broker_code, account_label, mode, status, last_connected_at, updated_at
        FROM broker_accounts
        WHERE CAST(user_id AS TEXT)=:user_id
        ORDER BY COALESCE(updated_at, created_at) DESC
        LIMIT 5
        """,
        {"user_id": user_id},
    )
    mapped = [
        {
            "id": str(row.get("id")),
            "broker_name": row.get("broker_name") or row.get("broker_code") or "Broker",
            "account_label": row.get("account_label") or "Broker Account",
            "mode": row.get("mode") or "DEMO",
            "status": row.get("status") or "UNKNOWN",
            "last_sync_at": _iso(row.get("last_connected_at") or row.get("updated_at")),
        }
        for row in accounts
    ]
    return {
        "total_broker_accounts": _to_int(total),
        "connected_brokers": _to_int(connected),
        "active_broker_accounts": _to_int(active),
        "accounts": mapped,
    }, mapped


async def _safe_scalar_opt(db: AsyncSession, sql: str, params: dict[str, Any]) -> Any | None:
    """Like _safe_scalar, but returns None (unavailable) on failure instead of a fake zero."""
    try:
        result = await db.execute(text(sql), params)
        return result.scalar()
    except Exception as exc:
        logger.warning("dashboard scalar query failed: %s", exc)
        await db.rollback()
        return _UNAVAILABLE


async def _safe_rows_opt(db: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Like _safe_rows, but returns None (unavailable) on failure instead of an empty list."""
    try:
        result = await db.execute(text(sql), params)
        return [dict(row._mapping) for row in result.fetchall()]
    except Exception as exc:
        logger.warning("dashboard rows query failed: %s", exc)
        await db.rollback()
        return None


_UNAVAILABLE = object()


def _count_or_none(value: Any) -> int | None:
    return None if value is _UNAVAILABLE else _to_int(value)


async def _strategy_summary(db: AsyncSession, uid: uuid.UUID, live_enabled: bool) -> dict[str, Any]:
    """Strategy counts without double counting.

    Visibility mirrors strategies._is_user_visible_strategy: PUBLIC non-archived strategies
    plus the user's own strategies (request-linked ones only once handed over).
    """
    own_visible = f"""
        s.created_by = :uid
        AND UPPER(COALESCE(s.lifecycle_status,'')) NOT IN {_sql_in(HIDDEN_STRATEGY_LIFECYCLES)}
        AND (s.source_request_id IS NULL OR UPPER(COALESCE(s.lifecycle_status,'')) IN {_sql_in(OWN_REQUEST_VISIBLE_LIFECYCLES)})
    """
    public_visible = f"""
        UPPER(COALESCE(s.visibility,'')) = 'PUBLIC'
        AND UPPER(COALESCE(s.lifecycle_status,'')) NOT IN {_sql_in(HIDDEN_STRATEGY_LIFECYCLES)}
    """
    row = await _safe_rows_opt(
        db,
        f"""
        SELECT
            COUNT(*) FILTER (WHERE ({public_visible}) OR ({own_visible})) AS total_available,
            COUNT(*) FILTER (WHERE {own_visible}) AS my_strategies,
            COUNT(*) FILTER (WHERE ({public_visible}) AND s.created_by IS DISTINCT FROM :uid) AS published_strategies
        FROM strategies s
        """,
        {"uid": uid},
    )
    first = row[0] if row else None

    deployed = running = paused = None
    if live_enabled and await _table_exists(db, "strategy_deployments"):
        dep = await _safe_rows_opt(
            db,
            f"""
            SELECT COUNT(*) AS deployed,
                   COUNT(*) FILTER (WHERE UPPER(COALESCE(status,'')) IN {_sql_in(RUNNING_STATUSES)}) AS running,
                   COUNT(*) FILTER (WHERE UPPER(COALESCE(status,'')) IN {_sql_in(PAUSED_STATUSES)}) AS paused
            FROM strategy_deployments WHERE user_id = :uid
            """,
            {"uid": uid},
        )
        if dep:
            deployed, running, paused = (_to_int(dep[0].get(k)) for k in ("deployed", "running", "paused"))

    return {
        "total_strategies": _to_int(first.get("total_available")) if first else None,
        "my_strategies": _to_int(first.get("my_strategies")) if first else None,
        "published_strategies": _to_int(first.get("published_strategies")) if first else None,
        # Live-trading derived counts are null when the feature is not granted.
        "deployed_strategies": deployed,
        "running_strategies": running,
        "paused_strategies": paused,
    }


# --------------------------------------------------------------------------------------
# Backtest performance (pure aggregation helpers are unit-tested)
# --------------------------------------------------------------------------------------

def _num(value: Any) -> float | None:
    """Parse DB/JSON numbers (funded summaries store Decimals as strings)."""
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or out in (float("inf"), float("-inf")):
        return None
    return out


def _ratio_to_pct(value: float | None) -> float | None:
    """Win rate / drawdown are stored as fractions; tolerate legacy rows already in percent."""
    if value is None:
        return None
    return value * 100.0 if abs(value) <= 1.0 else value


def normalize_standard_run(row: dict[str, Any]) -> dict[str, Any]:
    """performance_metrics: return_pct is a percent; win_rate and max_drawdown are fractions."""
    dd = _ratio_to_pct(_num(row.get("max_drawdown")))
    return {
        "id": str(row.get("id")),
        "kind": "STANDARD",
        "strategy_id": row.get("strategy_id"),
        "strategy_name": row.get("strategy_name") or row.get("strategy_id") or "Strategy",
        "symbol": row.get("symbol"),
        "timeframe": row.get("timeframe"),
        "return_pct": _num(row.get("return_pct")),
        "win_rate_pct": _ratio_to_pct(_num(row.get("win_rate"))),
        "profit_factor": _num(row.get("profit_factor")),
        "max_drawdown_pct": abs(dd) if dd is not None else None,
        "total_trades": _to_int(row.get("total_trades")),
        "winning_trades": _num(row.get("winning_trades")),
        "created_at": _iso(row.get("created_at")),
    }


def normalize_funded_run(row: dict[str, Any]) -> dict[str, Any]:
    """funded_backtest_runs.summary_json: return_pct, win_rate and max_drawdown_pct are fractions."""
    summary = row.get("summary_json") or {}
    if not isinstance(summary, dict):
        summary = {}
    ret = _num(summary.get("return_pct"))
    dd = _num(summary.get("max_drawdown_pct"))
    trades = _to_int(summary.get("total_trades"))
    status = str(row.get("status") or "").upper()
    return {
        "id": str(row.get("id")),
        "kind": "FUNDED",
        "strategy_id": row.get("strategy_id"),
        "strategy_name": row.get("strategy_name") or row.get("strategy_id") or "Strategy",
        "symbol": row.get("symbol"),
        "timeframe": row.get("timeframe"),
        "status": status,
        "passed": status in FUNDED_PASSED_STATUSES,
        "rule_failed": status.startswith("FAILED") or status in ("PHASE_FAILED", "BREACHED"),
        "return_pct": ret * 100.0 if ret is not None else None,
        "win_rate_pct": _ratio_to_pct(_num(summary.get("win_rate"))),
        "profit_factor": _num(summary.get("profit_factor")),
        "max_drawdown_pct": abs(dd) * 100.0 if dd is not None else None,
        "total_trades": trades,
        "winning_trades": _num(summary.get("wins")),
        "created_at": _iso(row.get("created_at")),
    }


def _median(values: list[float]) -> float | None:
    return float(statistics.median(values)) if values else None


def aggregate_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate ONE kind of run. Only unit-free metrics are combined (no currency sums).

    - average_return_pct: mean of per-run returns.
    - win_rate_pct: trade-weighted (total wins / total trades) when wins are known.
    - profit_factor: median of finite per-run values (robust to no-loss outliers).
    - max_drawdown_pct: the worst drawdown seen in any run.
    - best: highest return among completed runs only (callers pass completed runs).
    """
    returns = [r["return_pct"] for r in runs if r.get("return_pct") is not None]
    total_trades = sum(_to_int(r.get("total_trades")) for r in runs)
    win_pairs = [(r["winning_trades"], r["total_trades"]) for r in runs if r.get("winning_trades") is not None and r.get("total_trades")]
    if win_pairs and sum(t for _, t in win_pairs) > 0:
        win_rate = sum(w for w, _ in win_pairs) / sum(t for _, t in win_pairs) * 100.0
    else:
        rates = [r["win_rate_pct"] for r in runs if r.get("win_rate_pct") is not None and r.get("total_trades")]
        win_rate = (sum(rates) / len(rates)) if rates else None
    pfs = [r["profit_factor"] for r in runs if r.get("profit_factor") is not None and r.get("total_trades")]
    dds = [r["max_drawdown_pct"] for r in runs if r.get("max_drawdown_pct") is not None]

    best = None
    ranked = [r for r in runs if r.get("return_pct") is not None]
    if ranked:
        top = max(ranked, key=lambda r: (r["return_pct"], r.get("created_at") or ""))
        best = {
            "id": top["id"],
            "kind": top["kind"],
            "strategy_name": top["strategy_name"],
            "symbol": top.get("symbol"),
            "timeframe": top.get("timeframe"),
            "return_pct": top["return_pct"],
            "created_at": top.get("created_at"),
        }

    return {
        "completed": len(runs),
        "average_return_pct": (sum(returns) / len(returns)) if returns else None,
        "win_rate_pct": win_rate,
        "profit_factor": _median(pfs),
        "max_drawdown_pct": max(dds) if dds else None,
        "total_trades": total_trades,
        "best": best,
    }


def build_weekly_trend(standard_dates: list[str], funded_dates: list[str], *, weeks: int = 12, now: datetime | None = None) -> list[dict[str, Any]]:
    """Completed-run counts per ISO week (Monday start, UTC), oldest first."""
    now = now or datetime.now(timezone.utc)
    this_monday = (now - timedelta(days=now.weekday())).date()
    starts = [this_monday - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    buckets = {d: {"week_start": d.isoformat(), "standard": 0, "funded": 0} for d in starts}

    def _bucket(raw: str, key: str) -> None:
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        day = dt.astimezone(timezone.utc).date()
        monday = day - timedelta(days=day.weekday())
        if monday in buckets:
            buckets[monday][key] += 1

    for raw in standard_dates:
        _bucket(raw, "standard")
    for raw in funded_dates:
        _bucket(raw, "funded")
    return [buckets[d] for d in starts]


async def _backtest_summary(db: AsyncSession, uid: uuid.UUID) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]] | None]:
    """Returns (summary, recent_standard_runs, recent_funded_runs, failed_jobs)."""
    standard_rows = await _safe_rows_opt(
        db,
        f"""
        SELECT pm.id, pm.strategy_id, s.name AS strategy_name, i.symbol, pm.timeframe,
               pm.return_pct, pm.win_rate, pm.profit_factor, pm.max_drawdown,
               pm.total_trades, pm.winning_trades, pm.created_at
        FROM performance_metrics pm
        LEFT JOIN strategies s ON s.id = pm.strategy_id
        LEFT JOIN instruments i ON i.id = pm.instrument_id
        WHERE pm.user_id = :uid AND UPPER(COALESCE(pm.status,'')) IN {_sql_in(COMPLETED_STATUSES)}
        ORDER BY pm.created_at DESC
        LIMIT {MAX_RUNS_AGGREGATED}
        """,
        {"uid": uid},
    )
    # A missing funded table means the user simply has no funded runs (not "unavailable").
    funded_rows: list[dict[str, Any]] | None = []
    has_funded_table = await _table_exists(db, "funded_backtest_runs")
    if has_funded_table:
        funded_rows = await _safe_rows_opt(
            db,
            f"""
            SELECT fr.id, fr.strategy_id, s.name AS strategy_name, i.symbol, fr.timeframe,
                   fr.status, fr.summary_json, fr.created_at
            FROM funded_backtest_runs fr
            LEFT JOIN strategies s ON s.id = fr.strategy_id
            LEFT JOIN instruments i ON i.id = fr.instrument_id
            WHERE fr.user_id = :uid AND UPPER(COALESCE(fr.status,'')) NOT IN {_sql_in(FUNDED_NOT_COMPLETED_STATUSES)}
            ORDER BY fr.created_at DESC
            LIMIT {MAX_RUNS_AGGREGATED}
            """,
            {"uid": uid},
        )

    failed_jobs = await _safe_rows_opt(
        db,
        """
        SELECT id, status, COALESCE(completed_at, updated_at, created_at) AS at
        FROM job_status
        WHERE user_id = :uid AND job_type = 'backtest' AND LOWER(COALESCE(status,'')) IN ('failed','cancelled')
        ORDER BY COALESCE(completed_at, updated_at, created_at) DESC
        LIMIT 50
        """,
        {"uid": uid},
    )
    funded_failed = None if funded_rows is None else 0
    if funded_rows is not None and has_funded_table:
        funded_failed = _count_or_none(
            await _safe_scalar_opt(
                db,
                "SELECT COUNT(*) FROM funded_backtest_runs WHERE user_id = :uid AND UPPER(COALESCE(status,'')) IN ('SIMULATION_ERROR','FUNDED_SIMULATION_ERROR')",
                {"uid": uid},
            )
        )
    failed_standard_count = _count_or_none(
        await _safe_scalar_opt(
            db,
            "SELECT COUNT(*) FROM job_status WHERE user_id = :uid AND job_type = 'backtest' AND LOWER(COALESCE(status,'')) = 'failed'",
            {"uid": uid},
        )
    )

    standard_runs = [normalize_standard_run(r) for r in (standard_rows or [])]
    funded_runs = [normalize_funded_run(r) for r in (funded_rows or [])]

    standard = aggregate_runs(standard_runs) if standard_rows is not None else None
    if standard is not None:
        standard["failed"] = failed_standard_count
    funded = None
    if funded_rows is not None:
        funded = aggregate_runs(funded_runs)
        funded["passed"] = sum(1 for r in funded_runs if r["passed"])
        funded["rule_failed"] = sum(1 for r in funded_runs if r["rule_failed"])
        funded["pass_rate_pct"] = (funded["passed"] / len(funded_runs) * 100.0) if funded_runs else None
        funded["failed"] = funded_failed

    unique_ids = {r["strategy_id"] for r in standard_runs + funded_runs if r.get("strategy_id")}
    # Never present a partial total as the combined count: unavailable if either source failed.
    completed_total = None
    if standard is not None and funded is not None:
        completed_total = (standard["completed"] if standard else 0) + (funded["completed"] if funded else 0)
    last_dates = [r["created_at"] for r in standard_runs[:1] + funded_runs[:1] if r.get("created_at")]
    best_standard = standard.get("best") if standard else None

    summary = {
        # --- legacy keys (contract preserved) ---
        "total_backtests": completed_total,
        "completed_backtests": completed_total,
        "failed_backtests": (failed_standard_count or 0) + (funded_failed or 0)
        if failed_standard_count is not None or funded_failed is not None
        else None,
        "best_return_pct": best_standard["return_pct"] if best_standard else None,
        "best_strategy_name": best_standard["strategy_name"] if best_standard else None,
        "last_backtest_at": max(last_dates) if last_dates else None,
        # --- phase 2 ---
        "combined_completed_runs": completed_total,
        "unique_strategies_tested": len(unique_ids) if (standard_rows is not None or funded_rows is not None) else None,
        "standard": standard,
        "funded": funded,
        "activity_trend": build_weekly_trend(
            [r["created_at"] for r in standard_runs if r.get("created_at")],
            [r["created_at"] for r in funded_runs if r.get("created_at")],
        )
        if (standard_rows is not None or funded_rows is not None)
        else None,
    }
    return summary, standard_runs[:5], funded_runs[:5], failed_jobs


async def _live_summary(db: AsyncSession, user_id: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    has_deployments = await _table_exists(db, "strategy_deployments")
    has_positions = await _table_exists(db, "live_positions")
    has_orders = await _table_exists(db, "live_orders")
    has_signals = await _table_exists(db, "live_signals")

    total_dep = running = paused = 0
    live_sync = False
    approved_any = False
    approval_required = True
    if has_deployments:
        total_dep = _to_int(await _safe_scalar(db, "SELECT COUNT(*) FROM strategy_deployments WHERE CAST(user_id AS TEXT)=:user_id", {"user_id": user_id}))
        running = _to_int(await _safe_scalar(db, "SELECT COUNT(*) FROM strategy_deployments WHERE CAST(user_id AS TEXT)=:user_id AND UPPER(COALESCE(status,'')) IN ('RUNNING','ACTIVE','STARTED','LIVE')", {"user_id": user_id}))
        paused = _to_int(await _safe_scalar(db, "SELECT COUNT(*) FROM strategy_deployments WHERE CAST(user_id AS TEXT)=:user_id AND UPPER(COALESCE(status,'')) IN ('PAUSED','STOPPED','INACTIVE')", {"user_id": user_id}))
        live_sync = bool(await _safe_scalar(db, "SELECT BOOL_OR(COALESCE(live_sync_enabled, false)) FROM strategy_deployments WHERE CAST(user_id AS TEXT)=:user_id", {"user_id": user_id}, False))
        approved_any = bool(await _safe_scalar(db, "SELECT BOOL_OR(COALESCE(live_approved, false)) FROM strategy_deployments WHERE CAST(user_id AS TEXT)=:user_id", {"user_id": user_id}, False))
        approval_required = not approved_any

    open_positions = 0
    total_pnl = today_pnl = 0.0
    if has_positions:
        if has_deployments:
            primary_position_where = """
                FROM live_positions p
                JOIN strategy_deployments d ON d.id = p.deployment_id
                WHERE CAST(p.user_id AS TEXT)=:user_id
                  AND (d.broker_account_id IS NULL OR p.broker_account_id = d.broker_account_id)
            """
            open_positions = _to_int(await _safe_scalar(db, f"SELECT COUNT(*) {primary_position_where} AND UPPER(COALESCE(p.status,''))='OPEN'", {"user_id": user_id}))
            total_pnl = _to_float(await _safe_scalar(db, f"SELECT COALESCE(SUM(COALESCE(p.realized_pnl,0)+COALESCE(p.unrealized_pnl,0)),0) {primary_position_where}", {"user_id": user_id}))
            today_pnl = _to_float(await _safe_scalar(db, f"SELECT COALESCE(SUM(COALESCE(p.realized_pnl,0)+COALESCE(p.unrealized_pnl,0)),0) {primary_position_where} AND COALESCE(p.updated_at, p.created_at)::date = CURRENT_DATE", {"user_id": user_id}))
        else:
            open_positions = _to_int(await _safe_scalar(db, "SELECT COUNT(*) FROM live_positions WHERE CAST(user_id AS TEXT)=:user_id AND UPPER(COALESCE(status,''))='OPEN'", {"user_id": user_id}))
            total_pnl = _to_float(await _safe_scalar(db, "SELECT COALESCE(SUM(COALESCE(realized_pnl,0)+COALESCE(unrealized_pnl,0)),0) FROM live_positions WHERE CAST(user_id AS TEXT)=:user_id", {"user_id": user_id}))
            today_pnl = _to_float(await _safe_scalar(db, "SELECT COALESCE(SUM(COALESCE(realized_pnl,0)+COALESCE(unrealized_pnl,0)),0) FROM live_positions WHERE CAST(user_id AS TEXT)=:user_id AND COALESCE(updated_at, created_at)::date = CURRENT_DATE", {"user_id": user_id}))

    today_orders = 0
    recent_orders: list[dict[str, Any]] = []
    if has_orders:
        if has_deployments:
            today_orders = _to_int(await _safe_scalar(db, """
                SELECT COUNT(*)
                FROM live_orders o
                JOIN strategy_deployments d ON d.id = o.deployment_id
                WHERE CAST(o.user_id AS TEXT)=:user_id
                  AND o.created_at::date = CURRENT_DATE
                  AND (d.broker_account_id IS NULL OR o.broker_account_id = d.broker_account_id)
            """, {"user_id": user_id}))
            rows = await _safe_rows(db, """
                SELECT o.id, o.symbol, o.side, o.qty, o.executed_price, o.entry_price, o.status, o.created_at
                FROM live_orders o
                JOIN strategy_deployments d ON d.id = o.deployment_id
                WHERE CAST(o.user_id AS TEXT)=:user_id
                  AND (d.broker_account_id IS NULL OR o.broker_account_id = d.broker_account_id)
                ORDER BY o.created_at DESC
                LIMIT 5
            """, {"user_id": user_id})
        else:
            today_orders = _to_int(await _safe_scalar(db, "SELECT COUNT(*) FROM live_orders WHERE CAST(user_id AS TEXT)=:user_id AND created_at::date = CURRENT_DATE", {"user_id": user_id}))
            rows = await _safe_rows(db, """
                SELECT id, symbol, side, qty, executed_price, entry_price, status, created_at
                FROM live_orders
                WHERE CAST(user_id AS TEXT)=:user_id
                ORDER BY created_at DESC
                LIMIT 5
            """, {"user_id": user_id})
        recent_orders = [
            {
                "id": str(row.get("id")),
                "symbol": row.get("symbol") or "-",
                "side": row.get("side") or "-",
                "qty": _to_float(row.get("qty")),
                "price": _to_float(row.get("executed_price") or row.get("entry_price")),
                "status": row.get("status") or "UNKNOWN",
                "created_at": _iso(row.get("created_at")),
            }
            for row in rows
        ]

    recent_signals: list[dict[str, Any]] = []
    if has_signals:
        rows = await _safe_rows(db, """
            SELECT id, symbol, signal_type, side, price, confidence, status, created_at
            FROM live_signals
            WHERE CAST(user_id AS TEXT)=:user_id
            ORDER BY created_at DESC
            LIMIT 5
        """, {"user_id": user_id})
        recent_signals = [
            {
                "id": str(row.get("id")),
                "symbol": row.get("symbol") or "-",
                "signal": row.get("side") or row.get("signal_type") or "-",
                "price": _to_float(row.get("price")),
                "confidence": _to_float(row.get("confidence")),
                "status": row.get("status") or "RECEIVED",
                "created_at": _iso(row.get("created_at")),
            }
            for row in rows
        ]

    return {
        "total_deployments": total_dep,
        "running_deployments": running,
        "paused_deployments": paused,
        "live_sync_enabled": live_sync,
        "approval_required": approval_required,
        "open_positions": open_positions,
        "today_orders": today_orders,
        "today_pnl": today_pnl,
        "total_pnl": total_pnl,
    }, recent_signals, recent_orders


async def _billing_summary(db: AsyncSession, uid: uuid.UUID) -> dict[str, Any]:
    """Credits come from CreditManagementService.get_credit_capacity (wallet + subscription credits)."""
    out: dict[str, Any] = {
        "credit_balance": None,
        "wallet_credits": None,
        "subscription_credits": None,
        "credits_available": False,
        "active_subscription": None,
        "subscription_plan": None,
        "subscription_state": None,
        "billing_period": None,
        "subscription_end_at": None,
        "next_refill_at": None,
        "is_free_plan": None,
    }
    subscription_id = None
    try:
        capacity = await CreditManagementService.get_credit_capacity(db, str(uid), for_update=False)
        out.update(
            {
                "credit_balance": _to_int(capacity.get("total_available")),
                "wallet_credits": _to_int(capacity.get("wallet_balance")),
                "subscription_credits": _to_int(capacity.get("included_balance")),
                "credits_available": True,
                "subscription_state": str(capacity.get("subscription_state") or "none").upper(),
                "next_refill_at": _iso(capacity.get("next_refill_at")),
            }
        )
        out["active_subscription"] = out["subscription_state"] in ACTIVE_SUBSCRIPTION_STATES
        subscription_id = capacity.get("subscription_id")
    except Exception as exc:
        logger.warning("dashboard credit capacity failed: %s", exc)
        await db.rollback()

    rows = None
    if subscription_id:
        rows = await _safe_rows_opt(
            db,
            """
            SELECT us.plan_code_snapshot, us.billing_period_snapshot, us.end_at, p.code AS plan_code, p.billing_period
            FROM user_subscriptions us
            LEFT JOIN plans p ON p.id = us.plan_id
            WHERE us.id = :sid AND us.user_id = :uid
            LIMIT 1
            """,
            {"sid": uuid.UUID(str(subscription_id)), "uid": uid},
        )
    if rows:
        row = rows[0]
        plan = str(row.get("plan_code_snapshot") or row.get("plan_code") or "").upper() or None
        out["subscription_plan"] = plan
        out["billing_period"] = str(row.get("billing_period_snapshot") or row.get("billing_period") or "").upper() or None
        out["subscription_end_at"] = _iso(row.get("end_at"))
        out["is_free_plan"] = plan == "FREE"
    return out


def _plain_title(value: Any) -> str:
    return str(value or "").replace("_", " ").strip().title()


def build_activity_feed(
    *,
    standard_runs: list[dict[str, Any]],
    funded_runs: list[dict[str, Any]],
    failed_jobs: list[dict[str, Any]] | None,
    credit_rows: list[dict[str, Any]] | None,
    subscription_rows: list[dict[str, Any]] | None,
    request_rows: list[dict[str, Any]] | None,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """User-facing events only. No engine/runner/broker logs, error messages or diagnostics."""
    events: list[dict[str, Any]] = []

    for r in standard_runs:
        detail = " · ".join(x for x in (r.get("symbol"), r.get("timeframe")) if x)
        events.append({
            "id": f"bt-{r['id']}", "type": "BACKTEST_COMPLETED", "tone": "success",
            "title": f"Backtest completed: {r['strategy_name']}", "detail": detail or None,
            "value_pct": r.get("return_pct"), "href": f"/backtest-report/{r['id']}", "created_at": r.get("created_at"),
        })
    for r in funded_runs:
        detail = " · ".join(x for x in (r.get("symbol"), r.get("timeframe"), _plain_title(r.get("status"))) if x)
        events.append({
            "id": f"fb-{r['id']}", "type": "FUNDED_BACKTEST_COMPLETED", "tone": "success" if r.get("passed") else "neutral",
            "title": f"Funded backtest completed: {r['strategy_name']}", "detail": detail or None,
            "value_pct": r.get("return_pct"), "href": f"/funded-backtest-report/{r['id']}", "created_at": r.get("created_at"),
        })
    for j in failed_jobs or []:
        cancelled = str(j.get("status") or "").lower() == "cancelled"
        events.append({
            "id": f"job-{j['id']}", "type": "BACKTEST_CANCELLED" if cancelled else "BACKTEST_FAILED",
            "tone": "neutral" if cancelled else "danger",
            "title": "Backtest cancelled" if cancelled else "Backtest could not be completed",
            "detail": None,
            "value_pct": None, "href": "/backtest-history", "created_at": _iso(j.get("at")),
        })
    for c in credit_rows or []:
        kind = str(c.get("transaction_type") or "").lower()
        amount = abs(_to_int(_num(c.get("amount"))))
        if kind == "debit":
            title, tone, etype = f"{amount:,} credits used", "neutral", "CREDITS_DEDUCTED"
        elif kind == "refund":
            title, tone, etype = f"{amount:,} credits refunded", "success", "CREDITS_REFUNDED"
        else:
            title, tone, etype = f"{amount:,} credits added", "success", "CREDITS_ADDED"
        events.append({
            "id": f"cr-{c['id']}", "type": etype, "tone": tone, "title": title,
            "detail": None, "value_pct": None, "href": "/credits", "created_at": _iso(c.get("created_at")),
        })
    for s in subscription_rows or []:
        plan = _plain_title(s.get("plan")) or "Subscription"
        period = _plain_title(s.get("period")) if str(s.get("period") or "").upper() not in ("", "NONE") else None
        events.append({
            "id": f"sub-{s['id']}", "type": "SUBSCRIPTION_ACTIVATED", "tone": "success",
            "title": f"{plan} plan activated", "detail": period,
            "value_pct": None, "href": "/pricing", "created_at": _iso(s.get("created_at")),
        })
    for q in request_rows or []:
        status = str(q.get("status") or "").upper()
        if status in REQUEST_REJECTED_STATUSES:
            title, tone, etype = "Strategy request rejected", "danger", "STRATEGY_REQUEST_REJECTED"
        else:
            title, tone, etype = "Strategy request approved", "success", "STRATEGY_REQUEST_APPROVED"
        events.append({
            "id": f"req-{q['id']}", "type": etype, "tone": tone, "title": title,
            "detail": q.get("title"), "value_pct": None,
            "href": f"/strategies/requests/{q['id']}", "created_at": _iso(q.get("updated_at")),
        })

    events = [e for e in events if e.get("created_at")]
    events.sort(key=lambda e: e["created_at"], reverse=True)
    return events[:limit]


async def _activity_sources(db: AsyncSession, uid: uuid.UUID) -> dict[str, list[dict[str, Any]] | None]:
    credit_rows = await _safe_rows_opt(
        db,
        """
        SELECT id, transaction_type, amount, created_at
        FROM credit_transactions
        WHERE user_id = :uid
        ORDER BY created_at DESC
        LIMIT 10
        """,
        {"uid": uid},
    )
    subscription_rows = await _safe_rows_opt(
        db,
        """
        SELECT us.id, COALESCE(us.plan_code_snapshot, p.code) AS plan,
               COALESCE(us.billing_period_snapshot, p.billing_period) AS period, us.created_at
        FROM user_subscriptions us
        LEFT JOIN plans p ON p.id = us.plan_id
        WHERE us.user_id = :uid AND LOWER(COALESCE(us.status,'')) IN ('active','trial','expired','cancelled')
        ORDER BY us.created_at DESC
        LIMIT 5
        """,
        {"uid": uid},
    )
    request_rows = await _safe_rows_opt(
        db,
        f"""
        SELECT id, title, status, updated_at
        FROM strategy_requests
        WHERE user_id = :uid AND UPPER(COALESCE(status,'')) IN {_sql_in(REQUEST_APPROVED_STATUSES + REQUEST_REJECTED_STATUSES)}
        ORDER BY updated_at DESC
        LIMIT 5
        """,
        {"uid": uid},
    )
    return {"credit_rows": credit_rows, "subscription_rows": subscription_rows, "request_rows": request_rows}


@router.get("/user-summary")
async def get_user_dashboard_summary(
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Authenticated user dashboard summary. Every query is filtered to the signed-in user.

    Values are null when unavailable (query failure / feature not granted) so the UI can
    distinguish "no data" from a real zero. Broker and live-trading data are only loaded
    for users granted those features.
    """
    uid = parse_user_uuid(current_user.get("user_id") or current_user.get("id"))
    if uid is None:
        raise HTTPException(status_code=401, detail="Invalid user")
    user_id = str(uid)

    feature_states = None
    try:
        access = await get_feature_states(db, uid)
        features = access["features"]
        feature_states = access["states"]
    except Exception as exc:
        logger.warning("dashboard feature map failed: %s", exc)
        await db.rollback()
        features = None

    def _can_view(key: str) -> bool:
        # Available, or the user's own existing records after a downgrade/expiry (read-only).
        state = (feature_states or {}).get(key) or {}
        return bool(state.get("available") or state.get("read_only_access"))

    brokers_enabled = _can_view(FEATURE_BROKERS)
    live_enabled = _can_view(FEATURE_LIVE_TRADING)

    portfolio = None
    if brokers_enabled:
        portfolio, _ = await _broker_summary(db, user_id)

    live_trading = None
    recent_signals: list[dict[str, Any]] = []
    recent_orders: list[dict[str, Any]] = []
    if live_enabled:
        live_trading, recent_signals, recent_orders = await _live_summary(db, user_id)

    strategies = await _strategy_summary(db, uid, live_enabled)
    backtests, recent_standard, recent_funded, failed_jobs = await _backtest_summary(db, uid)
    billing = await _billing_summary(db, uid)
    sources = await _activity_sources(db, uid)
    activity = build_activity_feed(
        standard_runs=recent_standard,
        funded_runs=recent_funded,
        failed_jobs=(failed_jobs or [])[:5],
        **sources,
    )

    recent_backtests = [
        {
            "id": r["id"],
            "kind": r["kind"],
            "strategy_name": r["strategy_name"],
            "symbol": r.get("symbol"),
            "timeframe": r.get("timeframe") or "-",
            "status": "COMPLETED",
            "return_pct": r.get("return_pct"),
            "total_trades": r.get("total_trades"),
            "created_at": r.get("created_at"),
        }
        for r in recent_standard
    ]

    return success_response(
        {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "features": features,
            "feature_states": feature_states,
            "portfolio": portfolio,
            "strategies": strategies,
            "backtests": backtests,
            "live_trading": live_trading,
            "billing": billing,
            "recent": {
                "activity": activity,
                "recent_backtests": recent_backtests,
                "recent_signals": recent_signals,
                "recent_orders": recent_orders,
                # Technical broker/engine logs are admin-only and no longer sent to users.
                "recent_broker_logs": [],
            },
        }
    )


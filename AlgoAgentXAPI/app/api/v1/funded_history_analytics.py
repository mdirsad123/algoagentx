"""Funded backtest history calendar: aggregate of persisted daily snapshots.

Source of truth is ``FundedBacktestDailySnapshot`` exactly as the simulator
persisted it (the same rows the per-run ``/{run_id}/days`` endpoint returns).
Nothing is re-simulated or re-evaluated here.

One grouped query buckets the user's snapshot rows by (account currency,
trading date). Accounts in different currencies are never combined, and
funded balances are reported separately from Standard backtest PnL.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Iterable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Integer, and_, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_current_user, get_db
from ...db.models import FundedBacktestDailySnapshot, FundedBacktestPhase, FundedBacktestRun
from ...utils.api_response import success_response
from .funded_backtests import daily_snapshot_payload

router = APIRouter()

MAX_CALENDAR_RANGE_DAYS = 3660
DEFAULT_CURRENCY = "USD"
CALENDAR_BASIS = "funded_account_simulation"
CALENDAR_DISCLAIMER = (
    "Funded calendar figures are simulated prop-account balances from completed funded backtests, grouped by each "
    "account's rule trading day. They are not live account profit and are kept separate from Standard backtest PnL. "
    "Accounts in different currencies are never combined; several runs on the same day are summed, so overlapping "
    "runs can count the same market day more than once."
)

_Snap = FundedBacktestDailySnapshot
_Run = FundedBacktestRun

# Same fallback the existing history list uses for account_currency.
_profile_snapshot = _Run.funded_profile_snapshot["profile"]
CURRENCY_EXPR = func.upper(func.coalesce(func.nullif(func.trim(_profile_snapshot["account_currency"].astext), ""), DEFAULT_CURRENCY))


# --------------------------------------------------------------------------- filters & statements


def funded_run_filter_clauses(
    user_id: Any,
    *,
    profile_id: UUID | None = None,
    strategy_id: str | None = None,
    instrument_id: int | None = None,
    status_filter: str | None = None,
    start_date_from: date | None = None,
    start_date_to: date | None = None,
) -> list:
    """Owner-scoped run filters. Admins are deliberately NOT widened: this is the user's own history."""
    filters = [_Run.user_id == _as_uuid(user_id)]
    if profile_id:
        filters.append(_Run.profile_id == profile_id)
    if strategy_id:
        filters.append(_Run.strategy_id == strategy_id)
    if instrument_id:
        filters.append(_Run.instrument_id == instrument_id)
    if status_filter:
        filters.append(_Run.status == status_filter.upper())
    if start_date_from:
        filters.append(_Run.start_date >= start_date_from)
    if start_date_to:
        filters.append(_Run.end_date <= start_date_to)
    return filters


def _as_uuid(value: Any) -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid user") from None


def _date_clauses(date_from: date | None, date_to: date | None) -> list:
    clauses = []
    if date_from:
        clauses.append(_Snap.trading_date >= date_from)
    if date_to:
        clauses.append(_Snap.trading_date <= date_to)
    return clauses


def day_aggregate_statement(filters: list, date_from: date | None = None, date_to: date | None = None):
    """One row per (currency, trading date) across every filtered run."""
    currency = CURRENCY_EXPR.label("currency")
    return (
        select(
            currency,
            _Snap.trading_date.label("date"),
            func.sum(_Snap.day_pnl).label("pnl"),
            func.sum(_Snap.start_balance).label("start_balance"),
            func.sum(_Snap.trades_count).label("trades"),
            func.sum(_Snap.winning_trades).label("winning_trades"),
            func.sum(_Snap.losing_trades).label("losing_trades"),
            func.max(_Snap.daily_drawdown_pct).label("worst_daily_drawdown_pct"),
            func.max(_Snap.daily_drawdown_amount).label("worst_daily_drawdown_amount"),
            func.count().label("accounts"),
            func.sum(case((_Snap.trades_count > 0, 1), else_=0)).label("trading_accounts"),
            func.sum(cast(_Snap.qualifying_day, Integer)).label("qualifying_accounts"),
            func.sum(case((_Snap.failure_reason.isnot(None), 1), else_=0)).label("failed_accounts"),
        )
        .select_from(_Snap)
        .join(_Run, _Run.id == _Snap.funded_backtest_id)
        .where(and_(*filters, *_date_clauses(date_from, date_to)))
        .group_by(CURRENCY_EXPR, _Snap.trading_date)
        .order_by(_Snap.trading_date)
    )


def scope_statement(filters: list):
    """Filtered runs grouped by currency, account profile and status (counts only)."""
    # Build each JSON field expression ONCE and reuse it in SELECT and GROUP BY: a second
    # ``["name"].astext`` gets new bind parameters, and PostgreSQL then rejects the query because
    # the grouped expression no longer matches the selected one (GroupingError).
    name = _profile_snapshot["name"].astext
    provider = _profile_snapshot["provider_name"].astext
    challenge = _profile_snapshot["challenge_type"].astext
    size = _profile_snapshot["account_size"].astext
    return (
        select(
            CURRENCY_EXPR.label("currency"),
            _Run.profile_id.label("profile_id"),
            name.label("profile_name"),
            provider.label("provider_name"),
            challenge.label("challenge_type"),
            size.label("account_size"),
            _Run.status.label("status"),
            func.count().label("runs"),
        )
        .where(and_(*filters))
        .group_by(CURRENCY_EXPR, _Run.profile_id, name, provider, challenge, size, _Run.status)
    )


def day_detail_statement(filters: list, day: date, currency: str):
    """Every filtered run's snapshot for one trading date in one currency."""
    return (
        select(_Snap, _Run, FundedBacktestPhase.phase_name, FundedBacktestPhase.phase_number)
        .join(_Run, _Run.id == _Snap.funded_backtest_id)
        .outerjoin(FundedBacktestPhase, FundedBacktestPhase.id == _Snap.funded_phase_id)
        .where(and_(*filters, _Snap.trading_date == day, CURRENCY_EXPR == currency.upper()))
        .order_by(_Snap.day_pnl.desc())
    )


# --------------------------------------------------------------------------- pure aggregation


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value)) if value is not None else Decimal("0")
    except Exception:
        return Decimal("0")


def build_scope(scope_rows: Iterable[dict]) -> tuple[dict[str, dict], dict[str, int], int]:
    """Per-currency account profiles + run counts, and overall status counts."""
    per_currency: dict[str, dict] = {}
    status_counts: dict[str, int] = defaultdict(int)
    total = 0
    for row in scope_rows:
        code = str(row.get("currency") or DEFAULT_CURRENCY).upper()
        runs = int(row.get("runs") or 0)
        total += runs
        status_counts[str(row.get("status") or "UNKNOWN").upper()] += runs
        bucket = per_currency.setdefault(code, {"runs": 0, "profiles": {}})
        bucket["runs"] += runs
        pid = str(row.get("profile_id")) if row.get("profile_id") else "unknown"
        profile = bucket["profiles"].setdefault(pid, {
            "profile_id": None if pid == "unknown" else pid,
            "name": row.get("profile_name") or "Funded Account",
            "provider_name": row.get("provider_name"),
            "challenge_type": row.get("challenge_type"),
            "account_size": _num(row.get("account_size")),
            "runs": 0,
        })
        profile["runs"] += runs
    return per_currency, dict(status_counts), total


def build_funded_calendars(day_rows: Iterable[dict], scope: dict[str, dict]) -> list[dict]:
    """Group snapshot day rows into one calendar per account currency.

    Daily return is balance-weighted (sum of day PnL / sum of start balances), so
    accounts of different sizes are not averaged as if equal. Daily drawdown is
    the worst single account's drawdown that day.
    """
    by_currency: dict[str, list[dict]] = defaultdict(list)
    for row in day_rows:
        code = str(row.get("currency") or DEFAULT_CURRENCY).upper()
        pnl = _dec(row.get("pnl"))
        start_balance = _dec(row.get("start_balance"))
        day_key = row["date"].isoformat() if isinstance(row["date"], date) else str(row["date"])[:10]
        accounts = int(row.get("accounts") or 0)
        trading_accounts = int(row.get("trading_accounts") or 0)
        qualifying = int(row.get("qualifying_accounts") or 0)
        failed = int(row.get("failed_accounts") or 0)
        if failed:
            day_status = "FAILED"
        elif trading_accounts and qualifying >= trading_accounts:
            day_status = "QUALIFYING"
        elif qualifying:
            day_status = "PARTIAL"
        elif trading_accounts:
            day_status = "NOT_QUALIFYING"
        else:
            day_status = "NO_TRADES"
        by_currency[code].append({
            "date": day_key,
            "pnl": float(pnl),
            "return_pct": float(pnl / start_balance) if start_balance > 0 else None,
            "start_balance": float(start_balance),
            "trades": int(row.get("trades") or 0),
            "winning_trades": int(row.get("winning_trades") or 0),
            "losing_trades": int(row.get("losing_trades") or 0),
            "worst_daily_drawdown_pct": _num(row.get("worst_daily_drawdown_pct")),
            "worst_daily_drawdown_amount": _num(row.get("worst_daily_drawdown_amount")),
            "accounts": accounts,
            "trading_accounts": trading_accounts,
            "qualifying_accounts": qualifying,
            "failed_accounts": failed,
            "status": day_status,
        })

    calendars = []
    for code in sorted(set(scope) | set(by_currency)):
        days = sorted(by_currency.get(code, []), key=lambda d: d["date"])
        trading = [d for d in days if d["trades"] > 0]
        total = float(sum((Decimal(str(d["pnl"])) for d in days), Decimal("0")))
        best = max(days, key=lambda d: d["pnl"]) if days else None
        worst = min(days, key=lambda d: d["pnl"]) if days else None
        dds = [d["worst_daily_drawdown_pct"] for d in days if d["worst_daily_drawdown_pct"] is not None]
        meta = scope.get(code, {"runs": 0, "profiles": {}})
        calendars.append({
            "currency": code,
            "runs": meta["runs"],
            "profiles": sorted(meta["profiles"].values(), key=lambda p: (-(p["runs"]), p["name"] or "")),
            "summary": {
                "total_pnl": total,
                "calendar_days": len(days),
                "trading_days": len(trading),
                "profitable_days": sum(1 for d in days if d["pnl"] > 0),
                "losing_days": sum(1 for d in days if d["pnl"] < 0),
                "failed_days": sum(1 for d in days if d["failed_accounts"] > 0),
                "qualifying_days": sum(1 for d in days if d["qualifying_accounts"] > 0),
                "avg_daily_pnl": (total / len(trading)) if trading else None,
                "best_day": {"date": best["date"], "pnl": best["pnl"], "return_pct": best["return_pct"]} if best and best["pnl"] > 0 else None,
                "worst_day": {"date": worst["date"], "pnl": worst["pnl"], "return_pct": worst["return_pct"]} if worst and worst["pnl"] < 0 else None,
                "worst_daily_drawdown_pct": max(dds) if dds else None,
                "total_trades": sum(d["trades"] for d in days),
                "winning_trades": sum(d["winning_trades"] for d in days),
                "losing_trades": sum(d["losing_trades"] for d in days),
                "overlapping_days": sum(1 for d in days if d["accounts"] > 1),
            },
            "days": days,
        })
    return calendars


def _calendar_range(calendar_from: date | None, calendar_to: date | None) -> None:
    if calendar_from and calendar_to:
        if calendar_from > calendar_to:
            raise HTTPException(status_code=422, detail="calendar_from must be on or before calendar_to.")
        if (calendar_to - calendar_from).days > MAX_CALENDAR_RANGE_DAYS:
            raise HTTPException(status_code=422, detail="Calendar range is limited to 10 years.")


def _run_context(run: FundedBacktestRun) -> dict:
    profile = (run.funded_profile_snapshot or {}).get("profile") or {}
    summary = run.summary_json or {}
    return {
        "funded_backtest_id": str(run.id),
        "profile_id": str(run.profile_id) if run.profile_id else None,
        "account_name": profile.get("name"),
        "provider_name": profile.get("provider_name"),
        "challenge_type": profile.get("challenge_type"),
        "account_size": _num(profile.get("account_size")),
        "account_currency": (profile.get("account_currency") or DEFAULT_CURRENCY).upper(),
        "strategy_id": run.strategy_id,
        "strategy_name": summary.get("source_strategy_name"),
        "instrument_id": run.instrument_id,
        "instrument_symbol": summary.get("source_instrument_symbol"),
        "timeframe": run.timeframe,
        "run_status": run.status,
    }


# --------------------------------------------------------------------------- endpoints


@router.get("/history/calendar")
async def get_funded_history_calendar(
    profile_id: UUID | None = None,
    strategy_id: str | None = None,
    instrument_id: int | None = None,
    status_filter: str | None = Query(None, alias="status"),
    start_date_from: date | None = None,
    start_date_to: date | None = None,
    calendar_from: date | None = Query(None, description="First trading date (yyyy-mm-dd)."),
    calendar_to: date | None = Query(None, description="Last trading date (yyyy-mm-dd)."),
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Aggregate daily calendar over the user's own filtered funded runs (two queries total)."""
    _calendar_range(calendar_from, calendar_to)
    filters = funded_run_filter_clauses(
        current_user["user_id"], profile_id=profile_id, strategy_id=strategy_id, instrument_id=instrument_id,
        status_filter=status_filter, start_date_from=start_date_from, start_date_to=start_date_to,
    )
    scope_rows = [dict(r) for r in (await db.execute(scope_statement(filters))).mappings().all()]
    scope, status_counts, total_runs = build_scope(scope_rows)
    day_rows = [dict(r) for r in (await db.execute(day_aggregate_statement(filters, calendar_from, calendar_to))).mappings().all()] if total_runs else []
    return success_response({
        "basis": CALENDAR_BASIS,
        "disclaimer": CALENDAR_DISCLAIMER,
        "range": {"from": calendar_from.isoformat() if calendar_from else None, "to": calendar_to.isoformat() if calendar_to else None},
        "total_runs": total_runs,
        "status_counts": status_counts,
        "calendars": build_funded_calendars(day_rows, scope),
    })


@router.get("/history/calendar/day")
async def get_funded_history_calendar_day(
    day: date = Query(..., alias="date"),
    currency: str = Query(..., min_length=1, max_length=12),
    profile_id: UUID | None = None,
    strategy_id: str | None = None,
    instrument_id: int | None = None,
    status_filter: str | None = Query(None, alias="status"),
    start_date_from: date | None = None,
    start_date_to: date | None = None,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Each owned run's persisted snapshot for one trading date (same fields as /{run_id}/days)."""
    filters = funded_run_filter_clauses(
        current_user["user_id"], profile_id=profile_id, strategy_id=strategy_id, instrument_id=instrument_id,
        status_filter=status_filter, start_date_from=start_date_from, start_date_to=start_date_to,
    )
    code = currency.strip().upper()
    rows = (await db.execute(day_detail_statement(filters, day, code))).all()
    accounts = []
    for snapshot, run, phase_name, phase_number in rows:
        accounts.append({
            **_run_context(run),
            "phase_name": phase_name,
            "phase_number": phase_number,
            "snapshot": daily_snapshot_payload(snapshot),
        })
    total = sum((_dec(a["snapshot"].get("day_pnl")) for a in accounts), Decimal("0"))
    start = sum((_dec(a["snapshot"].get("start_balance")) for a in accounts), Decimal("0"))
    return success_response({
        "date": day.isoformat(),
        "currency": code,
        "basis": CALENDAR_BASIS,
        "summary": {
            "pnl": float(total),
            "return_pct": float(total / start) if start > 0 else None,
            "accounts": len(accounts),
            "trades": sum(int(a["snapshot"].get("trades_count") or 0) for a in accounts),
            "winning_trades": sum(int(a["snapshot"].get("winning_trades") or 0) for a in accounts),
            "losing_trades": sum(int(a["snapshot"].get("losing_trades") or 0) for a in accounts),
            "qualifying_accounts": sum(1 for a in accounts if a["snapshot"].get("qualifying_day")),
            "failed_accounts": sum(1 for a in accounts if a["snapshot"].get("failure_reason")),
        },
        "accounts": accounts,
    })

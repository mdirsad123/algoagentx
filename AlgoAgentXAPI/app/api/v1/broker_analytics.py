"""Brokers account overview: statistics from saved trades.

GET  /broker-accounts/{id}/analytics                 cards, funded limits/progress, calendar, charts, statistics, sync status
GET  /broker-accounts/{id}/trades                    closed trades table (25 per page by default) with journal notes/tags
GET  /broker-accounts/{id}/trades/export             the same trades as CSV
PUT  /broker-accounts/{id}/trades/{trade_id}/journal  save the note and tags of one trade
POST /broker-accounts/{id}/trades/sync               Sync button: queue one background sync, return immediately
GET  /broker-accounts/{id}/trades/sync               sync status (polled while a sync runs; database only)
GET  /broker-accounts/journal/tags                   the user's tags (for suggestions)
GET  /broker-accounts/combined/analytics             all the user's TradeLocker + MT5 accounts of one currency
GET  /broker-accounts/combined/trades                combined trades table
GET  /broker-accounts/combined/trades/export         combined trades as CSV

Only POST .../trades/sync leads to a broker request (in the background worker). Everything else reads
our database, so opening, reloading or filtering the page never calls the broker.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import time
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.dependencies import get_current_user, get_db
from ...db.models import BrokerAccount, BrokerClosedTrade, BrokerTradeJournal, FundedBrokerAccountState
from ...schemas.live_trading import BrokerAccountOut
from ...services.broker_analytics import metrics
from ...services.broker_analytics import sync as broker_sync
from ...utils.api_response import success_response
from .live_common import dump_one, get_broker_account_or_404, user_id_from

logger = logging.getLogger(__name__)
router = APIRouter()

SIDES = {"LONG", "SHORT"}
MAX_TAGS = 10
MAX_TAG_LENGTH = 30
MAX_NOTE_LENGTH = 5000


def _parse_date(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{name} must be YYYY-MM-DD") from None


def _filter(date_from: str | None, date_to: str | None, symbol: str | None, side: str | None,
            tag: str | None = None) -> metrics.TradeFilter:
    side_value = (side or "").strip().upper() or None
    if side_value in {"ALL"}:
        side_value = None
    if side_value is not None and side_value not in SIDES:
        raise HTTPException(status_code=422, detail="side must be LONG or SHORT")
    flt = metrics.TradeFilter(date_from=_parse_date(date_from, "from"), date_to=_parse_date(date_to, "to"),
                              symbol=(symbol or "").strip() or None, side=side_value, tag=(tag or "").strip() or None)
    if flt.date_from and flt.date_to and flt.date_from > flt.date_to:
        raise HTTPException(status_code=422, detail="from must be on or before to")
    return flt


def _filters_block(flt: metrics.TradeFilter) -> dict:
    return {"from": flt.date_from, "to": flt.date_to, "symbol": flt.symbol, "side": flt.side, "tag": flt.tag}


async def _saved_trades(db: AsyncSession, account: BrokerAccount) -> tuple[str | None, list[metrics.Trade]]:
    """The account's trades (current external account only) with their journal notes and tags."""
    external_id = await broker_sync.external_account_id(db, account)
    if not external_id:
        return None, []
    rows = (await db.execute(select(BrokerClosedTrade).where(
        BrokerClosedTrade.broker_account_id == account.id,
        BrokerClosedTrade.external_account_id == external_id,
    ).order_by(BrokerClosedTrade.closed_at, BrokerClosedTrade.external_trade_id))).scalars().all()
    trades = metrics.build_trades(rows)
    journal = {j.trade_id: j for j in (await db.execute(select(BrokerTradeJournal).where(
        BrokerTradeJournal.broker_account_id == account.id,
        BrokerTradeJournal.external_account_id == external_id))).scalars().all()}
    for trade in trades:
        trade.account_id, trade.account_label = str(account.id), account.account_label
        entry = journal.get(trade.id)
        if entry is not None:
            trade.note = entry.note
            trade.tags = [str(t) for t in (entry.tags or []) if t]
    return external_id, trades


def _progress(st: FundedBrokerAccountState) -> dict:
    """Funded progress inputs as the live system keeps them (target, verified values, days)."""
    rules = st.phase_rules_snapshot if isinstance(st.phase_rules_snapshot, dict) else {}
    min_days = rules.get("minimum_trading_days")
    mode = str(rules.get("qualifying_day_mode") or "").upper()
    counted = st.qualifying_days if mode == "MIN_PROFIT_DAY" else st.trading_days
    iso = lambda v: v.isoformat() if v else None  # noqa: E731
    return {
        "status": st.status, "phase_number": st.phase_number, "phase_name": rules.get("phase_name"),
        "phase_started_at": iso(st.phase_started_at), "initial_account_size": st.initial_account_size,
        "account_currency": st.account_currency,
        "target_required": bool(rules.get("profit_target_required", True)),
        "profit_target_pct": rules.get("profit_target_pct"), "target_metric": st.target_metric,
        "target_value": st.target_value, "target_progress_pct": st.target_progress_pct,
        "verified_balance": st.last_verified_balance, "verified_equity": st.last_verified_equity,
        "verified_at": iso(st.broker_snapshot_at),
        "trading_days": st.trading_days, "qualifying_days": st.qualifying_days,
        "qualifying_day_mode": mode or None,
        "minimum_qualifying_day_profit_pct": rules.get("minimum_qualifying_day_profit_pct"),
        "minimum_trading_days": min_days,
        "days_needed": max(0, int(min_days) - int(counted or 0)) if min_days is not None else None,
        "target_reached_at": iso(st.target_reached_at), "pass_ready_at": iso(st.pass_ready_at),
        "passed_at": iso(st.passed_at), "breached_at": iso(st.breached_at), "breach_reason": st.breach_reason,
    }


async def _funded_view(db: AsyncSession, account: BrokerAccount) -> dict | None:
    from ...services.live.funded_daily_capacity import funded_daily_views
    views = await funded_daily_views(db, [account])
    view = views.get(str(account.id))
    if not view:
        return None
    st = (await db.execute(select(FundedBrokerAccountState).where(
        FundedBrokerAccountState.broker_account_id == account.id))).scalar_one_or_none()
    initial = Decimal(str(st.initial_account_size)) if st is not None and st.initial_account_size is not None else None
    floor = view.get("max_loss_floor")
    view = dict(view)
    view.pop("broker_day", None)
    view["initial_account_size"] = initial
    view["max_loss_allowance"] = (initial - floor) if initial is not None and floor is not None else None
    view["progress"] = _progress(st) if st is not None else None
    return view


def _account_block(account: BrokerAccount) -> dict:
    data = dump_one(BrokerAccountOut, account)
    return {"id": str(account.id), "account_label": account.account_label, "provider": broker_sync.provider_of(account),
            "status": account.status, "mode": account.mode, "server_name": account.server_name,
            "financial": data.get("financial")}


def _page(trades: list[metrics.Trade], page: int, page_size: int) -> dict:
    ordered = sorted(trades, key=lambda t: (t.closed_at, t.id), reverse=True)
    start = (page - 1) * page_size
    return {"rows": [t.as_dict() for t in ordered[start:start + page_size]], "total": len(ordered), "page": page,
            "page_size": page_size}


# --------------------------------------------------------------------------- CSV

CSV_COLUMNS = ("account", "trade_id", "trade_date", "opened_at", "closed_at", "symbol", "side", "quantity", "open_price",
               "close_price", "hold_minutes", "gross_pnl", "commission", "swap", "net_pnl", "outcome", "closes", "tags", "note")


def _safe_text(value: Any) -> str:
    """Spreadsheet-safe text: a cell starting with = + - @ is never run as a formula."""
    text = "" if value is None else str(value)
    return f"'{text}" if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _plain(value: Decimal | None) -> str:
    """0.5000000000 -> 0.5 (no exponent)."""
    if value is None:
        return ""
    text = format(Decimal(value).normalize(), "f")
    return text


def trades_csv(trades: list[metrics.Trade]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
    for t in sorted(trades, key=lambda t: (t.closed_at, t.id)):
        d = t.as_dict()
        hold = d["hold_seconds"]
        writer.writerow([
            _safe_text(t.account_label), _safe_text(t.id), d["trade_date"], d["opened_at"] or "", d["closed_at"],
            _safe_text(t.symbol), t.side or "", _plain(t.quantity), _plain(t.open_price), _plain(t.close_price),
            "" if hold is None else round(hold / 60, 1), d["gross_pnl"], d["commission"], d["swap"], d["net_pnl"],
            d["outcome"], d["closes"], _safe_text(", ".join(t.tags)), _safe_text(t.note),
        ])
    return buffer.getvalue()


def _csv_response(trades: list[metrics.Trade], name: str) -> Response:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name)[:60] or "trades"
    return Response(content="﻿" + trades_csv(trades), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{safe}_{date.today().isoformat()}.csv"'})


# --------------------------------------------------------------------------- journal

class JournalIn(BaseModel):
    note: str | None = Field(default=None, max_length=MAX_NOTE_LENGTH)
    tags: list[str] = Field(default_factory=list)


def normalize_tags(tags: list[str]) -> list[str]:
    """Trimmed, single-spaced, at most 30 characters, case-insensitively unique, at most 10."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        tag = " ".join(str(raw or "").split())[:MAX_TAG_LENGTH].strip()
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            out.append(tag)
    if len(out) > MAX_TAGS:
        raise HTTPException(status_code=422, detail=f"At most {MAX_TAGS} tags per trade")
    return out


@router.get("/journal/tags")
async def list_journal_tags(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    """Tags the user already used (most used first), across their own accounts."""
    rows = (await db.execute(select(BrokerTradeJournal.tags).join(
        BrokerAccount, BrokerAccount.id == BrokerTradeJournal.broker_account_id).where(
        BrokerAccount.user_id == user_id_from(current_user)))).scalars().all()
    counts: Counter = Counter()
    casing: dict[str, str] = {}
    for tags in rows:
        for tag in tags or []:
            key = str(tag).lower()
            counts[key] += 1
            casing.setdefault(key, str(tag))
    return success_response([casing[k] for k, _ in counts.most_common(100)])


@router.put("/{broker_account_id}/trades/{trade_id}/journal")
async def save_trade_journal(broker_account_id: UUID, trade_id: str, payload: JournalIn,
                             db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    account = await get_broker_account_or_404(db, broker_account_id, current_user)
    external_id = await broker_sync.external_account_id(db, account)
    trade_id = trade_id.strip()[:100]
    exists = external_id and (await db.execute(select(BrokerClosedTrade.id).where(
        BrokerClosedTrade.broker_account_id == account.id, BrokerClosedTrade.external_account_id == external_id,
        or_(BrokerClosedTrade.position_id == trade_id, BrokerClosedTrade.external_trade_id == trade_id)).limit(1))).first()
    if not exists:
        raise HTTPException(status_code=404, detail="Trade not found")
    note = (payload.note or "").strip() or None
    tags = normalize_tags(payload.tags)
    key = (BrokerTradeJournal.broker_account_id == account.id, BrokerTradeJournal.external_account_id == external_id,
           BrokerTradeJournal.trade_id == trade_id)
    if note is None and not tags:
        await db.execute(delete(BrokerTradeJournal).where(*key))
    else:
        stmt = pg_insert(BrokerTradeJournal.__table__).values(
            broker_account_id=account.id, external_account_id=external_id, trade_id=trade_id, note=note, tags=tags)
        await db.execute(stmt.on_conflict_do_update(
            constraint="uq_broker_trade_journal_trade",
            set_={"note": stmt.excluded.note, "tags": stmt.excluded.tags, "updated_at": datetime.now(timezone.utc)}))
    await db.commit()
    return success_response({"trade_id": trade_id, "note": note, "tags": tags}, "Journal saved")


# --------------------------------------------------------------------------- combined view (all accounts)

def account_currency(account: BrokerAccount, funded_currency: str | None = None) -> str:
    fin = dump_one(BrokerAccountOut, account).get("financial") or {}
    value = fin.get("currency") or funded_currency
    if not value:
        meta = account.metadata_json if isinstance(account.metadata_json, dict) else {}
        last = account.last_connection_result if isinstance(account.last_connection_result, dict) else {}
        value = (meta.get("last_test") or {}).get("currency") if isinstance(meta.get("last_test"), dict) else None
        value = value or last.get("currency")
    return str(value or "UNKNOWN").upper()


async def _combined_accounts(db: AsyncSession, current_user: dict, account_ids: str | None):
    """The user's own TradeLocker and MT5 accounts (never other users', admins included)."""
    rows = (await db.execute(select(BrokerAccount).where(BrokerAccount.user_id == user_id_from(current_user))
                             .order_by(BrokerAccount.created_at))).scalars().all()
    rows = [r for r in rows if broker_sync.is_supported(r)]
    if account_ids:
        wanted = {x.strip() for x in account_ids.split(",") if x.strip()}
        rows = [r for r in rows if str(r.id) in wanted]
    funded = {str(s.broker_account_id): s.account_currency for s in (await db.execute(select(FundedBrokerAccountState).where(
        FundedBrokerAccountState.broker_account_id.in_([r.id for r in rows])))).scalars().all()} if rows else {}
    return [(r, account_currency(r, funded.get(str(r.id)))) for r in rows]


def pick_currency(currencies: list[str], requested: str | None) -> str | None:
    """Accounts are only added up within one currency (no invented exchange rates)."""
    if not currencies:
        return None
    if requested and requested.upper() in currencies:
        return requested.upper()
    counts = Counter(currencies)
    return sorted(counts, key=lambda c: (-counts[c], c != "USD", c))[0]


async def _combined_trades(db: AsyncSession, accounts) -> list[metrics.Trade]:
    trades: list[metrics.Trade] = []
    for account, _cur in accounts:
        _ext, rows = await _saved_trades(db, account)
        trades.extend(rows)
    return trades


@router.get("/combined/analytics")
async def get_combined_analytics(
    date_from: str | None = Query(None, alias="from"), date_to: str | None = Query(None, alias="to"),
    symbol: str | None = None, side: str | None = None, tag: str | None = None,
    currency: str | None = None, accounts: str | None = None,
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user),
):
    flt = _filter(date_from, date_to, symbol, side, tag)
    all_accounts = await _combined_accounts(db, current_user, None)
    currencies = sorted({c for _a, c in all_accounts})
    chosen = pick_currency([c for _a, c in all_accounts], currency)
    in_currency = [(a, c) for a, c in all_accounts if c == chosen]
    selected = in_currency
    if accounts:
        wanted = {x.strip() for x in accounts.split(",") if x.strip()}
        selected = [(a, c) for a, c in in_currency if str(a.id) in wanted] or in_currency

    per_account, trades = [], []
    balance_total = equity_total = Decimal("0")
    balance_known = equity_known = 0
    today_pnl, today_trades = Decimal("0"), 0
    last_synced: list[str] = []
    for account, cur in selected:
        _ext, rows = await _saved_trades(db, account)
        trades.extend(rows)
        block = _account_block(account)
        fin = block.get("financial") or {}
        balance, equity = metrics.dec(fin.get("balance")), metrics.dec(fin.get("equity"))
        if balance is not None:
            balance_total, balance_known = balance_total + balance, balance_known + 1
        if equity is not None:
            equity_total, equity_known = equity_total + equity, equity_known + 1
        today = metrics.today_pnl(rows, broker_sync.calendar_today(account))
        today_pnl, today_trades = today_pnl + (today["pnl"] or 0), today_trades + today["trades"]
        state = await broker_sync.get_state(db, account.id)
        sync_view = broker_sync.state_view(state)
        if sync_view.get("last_synced_at"):
            last_synced.append(sync_view["last_synced_at"])
        own = metrics.compute_statistics(metrics.filter_trades(rows, flt))["summary"]
        per_account.append({
            "id": str(account.id), "account_label": account.account_label, "provider": block["provider"],
            "status": account.status, "currency": cur, "balance": balance, "equity": equity,
            "net_pnl": own["net_pnl"], "total_trades": own["total_trades"], "win_rate": own["win_rate"],
            "profit_factor": own["profit_factor"], "max_drawdown": own["max_drawdown"],
            "last_synced_at": sync_view.get("last_synced_at"),
        })
    filtered = metrics.filter_trades(trades, flt)
    payload = {
        "account": {"id": "all", "account_label": "All accounts", "provider": "COMBINED", "status": "CONNECTED", "mode": "",
                    "financial": {"balance": balance_total if balance_known else None,
                                  "equity": equity_total if equity_known else None, "currency": chosen}},
        "supported": True,
        "currency": chosen, "currencies": currencies,
        "excluded_accounts": [{"id": str(a.id), "account_label": a.account_label, "currency": c}
                              for a, c in all_accounts if c != chosen],
        "accounts": per_account,
        "accounts_in_currency": [{"id": str(a.id), "account_label": a.account_label} for a, _c in in_currency],
        "filters": _filters_block(flt),
        "today": {"date": None, "pnl": metrics.money(today_pnl), "trades": today_trades, "basis": "PER_ACCOUNT"},
        "symbols": sorted({t.symbol for t in trades if t.symbol}),
        "tags": sorted({tag for t in trades for tag in t.tags}, key=str.lower),
        "has_trades": bool(trades),
        "statistics": metrics.compute_statistics(filtered),
        "last_synced_at": max(last_synced) if last_synced else None,
        "funded": None,
    }
    return success_response(jsonable_encoder(payload))


async def _combined_selection(db, current_user, currency, accounts):
    all_accounts = await _combined_accounts(db, current_user, None)
    chosen = pick_currency([c for _a, c in all_accounts], currency)
    selected = [(a, c) for a, c in all_accounts if c == chosen]
    if accounts:
        wanted = {x.strip() for x in accounts.split(",") if x.strip()}
        selected = [(a, c) for a, c in selected if str(a.id) in wanted] or selected
    return selected


@router.get("/combined/trades")
async def list_combined_trades(
    date_from: str | None = Query(None, alias="from"), date_to: str | None = Query(None, alias="to"),
    symbol: str | None = None, side: str | None = None, tag: str | None = None,
    currency: str | None = None, accounts: str | None = None,
    page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user),
):
    flt = _filter(date_from, date_to, symbol, side, tag)
    trades = await _combined_trades(db, await _combined_selection(db, current_user, currency, accounts))
    return success_response(jsonable_encoder(_page(metrics.filter_trades(trades, flt), page, page_size)))


@router.get("/combined/trades/export")
async def export_combined_trades(
    date_from: str | None = Query(None, alias="from"), date_to: str | None = Query(None, alias="to"),
    symbol: str | None = None, side: str | None = None, tag: str | None = None,
    currency: str | None = None, accounts: str | None = None,
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user),
):
    flt = _filter(date_from, date_to, symbol, side, tag)
    trades = await _combined_trades(db, await _combined_selection(db, current_user, currency, accounts))
    return _csv_response(metrics.filter_trades(trades, flt), "all_accounts_trades")


# --------------------------------------------------------------------------- one account

@router.get("/{broker_account_id}/analytics")
async def get_account_analytics(
    broker_account_id: UUID,
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    symbol: str | None = None,
    side: str | None = None,
    tag: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    account = await get_broker_account_or_404(db, broker_account_id, current_user)
    flt = _filter(date_from, date_to, symbol, side, tag)
    supported = broker_sync.is_supported(account)
    state = await broker_sync.get_state(db, account.id)
    payload: dict = {
        "account": _account_block(account),
        "supported": supported,
        "sync": broker_sync.state_view(state),
        "funded": await _funded_view(db, account),
        "filters": _filters_block(flt),
    }
    if not supported:
        payload["message"] = "Detailed statistics are not available for this broker yet"
        return success_response(jsonable_encoder(payload))
    _external_id, trades = await _saved_trades(db, account)
    filtered = metrics.filter_trades(trades, flt)
    payload.update({
        "today": {**metrics.today_pnl(trades, broker_sync.calendar_today(account)),
                  "basis": "ACCOUNT_TIMEZONE" if broker_sync.provider_of(account) == "TRADELOCKER" else "UTC_DATE"},
        "symbols": sorted({t.symbol for t in trades if t.symbol}),
        "tags": sorted({tag for t in trades for tag in t.tags}, key=str.lower),
        "has_trades": bool(trades),
        "statistics": metrics.compute_statistics(filtered),
        "open_positions": {
            "rows": (state.open_positions if state is not None and isinstance(state.open_positions, list) else []),
            "as_of": state.open_positions_at.isoformat() if state is not None and state.open_positions_at else None,
        },
        "history": {
            "from": state.history_from.isoformat() if state is not None and state.history_from else None,
            "complete": bool(state.history_complete) if state is not None else True,
            "time_basis": "BROKER_SERVER_TIME" if broker_sync.provider_of(account) == "MT5" else "UTC",
        },
    })
    return success_response(jsonable_encoder(payload))


@router.get("/{broker_account_id}/trades")
async def list_account_trades(
    broker_account_id: UUID,
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    symbol: str | None = None,
    side: str | None = None,
    tag: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    account = await get_broker_account_or_404(db, broker_account_id, current_user)
    flt = _filter(date_from, date_to, symbol, side, tag)
    if not broker_sync.is_supported(account):
        return success_response({"rows": [], "total": 0, "page": page, "page_size": page_size})
    _external_id, trades = await _saved_trades(db, account)
    return success_response(jsonable_encoder(_page(metrics.filter_trades(trades, flt), page, page_size)))


@router.get("/{broker_account_id}/trades/export")
async def export_account_trades(
    broker_account_id: UUID,
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    symbol: str | None = None,
    side: str | None = None,
    tag: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    account = await get_broker_account_or_404(db, broker_account_id, current_user)
    flt = _filter(date_from, date_to, symbol, side, tag)
    trades = (await _saved_trades(db, account))[1] if broker_sync.is_supported(account) else []
    return _csv_response(metrics.filter_trades(trades, flt), f"{account.account_label}_trades")


# --------------------------------------------------------------------------- sync dispatch

_WORKER_CHECK: dict[str, float | bool] = {"at": 0.0, "ok": False}
_LOCAL_TASKS: set[asyncio.Task] = set()


def _main_worker_available() -> bool:
    """True when a Celery worker consumes the default 'celery' queue (the main celery_worker).

    Live workers of the same Celery app answer pings too but consume only their own queues, so a plain
    ping is not enough. Cached for a minute.
    """
    now = time.monotonic()
    if now - float(_WORKER_CHECK["at"]) < 60:
        return bool(_WORKER_CHECK["ok"])
    ok = False
    try:
        from ...celery_app import celery_app
        inspector = celery_app.control.inspect(timeout=1.0)
        queues = inspector.active_queues() if inspector is not None else None
        ok = any(q.get("name") == "celery" for rows in (queues or {}).values() for q in (rows or []))
    except Exception:
        ok = False
    _WORKER_CHECK.update(at=now, ok=ok)
    return ok


def _dispatch(account_id: UUID) -> str:
    """Send the sync to the main Celery worker; without one, run it in this API process (same limits)."""
    if _main_worker_available():
        from ...tasks import broker_trade_sync_task
        broker_trade_sync_task.apply_async(args=[str(account_id), broker_sync.MANUAL], queue="celery")
        return "CELERY"
    from ...db.session import async_session
    task = asyncio.get_running_loop().create_task(broker_sync.sync_account(async_session, account_id, broker_sync.MANUAL))
    _LOCAL_TASKS.add(task)
    task.add_done_callback(_LOCAL_TASKS.discard)
    return "API_PROCESS"


@router.get("/{broker_account_id}/trades/sync")
async def get_trade_sync_status(broker_account_id: UUID, db: AsyncSession = Depends(get_db),
                                current_user: dict = Depends(get_current_user)):
    account = await get_broker_account_or_404(db, broker_account_id, current_user)
    return success_response(broker_sync.state_view(await broker_sync.get_state(db, account.id)))


@router.post("/{broker_account_id}/trades/sync", status_code=status.HTTP_202_ACCEPTED)
async def start_trade_sync(broker_account_id: UUID, db: AsyncSession = Depends(get_db),
                           current_user: dict = Depends(get_current_user)):
    account = await get_broker_account_or_404(db, broker_account_id, current_user)
    outcome, view = await broker_sync.request_manual_sync(db, account)
    if outcome == "UNSUPPORTED":
        raise HTTPException(status_code=400, detail="Detailed statistics are not available for this broker yet")
    if outcome == "COOLDOWN":
        return JSONResponse(status_code=429, headers={"Retry-After": str(view["cooldown_seconds"])},
                            content={"success": False, "detail": f"Sync is available again in {view['cooldown_seconds']} seconds",
                                     "data": jsonable_encoder(view)})
    if outcome == "QUEUED":
        try:
            view["runner"] = _dispatch(account.id)
        except Exception as exc:
            logger.warning("BROKER_TRADE_SYNC dispatch failed account_suffix=%s error_type=%s", str(account.id)[-4:], type(exc).__name__)
            state = await broker_sync.ensure_state(db, account.id, lock=True)
            state.status, state.last_error, state.finished_at = "FAILED", "Could not start the sync; try again", datetime.now(timezone.utc)
            await db.commit()
            raise HTTPException(status_code=503, detail="Could not start the sync; try again") from exc
    return success_response(jsonable_encoder(view), "Sync started" if outcome == "QUEUED" else "Sync already running")

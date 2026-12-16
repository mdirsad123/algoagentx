"""Broker trade sync: the only code of the account overview that talks to a broker.

It runs in exactly two cases: the Sync button of one account (MANUAL) and the daily job (DAILY). It
reads closed trades, balance/equity and open positions, and saves them; the overview page then reads
only the database. Limits (section 6.3 of broker-upgrade-plan.md):

1. one broker sync at a time on the whole server (Redis lock; others wait in line);
2. after a sync the account's Sync button is disabled for a few minutes;
3. the daily job runs the accounts one after another with a pause between them;
4. orders go first: TradeLocker background reads already yield to order requests, and a deferred read
   is retried a few times here;
5. a TradeLocker rate limit stops that sync and keeps the old data;
6. only a complete, valid read is saved (one transaction), never half a read;
7. read-only: nothing here places, changes or closes an order.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ...core.config import settings
from ...db.models import BrokerAccount, BrokerClosedTrade, BrokerTradeSyncState, LivePosition, MT5Agent

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS = ("TRADELOCKER", "MT5")
MANUAL, DAILY = "MANUAL", "DAILY"
ACTIVE_STATUSES = ("QUEUED", "RUNNING")
# A QUEUED/RUNNING state older than this belongs to a crashed worker and no longer blocks the button.
STATE_LEASE = timedelta(minutes=20)
OVERLAP = timedelta(days=2)
# Bump when the saved-row mapping changes: the next sync re-reads the full history once so older rows
# get the new fields (rows are upserted, so nothing is duplicated).
NORMALIZER_VERSION = 2
MT5_CHUNK = timedelta(days=90)
MT5_MAX_HISTORY = timedelta(days=365)
GLOBAL_LOCK_KEY = "broker_trade_sync:global_lock"
GLOBAL_LOCK_TTL_SECONDS = 900
GLOBAL_LOCK_WAIT_SECONDS = 900
DEFERRED_RETRIES = 3
DEFERRED_WAIT_SECONDS = 5.0
FUNDED_READY_WAIT = timedelta(minutes=15)


class SyncError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def provider_of(account: BrokerAccount) -> str:
    return str(account.broker_code or account.broker_name or "").upper()


def is_supported(account: BrokerAccount) -> bool:
    return provider_of(account) in SUPPORTED_PROVIDERS


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return parsed if parsed.is_finite() else None


def _first(row: dict, *names: str) -> Any:
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            return value
    return None


def _side_of(value: Any) -> str | None:
    text = str(value or "").strip().upper()
    if text in {"BUY", "LONG", "0"}:
        return "LONG"
    if text in {"SELL", "SHORT", "1"}:
        return "SHORT"
    return None


def safe_message(exc: BaseException) -> str:
    """Short, user-safe error text (no URLs, tokens or response bodies)."""
    text = " ".join(str(exc).split())
    for marker in ("http://", "https://", "Bearer ", "token="):
        if marker in text:
            text = text.split(marker)[0].rstrip(" :(") + " (details hidden)"
    return (text or type(exc).__name__)[:300]


def is_rate_limited(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in ("429", "rate limit", "cooldown", "allowance"))


def is_deferred(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "deferred" in text or "pacing exceeds" in text


# --------------------------------------------------------------------------- calendar day per provider

def tradelocker_zone(account: BrokerAccount) -> ZoneInfo | timezone:
    """TradeLocker calendar day: the account's trading_day_timezone setting, else the platform default (UTC)."""
    meta = account.metadata_json if isinstance(account.metadata_json, dict) else {}
    name = str(meta.get("trading_day_timezone") or getattr(settings, "live_trading_day_timezone", "UTC") or "UTC")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def calendar_today(account: BrokerAccount, now: datetime | None = None) -> date:
    """'Today' on the account calendar. MT5 server offset is unknown here, so MT5 uses the UTC date."""
    now = now or datetime.now(timezone.utc)
    if provider_of(account) == "TRADELOCKER":
        return now.astimezone(tradelocker_zone(account)).date()
    return now.astimezone(timezone.utc).date()


# --------------------------------------------------------------------------- external account identity

def tradelocker_external_id(account: BrokerAccount) -> str | None:
    meta = account.metadata_json if isinstance(account.metadata_json, dict) else {}
    value = str(meta.get("tradelocker_account_id") or "").strip()
    return value or None


async def mt5_external_id(db, account: BrokerAccount) -> str | None:
    agent = (await db.execute(
        select(MT5Agent).where(MT5Agent.broker_account_id == account.id)
        .order_by(MT5Agent.last_heartbeat_at.desc().nullslast(), MT5Agent.created_at.desc())
    )).scalars().first()
    value = str(getattr(agent, "mt5_account_login", None) or account.login_id or "").strip()
    return value or None


async def external_account_id(db, account: BrokerAccount) -> str | None:
    """TradeLocker account id or MT5 login (database only, never the broker)."""
    if provider_of(account) == "TRADELOCKER":
        return tradelocker_external_id(account)
    if provider_of(account) == "MT5":
        return await mt5_external_id(db, account)
    return None


# --------------------------------------------------------------------------- normalizers (pure)

def _ms_to_dt(value: Any) -> datetime | None:
    try:
        ms = int(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc) if ms > 0 else None


def normalize_tradelocker_rows(rows: list[dict], *, zone, instruments: dict[str, str] | None = None,
                               positions: dict[str, dict] | None = None) -> list[dict]:
    """TradeLocker close-trades-history rows -> saved rows. Raises SyncError on an invalid row.

    Verified fields: closeTradeId, positionId, openMilliseconds, closeMilliseconds, profit, commission,
    swap, netProfit (= profit + commission + swap). Symbol, side, quantity and prices are read when the
    broker sends them; otherwise symbol/side come from our own live positions (bot trades) or stay empty.
    """
    instruments = instruments or {}
    positions = positions or {}
    out: dict[str, dict] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not row.get("closeTradeId"):
            raise SyncError("INVALID_DATA", f"closed trade row {index} has no closeTradeId")
        trade_id = str(row["closeTradeId"]).strip()
        closed_at = _ms_to_dt(row.get("closeMilliseconds"))
        profit, commission, swap, net = (_dec(row.get("profit")), _dec(row.get("commission") or "0"),
                                         _dec(row.get("swap") or "0"), _dec(row.get("netProfit")))
        if closed_at is None or None in (profit, commission, swap, net):
            raise SyncError("INVALID_DATA", f"closed trade {trade_id} has unparseable values")
        if profit + commission + swap != net:
            raise SyncError("INVALID_DATA", f"closed trade {trade_id}: netProfit != profit + commission + swap")
        position_id = str(row.get("positionId") or "").strip() or None
        own = positions.get(position_id or "") or {}
        instrument_id = str(row.get("tradableInstrumentId") or "").strip()
        symbol = (_first(row, "symbol", "instrument", "instrumentName", "tradableInstrumentName")
                  or instruments.get(instrument_id) or own.get("symbol"))
        side = own.get("side") or _side_of(_first(row, "positionSide", "side"))
        item = {
            "external_trade_id": trade_id, "position_id": position_id, "deal_kind": "CLOSE",
            "symbol": str(symbol)[:100] if symbol else None, "side": side,
            # Verified (2026-12-15) close-trades-history fields: closeAmount, averageOpenPrice, closePrice,
            # instrument, positionSide. The other names are fallbacks.
            "quantity": _dec(_first(row, "closeAmount", "qty", "quantity", "closeQty", "closedQty", "amount")),
            "open_price": _dec(_first(row, "averageOpenPrice", "openPrice", "avgOpenPrice", "entryPrice")),
            "close_price": _dec(_first(row, "closePrice", "avgClosePrice", "exitPrice")),
            "opened_at": _ms_to_dt(row.get("openMilliseconds")), "closed_at": closed_at,
            "trade_date": closed_at.astimezone(zone).date(),
            "gross_pnl": profit, "commission": commission, "swap": swap, "net_pnl": net,
        }
        previous = out.get(trade_id)
        if previous is not None and previous != item:
            raise SyncError("INVALID_DATA", f"duplicate closeTradeId {trade_id} with different values")
        out[trade_id] = item
    return list(out.values())


MT5_DEAL_IN, MT5_DEAL_OUT, MT5_DEAL_INOUT, MT5_DEAL_OUT_BY = 0, 1, 2, 3
MT5_DEAL_BUY, MT5_DEAL_SELL = 0, 1


def normalize_mt5_deals(deals: list[dict]) -> list[dict]:
    """MT5 deals -> saved rows, one per deal; grouped by position_id into trades later.

    Deal times are broker server time (MT5 reports them as server wall-clock seconds); they are kept as
    is, so the calendar day is the broker server date. Entry deals (IN) carry commission only and count
    once their position closes; exit deals (OUT / INOUT / OUT_BY) carry the profit.
    """
    out: dict[str, dict] = {}
    for deal in deals:
        if not isinstance(deal, dict):
            continue
        ticket = str(deal.get("ticket") or "").strip()
        position_id = str(deal.get("position_id") or "").strip()
        if not ticket or not position_id or position_id == "0" or not deal.get("symbol"):
            continue  # balance, credit and other non-trade rows
        try:
            entry, kind = int(deal.get("entry")), int(deal.get("type"))
        except (TypeError, ValueError):
            raise SyncError("INVALID_DATA", f"MT5 deal {ticket} has no entry/type") from None
        if kind not in (MT5_DEAL_BUY, MT5_DEAL_SELL):
            continue
        ms = int(deal.get("time_msc") or 0) or int(deal.get("time") or 0) * 1000
        at = _ms_to_dt(ms)
        if at is None:
            raise SyncError("INVALID_DATA", f"MT5 deal {ticket} has no time")
        is_open = entry == MT5_DEAL_IN
        # Position side: an entry BUY opens a long; an exit SELL closes a long.
        long_position = (kind == MT5_DEAL_BUY) if is_open else (kind == MT5_DEAL_SELL)
        profit = _dec(deal.get("profit")) or Decimal("0")
        commission = (_dec(deal.get("commission")) or Decimal("0")) + (_dec(deal.get("fee")) or Decimal("0"))
        swap = _dec(deal.get("swap")) or Decimal("0")
        price = _dec(deal.get("price"))
        out[ticket] = {
            "external_trade_id": ticket, "position_id": position_id, "deal_kind": "OPEN" if is_open else "CLOSE",
            "symbol": str(deal["symbol"])[:100], "side": "LONG" if long_position else "SHORT",
            "quantity": _dec(deal.get("volume")),
            "open_price": price if is_open else None, "close_price": None if is_open else price,
            "opened_at": at if is_open else None, "closed_at": at, "trade_date": at.date(),
            "gross_pnl": profit, "commission": commission, "swap": swap, "net_pnl": profit + commission + swap,
        }
    return list(out.values())


def normalize_open_positions(provider: str, rows: list[dict], instruments: dict[str, str] | None = None) -> list[dict]:
    instruments = instruments or {}
    result = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if provider == "TRADELOCKER":
            instrument_id = str(row.get("tradableInstrumentId") or "")
            opened = _ms_to_dt(row.get("openDate"))
            result.append({
                "id": str(row.get("id") or ""), "symbol": row.get("symbol") or instruments.get(instrument_id) or (f"#{instrument_id}" if instrument_id else None),
                "side": _side_of(row.get("side")), "quantity": str(_dec(row.get("qty")) or "") or None,
                "open_price": str(_dec(row.get("avgPrice")) or "") or None,
                "opened_at": opened.isoformat() if opened else None,
                "unrealized_pnl": str(_dec(row.get("unrealizedPl")) or "") or None,
            })
        else:
            opened = row.get("time") or row.get("time_open")
            try:
                opened_text = datetime.fromtimestamp(int(opened), tz=timezone.utc).isoformat() if opened else None
            except (TypeError, ValueError, OverflowError):
                opened_text = None
            result.append({
                "id": str(row.get("ticket") or row.get("position_id") or row.get("id") or ""),
                "symbol": row.get("symbol"), "side": _side_of(row.get("type") if row.get("type") is not None else row.get("side")),
                "quantity": str(row.get("volume") or row.get("qty") or "") or None,
                "open_price": str(row.get("price_open") or row.get("price") or "") or None,
                "opened_at": opened_text, "unrealized_pnl": str(row.get("profit") or "") if row.get("profit") is not None else None,
            })
    return result


# --------------------------------------------------------------------------- broker reads

@dataclass
class FetchResult:
    rows: list[dict]
    complete: bool
    full: bool
    window_from: datetime | None
    open_positions: list[dict]
    account_info: dict | None = None
    details: dict = field(default_factory=dict)


async def _with_order_priority(call: Callable[[], Awaitable[Any]]) -> Any:
    """Orders go first: a TradeLocker read deferred for an order is retried after a short wait."""
    for attempt in range(DEFERRED_RETRIES + 1):
        try:
            return await call()
        except Exception as exc:
            if not is_deferred(exc) or attempt == DEFERRED_RETRIES or is_rate_limited(exc):
                raise
            await asyncio.sleep(DEFERRED_WAIT_SECONDS * (attempt + 1))


async def _tradelocker_cached_instruments(adapter) -> dict[str, str]:
    """Instrument names from the cache live trading already keeps; never an extra broker request."""
    import json
    from ...core.redis_manager import redis_manager
    try:
        key = getattr(adapter, "_session_key", None)
        client = redis_manager.client
        raw = await client.get(f"tradelocker:metadata:{key}:instruments") if client is not None and key else None
        data = json.loads(raw) if raw else []
    except Exception:
        return {}
    return {str(i.get("tradableInstrumentId")): str(i.get("name") or i.get("symbol") or "")
            for i in data if isinstance(i, dict) and i.get("tradableInstrumentId") is not None}


async def _own_positions(db, account: BrokerAccount) -> dict[str, dict]:
    """Symbol/side of bot positions on this account, by broker position id (database only)."""
    rows = (await db.execute(select(LivePosition.broker_position_id, LivePosition.symbol, LivePosition.side)
                             .where(LivePosition.broker_account_id == account.id,
                                    LivePosition.broker_position_id.is_not(None)))).all()
    return {str(pid): {"symbol": symbol, "side": _side_of(side)} for pid, symbol, side in rows}


async def fetch_tradelocker(db, account: BrokerAccount, since: datetime | None) -> FetchResult:
    from ..brokers.tradelocker import TradeLockerAdapter
    adapter = TradeLockerAdapter(account)
    info = await _with_order_priority(adapter.get_account_info)
    raw_positions = await _with_order_priority(adapter.get_open_positions_raw)
    since_ms = int(since.timestamp() * 1000) if since else None
    history = await _with_order_priority(lambda: adapter.get_closed_trades_history(since_ms=since_ms))
    rows = history.get("rows") or []
    instruments = await _tradelocker_cached_instruments(adapter)
    saved = normalize_tradelocker_rows(rows, zone=tradelocker_zone(account), instruments=instruments,
                                       positions=await _own_positions(db, account))
    sample_keys = sorted(str(k) for k in rows[0].keys())[:40] if rows and isinstance(rows[0], dict) else []
    return FetchResult(
        rows=saved, complete=bool(history.get("complete")), full=since is None, window_from=since,
        open_positions=normalize_open_positions("TRADELOCKER", raw_positions, instruments), account_info=info,
        details={"pages": history.get("pages"), "rows_read": len(rows), "broker_row_fields": sample_keys},
    )


async def fetch_mt5(db, account: BrokerAccount, since: datetime | None, now: datetime | None = None) -> FetchResult:
    """MT5 deals in 90-day parts (up to 12 months), so one big command never delays an order."""
    from ..brokers.mt5_agent import MT5AgentAdapter
    adapter = MT5AgentAdapter(account, db)
    now = now or datetime.now(timezone.utc)
    until = now + timedelta(days=1)  # server time is usually ahead of UTC: never miss the newest deals
    start = since or (now - MT5_MAX_HISTORY)
    deals: list[dict] = []
    chunk_end, parts = until, 0
    while chunk_end > start:
        chunk_start = max(start, chunk_end - MT5_CHUNK)
        result = await adapter.get_deals_pnl(since=chunk_start, until=chunk_end)
        if not result.get("success", True):
            raise SyncError("BROKER_ERROR", "MT5 agent could not read the deal history")
        deals.extend(d for d in (result.get("deals") or []) if isinstance(d, dict))
        chunk_end, parts = chunk_start, parts + 1
        if chunk_end > start:
            await asyncio.sleep(1.0)  # let queued agent commands (orders) run between parts
    positions: list[dict] = []
    try:
        positions = await adapter.get_positions()  # agent heartbeat snapshot; no broker command
    except Exception:
        positions = []
    return FetchResult(
        rows=normalize_mt5_deals(deals), complete=True, full=since is None, window_from=start,
        open_positions=normalize_open_positions("MT5", positions), account_info=None,
        details={"parts": parts, "deals_read": len(deals), "time_basis": "BROKER_SERVER_TIME"},
    )


# --------------------------------------------------------------------------- state helpers

async def get_state(db, account_id, *, lock: bool = False) -> BrokerTradeSyncState | None:
    stmt = select(BrokerTradeSyncState).where(BrokerTradeSyncState.broker_account_id == account_id)
    if lock:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def ensure_state(db, account_id, *, lock: bool = False) -> BrokerTradeSyncState:
    await db.execute(pg_insert(BrokerTradeSyncState.__table__).values(broker_account_id=account_id)
                     .on_conflict_do_nothing(index_elements=["broker_account_id"]))
    return await get_state(db, account_id, lock=lock)


def state_is_active(state: BrokerTradeSyncState | None, now: datetime | None = None) -> bool:
    if state is None or state.status not in ACTIVE_STATUSES:
        return False
    now = now or datetime.now(timezone.utc)
    since = _aware(state.started_at if state.status == "RUNNING" else state.queued_at) or now
    return now - since < STATE_LEASE


def cooldown_remaining(state: BrokerTradeSyncState | None, now: datetime | None = None) -> int:
    if state is None or state.finished_at is None:
        return 0
    now = now or datetime.now(timezone.utc)
    seconds = int(getattr(settings, "broker_trade_sync_cooldown_seconds", 300) or 0)
    left = seconds - (now - _aware(state.finished_at)).total_seconds()
    return max(0, int(left + 0.999))


def state_view(state: BrokerTradeSyncState | None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    if state is None:
        return {"status": "NEVER", "active": False, "last_synced_at": None, "last_trigger": None, "last_error": None,
                "error_code": None, "history_from": None, "history_complete": True, "cooldown_seconds": 0,
                "finished_at": None, "started_at": None, "queued_at": None}
    details = state.details if isinstance(state.details, dict) else {}
    iso = lambda v: _aware(v).isoformat() if v else None  # noqa: E731
    active = state_is_active(state, now)
    return {
        "status": state.status if (active or state.status not in ACTIVE_STATUSES) else "FAILED",
        "active": active, "last_synced_at": iso(state.last_synced_at), "last_trigger": state.last_trigger,
        "last_error": state.last_error if (active or state.status not in ACTIVE_STATUSES) else (state.last_error or "The last sync did not finish"),
        "error_code": details.get("error_code"), "history_from": iso(state.history_from),
        "history_complete": bool(state.history_complete), "cooldown_seconds": 0 if active else cooldown_remaining(state, now),
        "finished_at": iso(state.finished_at), "started_at": iso(state.started_at), "queued_at": iso(state.queued_at),
        "external_account_id": state.external_account_id,
    }


# --------------------------------------------------------------------------- global one-at-a-time lock

_RELEASE_LUA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


async def acquire_global_lock(redis, *, wait_seconds: float = GLOBAL_LOCK_WAIT_SECONDS) -> str:
    """Wait in line until no other broker sync runs on the server. Returns the lock token."""
    if redis is None:
        raise SyncError("UNAVAILABLE", "Sync coordinator (Redis) is unavailable; try again later")
    token = secrets.token_hex(12)
    deadline = time.monotonic() + wait_seconds
    while True:
        if await redis.set(GLOBAL_LOCK_KEY, token, nx=True, ex=GLOBAL_LOCK_TTL_SECONDS):
            return token
        if time.monotonic() >= deadline:
            raise SyncError("BUSY", "Another broker sync is still running; try again in a few minutes")
        await asyncio.sleep(2.0)


async def release_global_lock(redis, token: str | None) -> None:
    if redis is None or not token:
        return
    try:
        await redis.eval(_RELEASE_LUA, 1, GLOBAL_LOCK_KEY, token)
    except Exception:
        logger.warning("BROKER_TRADE_SYNC lock release failed; it expires on its own")


# --------------------------------------------------------------------------- request (button)

async def request_manual_sync(db, account: BrokerAccount, now: datetime | None = None) -> tuple[str, dict]:
    """Mark one account QUEUED for a Sync-button run. Returns (outcome, state view).

    outcome: QUEUED (dispatch it), ALREADY_RUNNING, COOLDOWN, UNSUPPORTED.
    """
    now = now or datetime.now(timezone.utc)
    if not is_supported(account):
        return "UNSUPPORTED", state_view(await get_state(db, account.id), now)
    state = await ensure_state(db, account.id, lock=True)
    if state_is_active(state, now):
        await db.commit()
        return "ALREADY_RUNNING", state_view(state, now)
    if cooldown_remaining(state, now):
        await db.commit()
        return "COOLDOWN", state_view(state, now)
    state.status, state.queued_at, state.last_trigger = "QUEUED", now, MANUAL
    await db.commit()
    return "QUEUED", state_view(state, now)


# --------------------------------------------------------------------------- run one account

async def _save(db, account: BrokerAccount, external_id: str, result: FetchResult, state: BrokerTradeSyncState,
                trigger: str, now: datetime) -> int:
    """Save one complete read in a single transaction (caller commits)."""
    saved = 0
    columns = ("position_id", "deal_kind", "symbol", "side", "quantity", "open_price", "close_price", "opened_at",
               "closed_at", "trade_date", "gross_pnl", "commission", "swap", "net_pnl")
    for start in range(0, len(result.rows), 500):
        batch = [{"broker_account_id": account.id, "external_account_id": external_id, **row}
                 for row in result.rows[start:start + 500]]
        stmt = pg_insert(BrokerClosedTrade.__table__).values(batch)
        table = BrokerClosedTrade.__table__
        stmt = stmt.on_conflict_do_update(
            constraint="uq_broker_closed_trades_account_trade",
            set_={**{c: getattr(stmt.excluded, c) for c in columns if c not in ("symbol", "side")},
                  # keep a symbol/side we already know when a later read lacks it
                  "symbol": func.coalesce(stmt.excluded.symbol, table.c.symbol),
                  "side": func.coalesce(stmt.excluded.side, table.c.side),
                  "updated_at": now},
        )
        await db.execute(stmt)
        saved += len(batch)
    first_close = min((r["closed_at"] for r in result.rows), default=None)
    if result.full or state.external_account_id != external_id:
        # TradeLocker: the full report starts at the oldest close it returned. MT5: the 12-month window.
        state.history_from = first_close if provider_of(account) == "TRADELOCKER" else (result.window_from or first_close)
        state.history_complete = result.complete
    elif not result.complete:
        state.history_complete = False
    state.external_account_id = external_id
    state.open_positions = result.open_positions
    state.open_positions_at = now
    state.status, state.last_synced_at, state.finished_at = "SUCCESS", now, now
    state.last_trigger, state.last_error = trigger, None
    state.details = {**result.details, "saved_rows": saved, "full": result.full, "complete": result.complete,
                     "error_code": None, "normalizer_version": NORMALIZER_VERSION}
    return saved


async def _mark_failed(session_factory, account_id, trigger: str, code: str, message: str, *, status: str = "FAILED") -> None:
    async with session_factory() as db:
        state = await ensure_state(db, account_id, lock=True)
        now = datetime.now(timezone.utc)
        state.status, state.finished_at, state.last_trigger = status, now, trigger
        state.last_error = message[:500]
        state.details = {**(state.details if isinstance(state.details, dict) else {}), "error_code": code}
        await db.commit()


async def sync_account(session_factory, broker_account_id, trigger: str = MANUAL, *, redis=None,
                       lock_wait_seconds: float = GLOBAL_LOCK_WAIT_SECONDS) -> dict:
    """Run one account's sync end to end. Never raises: the outcome is saved in broker_trade_sync_state."""
    if redis is None:
        from ...core.redis_manager import redis_manager
        redis = redis_manager.client
    token = None
    started = time.monotonic()
    try:
        token = await acquire_global_lock(redis, wait_seconds=lock_wait_seconds)
        async with session_factory() as db:
            account = await db.get(BrokerAccount, broker_account_id)
            if account is None:
                return {"status": "NOT_FOUND"}
            if not is_supported(account):
                raise SyncError("UNSUPPORTED", "Detailed statistics are not available for this broker yet")
            state = await ensure_state(db, account.id, lock=True)
            now = datetime.now(timezone.utc)
            state.status, state.started_at, state.last_trigger = "RUNNING", now, trigger
            if state.queued_at is None:
                state.queued_at = now
            await db.commit()

            external_id = await external_account_id(db, account)
            if not external_id:
                raise SyncError("NOT_CONFIGURED", "Broker account id/login is not known yet; run Test first")
            saved_version = int((state.details or {}).get("normalizer_version") or 1) if isinstance(state.details, dict) else 1
            incremental = (state.last_synced_at is not None and state.external_account_id == external_id
                           and saved_version >= NORMALIZER_VERSION)
            since = (_aware(state.last_synced_at) - OVERLAP) if incremental else None
            provider = provider_of(account)
            if provider == "TRADELOCKER":
                result = await fetch_tradelocker(db, account, since)
            else:
                result = await fetch_mt5(db, account, since)

            now = datetime.now(timezone.utc)
            state = await ensure_state(db, account.id, lock=True)
            saved = await _save(db, account, external_id, result, state, trigger, now)
            if result.account_info is not None:
                from ..live.account_snapshot_service import publish_verified_observation
                observation = await publish_verified_observation(db, broker_account_id=account.id, info=result.account_info,
                                                                 provider=provider, source="BROKER_TRADE_SYNC", now=now)
                state.details = {**state.details, "balance_outcome": observation.get("outcome")}
            await db.commit()
            logger.info("BROKER_TRADE_SYNC account_suffix=%s provider=%s trigger=%s outcome=SUCCESS rows=%s full=%s complete=%s seconds=%.1f",
                        str(broker_account_id)[-4:], provider, trigger, saved, result.full, result.complete,
                        time.monotonic() - started)
            return {"status": "SUCCESS", "saved_rows": saved, "complete": result.complete}
    except SyncError as exc:
        code, message = exc.code, safe_message(exc)
    except Exception as exc:  # broker / agent / database failure: keep the old data
        from ..brokers.mt5_agent import FRIENDLY_DISCONNECTED
        if is_rate_limited(exc):
            code, message = "RATE_LIMITED", "The broker rate limit was reached; previous data kept. Try again later."
        elif FRIENDLY_DISCONNECTED in str(exc) or ("MT5" in str(exc) and "timed out" in str(exc).lower()):
            code, message = "AGENT_OFFLINE", "MT5 agent offline; previous data kept."
        else:
            code, message = "BROKER_ERROR", safe_message(exc)
        logger.warning("BROKER_TRADE_SYNC account_suffix=%s trigger=%s outcome=FAILED code=%s error_type=%s",
                       str(broker_account_id)[-4:], trigger, code, type(exc).__name__)
    finally:
        await release_global_lock(redis, token)
    try:
        await _mark_failed(session_factory, broker_account_id, trigger, code, message)
    except Exception:
        logger.exception("BROKER_TRADE_SYNC could not record failure for account_suffix=%s", str(broker_account_id)[-4:])
    return {"status": "FAILED", "error_code": code, "error": message}


# --------------------------------------------------------------------------- daily job

async def funded_rule_day_ready(db, account: BrokerAccount, now: datetime | None = None) -> bool | None:
    """None: not a funded account. True once the live system recorded the current rule day's baseline."""
    from ...db.models import FundedBrokerAccountState
    from ..live.funded_daily_capacity import rule_day_of
    st = (await db.execute(select(FundedBrokerAccountState).where(
        FundedBrokerAccountState.broker_account_id == account.id))).scalar_one_or_none()
    if st is None or str(st.status or "").upper() not in {"ACTIVE"}:
        return None
    try:
        current = rule_day_of(now or datetime.now(timezone.utc), st.rule_timezone, st.daily_reset_time)
    except ValueError:
        return None
    return st.daily_rule_date == current


async def daily_targets(db) -> list[tuple[Any, str]]:
    rows = (await db.execute(select(BrokerAccount).where(BrokerAccount.status == "CONNECTED")
                             .order_by(BrokerAccount.created_at))).scalars().all()
    return [(row.id, provider_of(row)) for row in rows if is_supported(row)]


async def run_daily_sync(session_factory, *, redis=None, sleep=asyncio.sleep, clock=None) -> dict:
    """Sync every connected TradeLocker and MT5 account, one after another.

    A funded account is synced only after its new rule day is recorded by the live system; until then it
    moves to the end of the line, and it is skipped for the day after 15 minutes. A rate limit or any
    other failure moves on to the next account without retrying.
    """
    if not getattr(settings, "broker_daily_sync_enabled", False):
        return {"status": "DISABLED"}
    clock = clock or (lambda: datetime.now(timezone.utc))
    started = clock()
    async with session_factory() as db:
        queue = deque(await daily_targets(db))
    gap = max(0, int(getattr(settings, "broker_daily_sync_gap_seconds", 10) or 0))
    outcomes: dict[str, str] = {}
    deferred_round = 0
    first = True
    while queue:
        account_id, _provider = queue.popleft()
        async with session_factory() as db:
            account = await db.get(BrokerAccount, account_id)
            if account is None or account.status != "CONNECTED":
                outcomes[str(account_id)] = "SKIPPED"
                continue
            ready = await funded_rule_day_ready(db, account, clock())
            state = await get_state(db, account_id)
            if state_is_active(state, clock()):
                outcomes[str(account_id)] = "ALREADY_RUNNING"
                continue
        if ready is False:
            if clock() - started < FUNDED_READY_WAIT:
                queue.append((account_id, _provider))
                deferred_round += 1
                if deferred_round >= len(queue):  # only waiting accounts are left
                    await sleep(30)
                    deferred_round = 0
                continue
            await _mark_failed(session_factory, account_id, DAILY, "RULE_DAY_NOT_READY",
                               "Skipped today: the funded rule day was not recorded yet", status="SKIPPED")
            outcomes[str(account_id)] = "SKIPPED"
            continue
        deferred_round = 0
        if not first and gap:
            await sleep(gap)
        first = False
        result = await sync_account(session_factory, account_id, DAILY, redis=redis)
        outcomes[str(account_id)] = result.get("status", "FAILED")
    return {"status": "DONE", "accounts": len(outcomes), "outcomes": outcomes}

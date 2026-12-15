"""Funded trading/qualifying days from broker CLOSED trades (reporting only, never a risk input).

One funded rule date with at least one unique closed trade is one trading day. The date comes from the
broker's exit timestamp and the frozen profile's timezone/daily reset. Open positions are never counted.

The per-day totals are cached in funded_broker_account_states.qualification_json["closed_trade_days"]:
  * seeded once from the complete paginated close history,
  * then updated from the delta history that balance and daily reconciliation already read.
An unchanged balance therefore needs no history request. When history is unavailable the day count is
UNVERIFIED only until the first successful read: afterwards the cached count is kept. Nothing here may pause a deployment, change Auto Trade/Auto Runner or block an entry.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from ...db.models import BrokerAccount, FundedBrokerAccountState
from ...db.session import async_session
from ..brokers.factory import get_broker_adapter, get_broker_code

logger = logging.getLogger(__name__)

CACHE_KEY = "closed_trade_days"
# Delta reads restart this far before the newest counted close; ids inside the window prevent double counting.
OVERLAP_MS = 60 * 60 * 1000
ACTIVE_STATUSES = ("ACTIVE", "DAY_PAUSED", "TARGET_PENDING_QUALIFICATION")


class TradingDaysUnavailable(RuntimeError):
    def __init__(self, reason: str, *, retry_seconds: int | None = None):
        super().__init__(reason)
        self.retry_seconds = retry_seconds


def _clock(tz_name: Any, reset: Any) -> str:
    return f"{tz_name or 'UTC'}|{str(reset or '00:00')[:5]}"


def build_cache(closed: list[dict], *, tz_name: str, reset: str, base: dict | None = None) -> dict[str, Any]:
    """Merge normalized closed rows (funded_in_progress_state._parse_closed) into per-rule-day totals.

    Idempotent: a broker trade id already counted, or older than the overlap window, is skipped."""
    from .funded_in_progress_state import _rule_day, _utc_ms
    base = base or {}
    days = {str(k): {"trades": int(v["trades"]), "net": str(v["net"])} for k, v in (base.get("days") or {}).items()}
    recent = {str(k): int(v) for k, v in (base.get("recent_ids") or {}).items()}
    counted_before = int(base.get("cursor_ms") or 0) - OVERLAP_MS if base else None
    cursor = int(base.get("cursor_ms") or 0)
    for row in closed:
        trade_id, close_ms = str(row["id"]), int(row["close_ms"])
        if trade_id in recent or (counted_before is not None and close_ms < counted_before):
            continue
        key = _rule_day(_utc_ms(close_ms), tz_name, reset).isoformat()
        day = days.setdefault(key, {"trades": 0, "net": "0"})
        day["trades"] += 1
        day["net"] = str(Decimal(day["net"]) + row["net"])
        recent[trade_id] = close_ms
        cursor = max(cursor, close_ms)
    return {"clock": _clock(tz_name, reset), "days": dict(sorted(days.items())), "cursor_ms": cursor,
            "recent_ids": {k: v for k, v in recent.items() if v >= cursor - OVERLAP_MS}}


def cache_of(state) -> dict[str, Any] | None:
    cache = (state.qualification_json or {}).get(CACHE_KEY)
    if not isinstance(cache, dict) or not isinstance(cache.get("days"), dict):
        return None
    return cache if cache.get("clock") == _clock(state.rule_timezone, state.daily_reset_time) else None


def history_since_ms(state, previous_ms: int) -> int:
    """Start of a delta read that also covers any close not yet counted (same request, no extra call)."""
    cache = cache_of(state)
    return previous_ms if cache is None else max(0, min(previous_ms, int(cache["cursor_ms"]) - OVERLAP_MS))


def apply_cache(state, cache: dict[str, Any], *, current_day: date, now: datetime, source: str) -> None:
    """Store the cache and project the account counters from it. Caller holds the state row lock."""
    from .funded_account_lifecycle import qualification_rules
    rules = qualification_rules(state)
    traded = sorted(cache["days"])
    qualifying = traded
    if rules["mode"] == "MIN_PROFIT_DAY":  # a day's result is final only after its daily reset
        threshold = Decimal(str(state.initial_account_size)) * rules["minimum_qualifying_day_profit_pct"]
        qualifying = [d for d in traded if d < current_day.isoformat() and Decimal(cache["days"][d]["net"]) >= threshold]
    qualification = dict(state.qualification_json or {})
    for key in ("history_verification_issue", "history_verification_checked_at", "history_retry_after",
                "history_attempts"):
        qualification.pop(key, None)
    qualification.update({CACHE_KEY: cache, "traded_rule_dates": traded, "qualifying_rule_dates": list(qualifying),
                          "history_verified": True, "history_verified_at": now.isoformat(),
                          "history_verification_source": source})
    state.qualification_json = qualification
    state.trading_days, state.qualifying_days = len(traded), len(qualifying)
    state.last_trading_day = date.fromisoformat(traded[-1]) if traded else None


def merge_closed_trades(state, closed: list[dict], *, current_day: date, now: datetime, source: str) -> bool:
    """Add newly read closes. False when the account has no seeded cache yet (seeding will cover them)."""
    base = cache_of(state)
    if base is None:
        return False
    apply_cache(state, build_cache(closed, tz_name=state.rule_timezone, reset=state.daily_reset_time, base=base),
                current_day=current_day, now=now, source=source)
    return True


def mark_unverified(state, reason: str, *, now: datetime, retry_seconds: int | None = None) -> None:
    """Day counts are not current. Touches reporting metadata only, never financial state."""
    qualification = dict(state.qualification_json or {})
    attempts = int(qualification.get("history_attempts") or 0) + 1
    delay = retry_seconds if retry_seconds is not None else min(900, 60 * 2 ** min(attempts - 1, 4))
    qualification.update({
        "history_verified": False, "history_verification_issue": str(reason)[:1000], "history_attempts": attempts,
        "history_verification_checked_at": now.isoformat(),
        "history_retry_after": (now + timedelta(seconds=delay)).isoformat(),
    })
    state.qualification_json = qualification


def refresh_due(state, now: datetime) -> bool:
    qualification = dict(state.qualification_json or {})
    if qualification.get("broker_sync_pending"):
        return False  # the financial reconciliation owns the next history read
    if cache_of(state) is not None:
        return False  # seeded once; afterwards every balance change brings its own closes
    try:
        retry_after = datetime.fromisoformat(str(qualification.get("history_retry_after")))
    except ValueError:
        return True
    return now >= retry_after


async def _read_closed(adapter, *, since_ms: int | None) -> list[dict]:
    from .funded_in_progress_state import _parse_closed
    history = await asyncio.wait_for(adapter.get_closed_trades_history(since_ms=since_ms), timeout=180)
    if not isinstance(history, dict) or not history.get("complete"):
        raise TradingDaysUnavailable("The broker close history is incomplete (page limit reached)", retry_seconds=6 * 3600)
    try:
        return _parse_closed(history.get("rows") or [])
    except ValueError as exc:
        raise TradingDaysUnavailable(f"The broker close history could not be used: {exc}", retry_seconds=6 * 3600) from exc


async def refresh_one(*, now: datetime | None = None) -> str:
    """Seed or repair the day count of one due account. No row lock is held during broker reads."""
    from .funded_account_state_service import _emit, _lock_state, account_state_schema_ready, rule_date_for
    now = now or datetime.now(timezone.utc)
    async with async_session() as db:
        if not await account_state_schema_ready(db):
            return "IDLE"
        states = (await db.execute(
            select(FundedBrokerAccountState).join(BrokerAccount, BrokerAccount.id == FundedBrokerAccountState.broker_account_id)
            .where(FundedBrokerAccountState.status.in_(ACTIVE_STATUSES), BrokerAccount.status == "CONNECTED")
            .order_by(FundedBrokerAccountState.updated_at.asc()))).unique().scalars().all()
        broker = state = None
        for candidate in states:
            if refresh_due(candidate, now):
                broker = await db.get(BrokerAccount, candidate.broker_account_id)
                if broker is not None and get_broker_code(broker).upper() == "TRADELOCKER":
                    state = candidate
                    break
        if state is None:
            return "IDLE"
        account_id, balance, base = state.broker_account_id, state.last_verified_balance, cache_of(state)
        closed, failure = [], None
        try:
            closed = await _read_closed(get_broker_adapter(broker, db),
                                        since_ms=None if base is None else history_since_ms(state, int(base["cursor_ms"])))
        except TradingDaysUnavailable as exc:
            failure = exc
        except Exception as exc:
            failure = TradingDaysUnavailable(f"The broker close history is temporarily unavailable ({type(exc).__name__})")
        await db.commit()

        state = await _lock_state(db, account_id)
        if state is None or state.status not in ACTIVE_STATUSES:
            await db.rollback()
            return "IDLE"
        now = datetime.now(timezone.utc)
        if failure is None and base is None and state.last_verified_balance != balance:
            await db.rollback()  # a trade closed while the full history was read: read again next cycle
            return "RETRY"
        if failure is None and base is None and int(state.phase_number or 1) > 1:
            started_ms = int(state.phase_started_at.timestamp() * 1000) if state.phase_started_at else None
            if started_ms is None and closed or any(row["close_ms"] < (started_ms or 0) for row in closed):
                failure = TradingDaysUnavailable(
                    f"Trades closed before phase {state.phase_number} was started here cannot be assigned to a phase",
                    retry_seconds=24 * 3600)
        if failure is not None:
            mark_unverified(state, str(failure), now=now, retry_seconds=failure.retry_seconds)
            outcome, event = "UNVERIFIED", "TRADING_DAYS_UNVERIFIED"
        else:
            cache = build_cache(closed, tz_name=state.rule_timezone, reset=state.daily_reset_time, base=base)
            apply_cache(state, cache, now=now, source="TRADELOCKER_CLOSED_TRADES",
                        current_day=rule_date_for(now, state.rule_timezone, state.daily_reset_time))
            outcome, event = "VERIFIED", "TRADING_DAYS_RECONCILED"
        await _emit(db, state, event, {"trading_days": int(state.trading_days or 0),
                                       "qualifying_days": int(state.qualifying_days or 0)})
        await db.commit()
        logger.info("FUNDED_TRADING_DAYS account_suffix=%s outcome=%s trading_days=%s qualifying_days=%s",
                    str(account_id)[-4:], outcome, state.trading_days, state.qualifying_days)
        return outcome

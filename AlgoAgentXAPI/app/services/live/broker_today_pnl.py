"""Ordinary (non-funded) broker Today PnL for TradeLocker accounts, from closed-trade history.

TradeLocker /state todayNet/todayGross/todayFees are NOT a calendar-day value: verified on a DEMO
account, at 12:13 UTC on 2026-12-10 they still reported 2026-12-09's eight fills (-53.09) while
the TradeLocker platform showed Today P&L 0.00. They roll over only when the account trades again.

So realized Today PnL is summed from /trade/reports/close-trades-history rows closed at/after the
account's trading-day start (pnl_service.trading_day_start: the account's trading_day_timezone,
else the platform default, labelled as a UTC fallback when the broker timezone is unknown):

* realized = sum(netProfit) where netProfit = profit + commission + swap (fees/swap counted once);
* floating = /state openGrossPnL from the fresh account snapshot, kept separate (openNetPnL would
  subtract open-position fees a second time);
* Today PnL = realized + floating.

When the history read fails, values are None with a reason (displayed as unavailable), never a
stale or previous-day figure. Funded guard rule days are separate (profile timezone/reset) and do
not use this module. Read-only: GET requests only.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

logger = logging.getLogger(__name__)

SOURCE = "TRADELOCKER_CLOSED_TRADES"
CACHE_SECONDS = 30
FAILURE_CACHE_SECONDS = 15


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _money(value: Decimal | None) -> str | None:
    return None if value is None else format(value.quantize(Decimal("0.01")), "f")


def summarize_today_closes(rows: list[dict], day_start: datetime) -> dict:
    """Pure: realized result of closes at/after day_start. Raises ValueError on unusable rows."""
    start_ms = int(day_start.timestamp() * 1000)
    net = gross = commission = swap = Decimal("0")
    count = 0
    for row in rows:
        try:
            close_ms = int(row["closeMilliseconds"])
            r_net, r_profit = Decimal(str(row["netProfit"])), Decimal(str(row["profit"]))
            r_comm, r_swap = Decimal(str(row.get("commission") or "0")), Decimal(str(row.get("swap") or "0"))
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise ValueError(f"closed trade {row.get('closeTradeId')} has unparseable values") from exc
        if close_ms < start_ms:
            continue
        if r_profit + r_comm + r_swap != r_net:
            raise ValueError(f"closed trade {row.get('closeTradeId')}: netProfit != profit + commission + swap")
        net, gross, commission, swap, count = net + r_net, gross + r_profit, commission + r_comm, swap + r_swap, count + 1
    return {"realized_net": net, "gross": gross, "fees": -commission, "swap": swap, "closes": count}


def today_view(summary: dict | None, *, open_pnl: Any, day_start: datetime, boundary: str,
               reason: str | None = None) -> dict:
    """Broker-dict fields for the deployment summary (replace the stale /state today values)."""
    base = {"pnl_day_boundary": boundary, "pnl_day_start": day_start.isoformat(), "today_pnl_source": SOURCE}
    if summary is None:
        return {**base, "account_today_pnl": None, "account_today_realized_pnl": None, "account_today_fees": None,
                "account_today_gross_pnl": None, "account_today_swap": None, "account_today_closes": None,
                "account_today_pnl_unavailable_reason": reason or "Broker trade history unavailable"}
    realized = _dec(summary["realized_net"])
    floating = _dec(open_pnl)
    return {**base,
            "account_today_realized_pnl": _money(realized),
            "account_today_pnl": _money(realized + floating) if floating is not None else None,
            "account_today_fees": _money(_dec(summary["fees"])),
            "account_today_gross_pnl": _money(_dec(summary["gross"])),
            "account_today_swap": _money(_dec(summary["swap"])),
            "account_today_closes": int(summary["closes"]),
            "account_today_pnl_unavailable_reason": None if floating is not None else "Broker floating PnL unavailable"}


async def tradelocker_today(db, broker_row, *, open_pnl: Any, now: datetime | None = None) -> dict:
    """Today PnL fields for a TradeLocker account (cached briefly per account and day start)."""
    from ...core.redis_manager import redis_manager
    from ..brokers.factory import get_broker_adapter
    from .pnl_service import trading_day_start

    day_start, boundary = trading_day_start(broker_row, now)
    key = f"tradelocker:today_realized:v1:{broker_row.id}:{int(day_start.timestamp())}"
    client = redis_manager.client
    cached = None
    if client is not None:
        try:
            raw = await client.get(key)
            cached = json.loads(raw) if raw else None
        except Exception:
            cached = None
    if cached is None:
        try:
            adapter = get_broker_adapter(broker_row, db)
            history = await adapter.get_closed_trades_history(since_ms=int(day_start.timestamp() * 1000))
            if not history.get("complete"):
                raise RuntimeError("closed-trade history for today was not read completely")
            summary = summarize_today_closes(history.get("rows") or [], day_start)
            cached = {"ok": True, **{k: str(v) for k, v in summary.items()}}
        except Exception as exc:
            logger.warning("TRADELOCKER_TODAY_PNL broker=%s outcome=unavailable error_type=%s", broker_row.id, type(exc).__name__)
            cached = {"ok": False, "reason": f"Broker trade history unavailable: {str(exc)[:200]}"}
        if client is not None:
            try:
                await client.set(key, json.dumps(cached), ex=CACHE_SECONDS if cached["ok"] else FAILURE_CACHE_SECONDS)
            except Exception:
                pass
    if not cached.get("ok"):
        return today_view(None, open_pnl=open_pnl, day_start=day_start, boundary=boundary, reason=cached.get("reason"))
    summary = {"realized_net": cached["realized_net"], "gross": cached["gross"], "fees": cached["fees"],
               "swap": cached["swap"], "closes": int(cached["closes"])}
    return today_view(summary, open_pnl=open_pnl, day_start=day_start, boundary=boundary)

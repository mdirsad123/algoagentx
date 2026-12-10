"""Ordinary TradeLocker Today PnL from closed-trade history (calendar day boundary, fees once)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from app.services.live.broker_today_pnl import summarize_today_closes, today_view

UTC = timezone.utc
DAY = datetime(2026, 12, 10, tzinfo=UTC)


def close(tid, when, profit, commission="0", swap="0"):
    return {"closeTradeId": tid, "closeMilliseconds": str(int(when.timestamp() * 1000)), "profit": profit,
            "commission": commission, "swap": swap, "netProfit": str(D(profit) + D(commission) + D(swap))}


# The verified X940 case: four 2026-12-09 closes summing to -53.09 (fees 1.05), none on 2026-12-10.
YESTERDAY = [close("1", datetime(2026, 12, 9, 17, 35, tzinfo=UTC), "-3.68", "-0.07"),
             close("2", datetime(2026, 12, 9, 8, 58, tzinfo=UTC), "-48.36", "-0.98")]


def test_yesterdays_closes_are_not_today():
    s = summarize_today_closes(YESTERDAY, DAY)
    assert s["closes"] == 0 and s["realized_net"] == 0
    view = today_view(s, open_pnl="0", day_start=DAY, boundary="UTC:UTC_FALLBACK_BROKER_TIMEZONE_UNKNOWN")
    assert view["account_today_pnl"] == "0.00" and view["account_today_realized_pnl"] == "0.00"


def test_fees_and_swap_counted_once_and_floating_separate():
    rows = YESTERDAY + [close("3", datetime(2026, 12, 10, 9, tzinfo=UTC), "20.00", "-0.50", "-0.10")]
    s = summarize_today_closes(rows, DAY)
    assert s["realized_net"] == D("19.40") and s["gross"] == D("20.00") and s["fees"] == D("0.50") and s["swap"] == D("-0.10")
    view = today_view(s, open_pnl="-5.00", day_start=DAY, boundary="UTC:X")
    assert view["account_today_realized_pnl"] == "19.40"
    assert view["account_today_pnl"] == "14.40"          # realized + floating, no extra fee deduction
    assert view["account_today_fees"] == "0.50" and view["account_today_closes"] == 1


def test_unavailable_history_is_none_with_reason():
    view = today_view(None, open_pnl="0", day_start=DAY, boundary="UTC:X", reason="Broker trade history unavailable: 429")
    assert view["account_today_pnl"] is None and view["account_today_realized_pnl"] is None
    assert "429" in view["account_today_pnl_unavailable_reason"]
    no_float = today_view(summarize_today_closes([], DAY), open_pnl=None, day_start=DAY, boundary="UTC:X")
    assert no_float["account_today_pnl"] is None and no_float["account_today_realized_pnl"] == "0.00"


def test_bad_row_arithmetic_is_rejected():
    bad = dict(close("4", datetime(2026, 12, 10, 9, tzinfo=UTC), "1.00", "-0.10"), netProfit="1.00")
    with pytest.raises(ValueError):
        summarize_today_closes([bad], DAY)


def test_day_boundary_uses_account_timezone_not_browser():
    from types import SimpleNamespace
    from app.services.live.pnl_service import trading_day_start
    now = datetime(2026, 12, 10, 12, 13, tzinfo=UTC)
    start, label = trading_day_start(SimpleNamespace(metadata_json={}), now)
    assert start == DAY and "UTC" in label
    start_ny, label_ny = trading_day_start(SimpleNamespace(metadata_json={"trading_day_timezone": "America/New_York"}), now)
    assert start_ny == datetime(2026, 12, 10, 5, tzinfo=UTC) and label_ny.endswith("ACCOUNT_SETTING")


@pytest.mark.asyncio
async def test_closed_history_since_ms_stops_at_older_page():
    from app.services.brokers.tradelocker import TradeLockerAdapter
    adapter = TradeLockerAdapter.__new__(TradeLockerAdapter)
    adapter.account_id, adapter.acc_num = "1", 1
    since = int(DAY.timestamp() * 1000)
    pages = {None: {"data": [{"closeTradeId": "9", "closeMilliseconds": str(since + 10)},
                             {"closeTradeId": "8", "closeMilliseconds": str(since - 10)}],
                    "links": {"next": {"params": {"lastTradeId": "8"}}}}}
    calls = []

    async def fake_config():
        return {}

    async def fake_request(method, path, *, params=None, body=None, auth=True):
        calls.append(params)
        return pages[(params or {}).get("lastTradeId")]

    adapter._config, adapter._request = fake_config, fake_request
    result = await adapter.get_closed_trades_history(since_ms=since)
    assert result["complete"] is True and len(calls) == 1

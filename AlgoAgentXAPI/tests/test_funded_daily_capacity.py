"""Focused: TradeLocker equity display mapping, rule-day P&L, fee handling, daily reset, safety buffer,
final funded risk sizing. Pure functions only (no DB, no broker)."""
from datetime import date, datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace

from app.services.brokers.tradelocker import TradeLockerAdapter
from app.services.funded_backtest.risk_policy import apply_effective_risk_guard
from app.services.funded_backtest.rule_engine import calculate_daily_floor
from app.services.live.account_snapshot_service import account_financial_view, build_account_snapshot
from app.services.live.capital_service import get_effective_trading_capital
from app.services.live.funded_daily_capacity import (
    broker_day_baseline, daily_capacity_breakdown, entry_daily_floor, rule_day_of, rule_day_window)
from app.services.live.funded_reservation_service import _capacity

# Verified TradeLocker DEMO /state values (account X940, 2026-12-09): gross -52.04, fees 1.05, net -53.09.
STATE = {"balance": "4811.82", "projectedBalance": "4811.82", "openGrossPnL": "0", "openNetPnL": "0",
         "todayNet": "-53.09", "todayGross": "-52.04", "todayFees": "1.05", "todayTradesCount": "4",
         "positionsCount": "0"}
NOW = datetime(2026, 12, 9, 20, 36, 22, tzinfo=timezone.utc)
GFT = dict(mode="STATIC_INITIAL_BALANCE", initial_balance=D("5000"), drawdown_pct=D("0.04"))


def _info():
    return {"connected": True, "balance": D("4811.82"), "equity": None, "currency": "USD",
            "snapshot_at": NOW.isoformat(), **TradeLockerAdapter.financial_snapshot(STATE)}


def _meta(**over):
    snap = build_account_snapshot(_info(), provider="TRADELOCKER", now=NOW)
    snap.update(over)
    return {"account_snapshot": snap, "last_test": {"connected": True, "balance": "4811.82", "equity": None,
                                                  "currency": "USD", "synced_at": "2026-12-09T17:00:00+00:00"}}


# ---------------------------------------------------------------- 1. equity mapping
def test_tradelocker_equity_is_projected_balance_and_fees_counted_once():
    fin = TradeLockerAdapter.financial_snapshot(STATE)
    assert fin["account_equity"] == D("4811.82")
    assert fin["today_net_pnl"] == D("-53.09") == fin["today_gross_pnl"] - fin["today_fees"]
    assert fin["today_pnl"] == D("-53.09")  # net + open gross: fees not subtracted a second time


def test_broker_page_view_uses_verified_snapshot_equity_not_zero():
    view = account_financial_view("TRADELOCKER", _meta(), _meta()["last_test"])
    assert view["equity"] == D("4811.82") and view["balance"] == D("4811.82")
    assert view["equity_detail_source"] == "TRADELOCKER_PROJECTED_BALANCE"
    assert view["account_today_realized_pnl"] == D("-53.09") and view["account_today_fees"] == D("1.05")
    assert view["snapshot_at"].startswith("2026-12-09T20:36")


def test_standard_capital_sizing_unchanged_by_display_snapshot():
    broker = SimpleNamespace(metadata_json=_meta())
    cap = get_effective_trading_capital(SimpleNamespace(capital=None), broker)
    # account_snapshot is not a capital source: Standard keeps BROKER_BALANCE exactly as before.
    assert cap.effective_capital_source == "BROKER_BALANCE" and cap.equity is None


# ---------------------------------------------------------------- 2. rule-day window
def test_rule_day_uses_profile_timezone_and_reset():
    assert rule_day_of(datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc), "UTC", "03:30") == date(2026, 12, 9)
    assert rule_day_of(datetime(2026, 12, 10, 3, 30, tzinfo=timezone.utc), "UTC", "03:30") == date(2026, 12, 10)
    start, end = rule_day_window(date(2026, 12, 9), "UTC", "03:30")
    assert (start.isoformat(), end.isoformat()) == ("2026-12-09T03:30:00+00:00", "2026-12-10T03:30:00+00:00")
    start, _ = rule_day_window(date(2026, 12, 9), "America/New_York", "17:00")
    assert start.isoformat() == "2026-12-09T22:00:00+00:00"


def test_broker_day_baseline_net_of_fees_once():
    b = broker_day_baseline(_meta(), tz_name="UTC", reset_text="03:30", now=NOW)
    assert b["start_balance"] == D("4864.91")  # 4811.82 + 53.09 (net already includes the 1.05 fees)


def test_previous_rule_day_or_stale_snapshot_is_never_reused():
    next_day = datetime(2026, 12, 10, 3, 31, tzinfo=timezone.utc)
    assert broker_day_baseline(_meta(snapshot_at=NOW.isoformat()), tz_name="UTC", reset_text="03:30", now=next_day) is None
    assert broker_day_baseline(_meta(), tz_name="UTC", reset_text="03:30",
                               now=datetime(2026, 12, 9, 21, 0, tzinfo=timezone.utc)) is None  # > 300 s old
    assert broker_day_baseline(_meta(today_net_pnl=None), tz_name="UTC", reset_text="03:30", now=NOW) is None


# ---------------------------------------------------------------- 3. daily reset semantics
def test_static_initial_balance_is_fixed_allowance_from_rule_day_start_not_initial_floor():
    floor = calculate_daily_floor("STATIC_INITIAL_BALANCE", initial_balance=D("5000"), start_balance=D("4864.91"),
                                  start_equity=D("4864.91"), drawdown_pct=D("0.04"))
    assert floor == D("4664.91")  # start - 200, NOT 5000 - 200 = 4800 (previous days are not counted again)
    assert D("4811.82") - floor == D("146.91")


def test_entry_floor_is_only_ever_stricter():
    broker = broker_day_baseline(_meta(), tz_name="UTC", reset_text="03:30", now=NOW)
    late_observed = D("4815.57") - D("200")  # baseline first observed at 17:13 UTC, after the morning losses
    floor, src = entry_daily_floor(observed_floor=late_observed, broker_baseline=broker, **GFT)
    assert (floor, src) == (D("4664.91"), "BROKER_DAY_NET_PNL")
    strict_observed = D("4700")
    assert entry_daily_floor(observed_floor=strict_observed, broker_baseline=broker, **GFT) == (strict_observed, "OBSERVED_RULE_DAY_BASELINE")
    assert entry_daily_floor(observed_floor=None, broker_baseline=broker, **GFT)[0] is None  # never initializes alone


# ---------------------------------------------------------------- 4. buffer + final sizing
def test_breakdown_matches_verified_broker_values():
    broker = broker_day_baseline(_meta(), tz_name="UTC", reset_text="03:30", now=NOW)
    b = daily_capacity_breakdown(equity=D("4811.82"), observed_floor=D("4615.57"), broker_baseline=broker,
                                 safety_buffer_pct=D("0.05"), **GFT)
    assert b["daily_allowance"] == D("200.00") and b["rule_day_start_equity"] == D("4864.91")
    assert b["rule_day_loss"] == D("53.09") and b["remaining_daily_capacity"] == D("146.91")
    assert b["remaining_after_buffer"] == D("139.5645")


def test_user_example_147_96_after_buffer():
    assert apply_effective_risk_guard(current_balance=D("4811.82"), requested_risk_percentage=D("0.5"),
                                      remaining_daily_capacity=D("147.96"), remaining_max_capacity=D("311.82"),
                                      configured_max_risk=None, safety_buffer_percentage=D("0.05")
                                      ).effective_risk_amount == D("140.562")  # daily cap alone, after 5% buffer


def test_25_dollar_request_is_not_reduced_when_caps_allow():
    bal = D("4811.82")
    er = apply_effective_risk_guard(current_balance=bal, requested_risk_percentage=D("25") / bal,
                                    remaining_daily_capacity=D("146.91"), remaining_max_capacity=D("311.82"),
                                    configured_max_risk=D("0.02"), safety_buffer_percentage=D("0.05"))
    assert er.effective_risk_amount.quantize(D("0.01")) == D("25.00") and er.limiting_rule is None


def test_smallest_cap_wins_and_names_the_limit():
    bal = D("4811.82")
    kw = dict(current_balance=bal, requested_risk_percentage=D("0.05"), remaining_max_capacity=D("311.82"),
              configured_max_risk=D("0.02"), safety_buffer_percentage=D("0.05"))
    er = apply_effective_risk_guard(remaining_daily_capacity=D("146.91"), **kw)   # 2% cap 96.2364 < 139.5645
    assert (er.limiting_rule, er.effective_risk_amount) == ("CONFIGURED_MAX_RISK", D("96.2364"))
    er = apply_effective_risk_guard(remaining_daily_capacity=D("60"), **kw)       # daily 57 < 96.2364
    assert (er.limiting_rule, er.effective_risk_amount) == ("DAILY_DD", D("57.00"))


def test_reservation_budget_uses_stricter_broker_day_floor():
    state = SimpleNamespace(last_verified_equity=D("4811.82"), max_loss_floor=D("4500"), daily_rule_date=date(2026, 12, 9),
                            daily_baseline_balance=D("4815.57"), daily_baseline_equity=D("4815.57"),
                            initial_account_size=D("5000"),
                            phase_rules_snapshot={"daily_drawdown_mode": "STATIC_INITIAL_BALANCE", "daily_drawdown_pct": "0.04"})
    assert _capacity(state) == D("196.25")  # late observed baseline overstated the day's room
    broker = broker_day_baseline(_meta(), tz_name="UTC", reset_text="03:30", now=NOW)
    assert _capacity(state, broker) == D("146.91")


# ---------------------------------------------------------------- 5. Test/Sync stores the display snapshot
def test_tradelocker_test_result_persists_display_snapshot(monkeypatch):
    import asyncio
    from app.api.v1 import broker_accounts
    from app.services.live import account_snapshot_service
    saved = {}

    async def fake_persist(db, account_id, snapshot):
        saved["snapshot"] = snapshot

    class DB:
        async def commit(self): saved["committed"] = True
        async def rollback(self): saved["rolled_back"] = True

    monkeypatch.setattr(account_snapshot_service, "persist_account_snapshot", fake_persist)
    row = SimpleNamespace(id="acct", broker_code="TRADELOCKER", broker_name="TradeLocker")
    result = SimpleNamespace(connected=True, balance=D("4811.82"), currency="USD", raw={"state": STATE})
    asyncio.run(broker_accounts._persist_tradelocker_test_snapshot(DB(), row, result))
    snap = saved["snapshot"]
    assert snap["account_equity"] == "4811.82" and snap["today_net_pnl"] == "-53.09" and saved["committed"]
    saved.clear()
    asyncio.run(broker_accounts._persist_tradelocker_test_snapshot(
        DB(), SimpleNamespace(id="a", broker_code="CTRADER", broker_name="cTrader"), result))
    assert saved == {}  # other brokers untouched

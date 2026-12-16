"""Brokers account overview: formulas, broker row normalizers and sync limits (no broker, no database)."""
from __future__ import annotations

import asyncio
import inspect
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.services.broker_analytics import metrics
from app.services.broker_analytics import sync as broker_sync

D = Decimal


def row(trade_id, net, *, day, hour=10, position=None, gross=None, commission="0", swap="0", kind="CLOSE",
        symbol="EURUSD", side="LONG", opened_minutes=30, qty="1"):
    closed = datetime(day.year, day.month, day.day, hour, 0, tzinfo=timezone.utc)
    net = D(str(net))
    commission, swap = D(commission), D(swap)
    gross = D(str(gross)) if gross is not None else net - commission - swap
    return {"external_trade_id": str(trade_id), "position_id": position or f"P{trade_id}", "deal_kind": kind,
            "symbol": symbol, "side": side, "quantity": D(qty), "open_price": D("1.1"), "close_price": D("1.2"),
            "opened_at": closed - timedelta(minutes=opened_minutes), "closed_at": closed, "trade_date": closed.date(),
            "gross_pnl": gross, "commission": commission, "swap": swap, "net_pnl": net}


# --------------------------------------------------------------------------- formulas

def test_partial_closes_of_one_position_are_one_trade_on_the_final_close_day():
    rows = [row(1, "10", day=date(2026, 12, 1), position="A"), row(2, "-4", day=date(2026, 12, 2), position="A"),
            row(3, "5", day=date(2026, 12, 2), position="B")]
    trades = metrics.build_trades(rows)
    assert [(t.id, t.net_pnl, t.closes, t.trade_date) for t in trades] == [
        ("A", D("6"), 2, date(2026, 12, 2)), ("B", D("5"), 1, date(2026, 12, 2))]


def test_mt5_open_only_position_is_not_a_trade_until_it_closes():
    rows = [row("in1", "-0.5", day=date(2026, 12, 1), position="9", kind="OPEN", commission="-0.5")]
    assert metrics.build_trades(rows) == []
    rows.append(row("out1", "9.5", day=date(2026, 12, 3), position="9", commission="-0.5"))
    (trade,) = metrics.build_trades(rows)
    assert trade.net_pnl == D("9.0") and trade.commission == D("-1.0") and trade.trade_date == date(2026, 12, 3)


def test_summary_counts_win_rate_profit_factor_and_breakeven():
    rows = [row(1, "30", day=date(2026, 12, 7)), row(2, "-10", day=date(2026, 12, 7)),
            row(3, "0", day=date(2026, 12, 8)), row(4, "-20", day=date(2026, 12, 9))]
    stats = metrics.compute_statistics(metrics.build_trades(rows))
    s = stats["summary"]
    assert (s["total_trades"], s["winning_trades"], s["losing_trades"], s["breakeven_trades"]) == (4, 1, 2, 1)
    assert s["win_rate"] == D("25.00")
    assert s["profit_factor"] == D("1.00")  # 30 / |-30|
    assert s["net_pnl"] == D("0.00")
    assert s["avg_win"] == D("30.00") and s["avg_loss"] == D("-15.00") and s["avg_win_loss_ratio"] == D("2.00")


def test_profit_factor_is_none_without_losses_and_before_fees_uses_gross():
    rows = [row(1, "9", day=date(2026, 12, 7), gross="10", commission="-1"),
            row(2, "-6", day=date(2026, 12, 8), gross="-5", commission="-1")]
    s = metrics.compute_statistics(metrics.build_trades(rows))["summary"]
    assert s["profit_factor"] == D("1.50")            # 9 / 6 after fees
    assert s["profit_factor_before_fees"] == D("2.00")  # 10 / 5 before fees
    only_wins = metrics.compute_statistics(metrics.build_trades([row(1, "5", day=date(2026, 12, 7))]))
    assert only_wins["summary"]["profit_factor"] is None


def test_average_day_divides_by_all_trading_days_not_profitable_days():
    # 11 trading days, net -76.32 -> -6.94 (GFT shows -15.26 because it divides by the 5 profitable days)
    days = [date(2026, 11, d) for d in (3, 4, 5, 6, 10, 11, 12)] + [date(2026, 12, d) for d in (1, 2, 3, 4)]
    values = ["10", "-20", "5", "-30", "8", "-12", "9", "-40", "6", "-15.32", "3"]
    rows = [row(i, v, day=d) for i, (v, d) in enumerate(zip(values, days))]
    stats = metrics.compute_statistics(metrics.build_trades(rows))
    assert stats["summary"]["net_pnl"] == D("-76.32")
    assert stats["activity"]["trading_days"] == 11
    assert stats["pnl"]["average_day"] == D("-6.94")


def test_weeks_run_monday_to_sunday_and_calendar_totals():
    rows = [row(1, "33.07", day=date(2026, 12, 3)), row(2, "-3.42", day=date(2026, 12, 4)),   # Thu, Fri
            row(3, "27.68", day=date(2026, 12, 7)), row(4, "-32.50", day=date(2026, 12, 8)),  # Mon, Tue
            row(5, "81.54", day=date(2026, 12, 14))]                                           # Mon
    stats = metrics.compute_statistics(metrics.build_trades(rows))
    assert [(w["week_start"], w["pnl"]) for w in stats["calendar"]["weeks"]] == [
        ("2026-11-30", D("29.65")), ("2026-12-07", D("-4.82")), ("2026-12-14", D("81.54"))]
    assert stats["calendar"]["months"] == [{"month": "2026-12", "pnl": D("106.37"), "trades": 5}]
    assert stats["best_worst"]["day"]["best"]["period"] == "2026-12-14"
    assert stats["best_worst"]["week"]["worst"]["period"] == "2026-12-07"


def test_max_drawdown_is_largest_fall_from_a_peak_of_closed_pnl():
    values = ["10", "5", "-8", "-4", "6", "-12", "20"]
    rows = [row(i, v, day=date(2026, 12, 1), hour=1 + i) for i, v in enumerate(values)]
    # cumulative: 10, 15, 7, 3, 9, -3, 17 -> peak 15, trough -3 -> 18
    assert metrics.compute_statistics(metrics.build_trades(rows))["summary"]["max_drawdown"] == D("18.00")


def test_streaks_in_trades_and_days_break_on_breakeven():
    rows = [row(1, "1", day=date(2026, 12, 1)), row(2, "1", day=date(2026, 12, 2)), row(3, "0", day=date(2026, 12, 3)),
            row(4, "1", day=date(2026, 12, 4)), row(5, "-1", day=date(2026, 12, 5)), row(6, "-1", day=date(2026, 12, 6)),
            row(7, "-1", day=date(2026, 12, 7))]
    streaks = metrics.compute_statistics(metrics.build_trades(rows))["streaks"]
    assert streaks == {"longest_winning_trades": 2, "longest_losing_trades": 3,
                       "longest_winning_days": 2, "longest_losing_days": 3}


def test_costs_breakdowns_and_hold_time():
    rows = [row(1, "9", day=date(2026, 12, 7), commission="-0.8", swap="-0.2", side="LONG", symbol="EURUSD", opened_minutes=60),
            row(2, "-4", day=date(2026, 12, 8), commission="-0.5", side="SHORT", symbol="XAUUSD", opened_minutes=30)]
    stats = metrics.compute_statistics(metrics.build_trades(rows))
    assert stats["costs"] == {"commission": D("-1.30"), "swap": D("-0.20"), "total_fees": D("-1.50")}
    assert stats["activity"]["average_hold_seconds"] == 2700.0
    assert {r["key"]: r["trades"] for r in stats["breakdowns"]["side"]} == {"LONG": 1, "SHORT": 1}
    weekday = {r["key"]: r["pnl"] for r in stats["breakdowns"]["weekday"]}
    assert weekday["Mon"] == D("9.00") and weekday["Tue"] == D("-4.00") and weekday["Sun"] == D("0.00")


def test_filters_change_statistics_but_today_uses_all_trades():
    rows = [row(1, "5", day=date(2026, 12, 14), symbol="EURUSD", side="LONG"),
            row(2, "-2", day=date(2026, 12, 14), symbol="XAUUSD", side="SHORT"),
            row(3, "7", day=date(2026, 11, 2), symbol="EURUSD", side="LONG")]
    trades = metrics.build_trades(rows)
    flt = metrics.TradeFilter(date_from=date(2026, 12, 1), symbol="eurusd", side="LONG")
    assert [t.id for t in metrics.filter_trades(trades, flt)] == ["P1"]
    assert metrics.today_pnl(trades, date(2026, 12, 14)) == {"date": "2026-12-14", "pnl": D("3.00"), "trades": 2}


def test_empty_statistics_have_no_divisions_by_zero():
    stats = metrics.compute_statistics([])
    assert stats["summary"]["win_rate"] is None and stats["pnl"]["average_day"] is None
    assert stats["calendar"]["days"] == [] and stats["best_worst"]["trade"] == {"best": None, "worst": None}


# --------------------------------------------------------------------------- normalizers

def tl(close_id, *, profit="10", commission="-0.5", swap="0", net=None, position="P1", close=datetime(2026, 12, 14, 23, 30, tzinfo=timezone.utc), **extra):
    net = net if net is not None else str(D(profit) + D(commission) + D(swap))
    ms = int(close.timestamp() * 1000)
    return {"closeTradeId": close_id, "positionId": position, "openMilliseconds": str(ms - 60000),
            "closeMilliseconds": str(ms), "profit": profit, "commission": commission, "swap": swap, "netProfit": net, **extra}


def test_tradelocker_rows_use_account_timezone_for_the_calendar_day():
    rows = broker_sync.normalize_tradelocker_rows([tl("1")], zone=ZoneInfo("Asia/Kolkata"))
    assert rows[0]["trade_date"] == date(2026, 12, 15)
    rows = broker_sync.normalize_tradelocker_rows([tl("1")], zone=timezone.utc)
    assert rows[0]["trade_date"] == date(2026, 12, 14)
    assert rows[0]["net_pnl"] == D("9.5") and rows[0]["deal_kind"] == "CLOSE"


def test_tradelocker_invalid_rows_fail_the_whole_read():
    with pytest.raises(broker_sync.SyncError):
        broker_sync.normalize_tradelocker_rows([tl("1", net="99")], zone=timezone.utc)
    with pytest.raises(broker_sync.SyncError):
        broker_sync.normalize_tradelocker_rows([{"positionId": "x"}], zone=timezone.utc)
    with pytest.raises(broker_sync.SyncError):
        broker_sync.normalize_tradelocker_rows([tl("1"), tl("1", profit="11")], zone=timezone.utc)
    assert len(broker_sync.normalize_tradelocker_rows([tl("1"), tl("1")], zone=timezone.utc)) == 1


def test_tradelocker_symbol_and_side_from_row_instrument_cache_or_bot_positions():
    rows = broker_sync.normalize_tradelocker_rows(
        [tl("1", tradableInstrumentId=278, side="sell"), tl("2", position="P2"), tl("3", position="P3")],
        zone=timezone.utc, instruments={"278": "XAUUSD"}, positions={"P2": {"symbol": "EURUSD", "side": "LONG"}})
    assert [(r["symbol"], r["side"]) for r in rows] == [("XAUUSD", "SHORT"), ("EURUSD", "LONG"), (None, None)]


def deal(ticket, *, position="77", entry=0, kind=0, profit=0, commission=-0.35, fee=0, swap=0, at=1765700000, volume=0.1, price=1.1, symbol="EURUSD"):
    return {"ticket": ticket, "position_id": position, "entry": entry, "type": kind, "profit": profit, "commission": commission,
            "fee": fee, "swap": swap, "time": at, "time_msc": at * 1000, "volume": volume, "price": price, "symbol": symbol}


def test_mt5_deals_group_by_position_and_include_both_commissions():
    deals = [deal("1", entry=0, kind=0, at=1765700000), deal("2", entry=1, kind=1, profit=12.0, swap=-0.1, at=1765790000, price=1.2),
             {"ticket": "3", "position_id": "0", "type": 2, "entry": 0, "symbol": "", "profit": 1000}]  # deposit
    rows = broker_sync.normalize_mt5_deals(deals)
    assert [(r["deal_kind"], r["side"]) for r in rows] == [("OPEN", "LONG"), ("CLOSE", "LONG")]
    (trade,) = metrics.build_trades(rows)
    assert trade.net_pnl == D("11.2") and trade.commission == D("-0.70") and trade.side == "LONG"
    assert trade.open_price == D("1.1") and trade.close_price == D("1.2")
    # broker server wall-clock date is the calendar day
    assert trade.trade_date == datetime.fromtimestamp(1765790000, tz=timezone.utc).date()


def test_mt5_short_position_side():
    rows = broker_sync.normalize_mt5_deals([deal("1", kind=1), deal("2", entry=1, kind=0, profit=-3)])
    assert {r["side"] for r in rows} == {"SHORT"}


# --------------------------------------------------------------------------- sync limits

def state(**values):
    base = {"status": "IDLE", "queued_at": None, "started_at": None, "finished_at": None, "last_synced_at": None,
            "last_trigger": None, "last_error": None, "details": {}, "history_from": None, "history_complete": True,
            "external_account_id": None}
    return SimpleNamespace(**{**base, **values})


def test_running_sync_blocks_until_its_lease_ends():
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    assert broker_sync.state_is_active(state(status="RUNNING", started_at=now - timedelta(minutes=2)), now)
    assert not broker_sync.state_is_active(state(status="RUNNING", started_at=now - timedelta(hours=1)), now)
    view = broker_sync.state_view(state(status="RUNNING", started_at=now - timedelta(hours=1)), now)
    assert view["status"] == "FAILED" and view["active"] is False


def test_sync_button_cooldown_after_a_sync(monkeypatch):
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(broker_sync.settings, "broker_trade_sync_cooldown_seconds", 300, raising=False)
    assert broker_sync.cooldown_remaining(state(finished_at=now - timedelta(seconds=60)), now) == 240
    assert broker_sync.cooldown_remaining(state(finished_at=now - timedelta(minutes=6)), now) == 0
    assert broker_sync.cooldown_remaining(None, now) == 0


def test_rate_limit_and_deferred_detection():
    assert broker_sync.is_rate_limited(RuntimeError("TradeLocker close-trades-history rate limited (HTTP 429)"))
    assert broker_sync.is_deferred(RuntimeError("TradeLocker background read deferred for order-critical requests"))
    assert not broker_sync.is_rate_limited(RuntimeError("schema mismatch"))
    assert "https" not in broker_sync.safe_message(RuntimeError("failed GET https://demo.tradelocker.com/x?token=abc"))


def test_order_priority_retry_then_success(monkeypatch):
    calls = []

    async def no_sleep(_):
        return None

    async def read():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("TradeLocker background read deferred for order-critical requests")
        return "ok"

    monkeypatch.setattr(broker_sync.asyncio, "sleep", no_sleep)
    assert asyncio.run(broker_sync._with_order_priority(read)) == "ok"
    assert len(calls) == 3


class FakeRedis:
    def __init__(self):
        self.store = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def eval(self, _script, _n, key, token):
        if self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0


def test_only_one_sync_at_a_time_on_the_server():
    redis = FakeRedis()

    async def scenario():
        token = await broker_sync.acquire_global_lock(redis, wait_seconds=0)
        with pytest.raises(broker_sync.SyncError) as busy:
            await broker_sync.acquire_global_lock(redis, wait_seconds=0)
        assert busy.value.code == "BUSY"
        await broker_sync.release_global_lock(redis, "someone-else")
        assert broker_sync.GLOBAL_LOCK_KEY in redis.store
        await broker_sync.release_global_lock(redis, token)
        assert await broker_sync.acquire_global_lock(redis, wait_seconds=0)

    asyncio.run(scenario())


def test_rate_limited_sync_keeps_old_data(monkeypatch):
    recorded = {}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, _model, _id):
            return SimpleNamespace(id=_id, broker_code="TRADELOCKER", broker_name="TRADELOCKER",
                                   metadata_json={"tradelocker_account_id": "940"})

        async def commit(self):
            return None

    async def ensure_state(db, account_id, lock=False):
        return state(external_account_id="940")

    async def fetch(*_args, **_kwargs):
        raise RuntimeError("TradeLocker close-trades-history rate limited (HTTP 429) beyond the walk budget")

    async def saved(*_args, **_kwargs):
        raise AssertionError("nothing may be saved after a failed read")

    async def mark_failed(_factory, account_id, trigger, code, message, status="FAILED"):
        recorded.update(code=code, message=message, status=status)

    async def external(_db, _account):
        return "940"

    monkeypatch.setattr(broker_sync, "ensure_state", ensure_state)
    monkeypatch.setattr(broker_sync, "fetch_tradelocker", fetch)
    monkeypatch.setattr(broker_sync, "_save", saved)
    monkeypatch.setattr(broker_sync, "_mark_failed", mark_failed)
    monkeypatch.setattr(broker_sync, "external_account_id", external)
    redis = FakeRedis()
    result = asyncio.run(broker_sync.sync_account(Session, "acc-1", "MANUAL", redis=redis, lock_wait_seconds=0))
    assert result["status"] == "FAILED" and result["error_code"] == "RATE_LIMITED"
    assert recorded["code"] == "RATE_LIMITED" and "previous data kept" in recorded["message"]
    assert redis.store == {}  # lock released


def test_daily_job_waits_for_funded_rule_day_then_skips_after_15_minutes(monkeypatch):
    monkeypatch.setattr(broker_sync.settings, "broker_daily_sync_enabled", True, raising=False)
    monkeypatch.setattr(broker_sync.settings, "broker_daily_sync_gap_seconds", 10, raising=False)
    clock_now = [datetime(2026, 12, 14, 22, 0, tzinfo=timezone.utc)]
    synced, slept, skipped = [], [], []
    ready_after = {"funded-late": clock_now[0] + timedelta(minutes=5)}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, _model, account_id):
            return SimpleNamespace(id=account_id, status="CONNECTED")

    async def targets(_db):
        return [("funded-late", "TRADELOCKER"), ("plain", "MT5"), ("funded-never", "TRADELOCKER")]

    async def ready(_db, account, now):
        if account.id == "plain":
            return None
        if account.id == "funded-never":
            return False
        return now >= ready_after[account.id]

    async def get_state(_db, _id):
        return None

    async def sync_one(_factory, account_id, trigger, redis=None):
        synced.append((account_id, trigger))
        return {"status": "SUCCESS"}

    async def sleep(seconds):
        slept.append(seconds)
        clock_now[0] += timedelta(seconds=seconds)

    async def mark_failed(_factory, account_id, trigger, code, message, status="FAILED"):
        skipped.append((account_id, code, status))

    monkeypatch.setattr(broker_sync, "daily_targets", targets)
    monkeypatch.setattr(broker_sync, "funded_rule_day_ready", ready)
    monkeypatch.setattr(broker_sync, "get_state", get_state)
    monkeypatch.setattr(broker_sync, "sync_account", sync_one)
    monkeypatch.setattr(broker_sync, "_mark_failed", mark_failed)
    result = asyncio.run(broker_sync.run_daily_sync(Session, sleep=sleep, clock=lambda: clock_now[0]))
    assert synced == [("plain", "DAILY"), ("funded-late", "DAILY")]  # funded account moved to the end
    assert skipped == [("funded-never", "RULE_DAY_NOT_READY", "SKIPPED")]
    assert 10 in slept  # pause between accounts
    assert result["outcomes"]["funded-never"] == "SKIPPED"


def test_daily_job_is_off_unless_enabled(monkeypatch):
    monkeypatch.setattr(broker_sync.settings, "broker_daily_sync_enabled", False, raising=False)
    assert asyncio.run(broker_sync.run_daily_sync(None)) == {"status": "DISABLED"}
    from app.services.market_data.daily_tasks import broker_daily_sync_schedule
    assert broker_daily_sync_schedule() == {}
    monkeypatch.setattr(broker_sync.settings, "broker_daily_sync_enabled", True, raising=False)
    monkeypatch.setattr(broker_sync.settings, "broker_daily_sync_time", "03:30", raising=False)
    entry = broker_daily_sync_schedule()["broker-trade-sync-daily"]
    assert entry["task"] == "app.tasks.broker_daily_trade_sync_task"
    assert entry["options"] == {"queue": "celery"}  # main celery_worker, never live_history
    assert entry["schedule"].hour == {3} and entry["schedule"].minute == {30}


# --------------------------------------------------------------------------- page reads never call the broker

def test_read_endpoints_use_the_ownership_check_and_never_a_broker_adapter():
    from app.api.v1 import broker_analytics as api
    source = Path(api.__file__).read_text()
    for name in ("get_broker_adapter", "TradeLockerAdapter", "MT5AgentAdapter", "get_closed_trades_history", "get_deals_pnl"):
        assert name not in source
    for handler in (api.get_account_analytics, api.list_account_trades, api.get_trade_sync_status, api.start_trade_sync,
                    api.export_account_trades, api.save_trade_journal):
        assert "get_broker_account_or_404" in inspect.getsource(handler)
    paths = [(r.path, tuple(sorted(r.methods))) for r in api.router.routes]
    for expected in (("/{broker_account_id}/analytics", ("GET",)), ("/{broker_account_id}/trades", ("GET",)),
                     ("/{broker_account_id}/trades/sync", ("POST",)), ("/{broker_account_id}/trades/export", ("GET",)),
                     ("/{broker_account_id}/trades/{trade_id}/journal", ("PUT",)), ("/journal/tags", ("GET",)),
                     ("/combined/analytics", ("GET",)), ("/combined/trades", ("GET",)), ("/combined/trades/export", ("GET",))):
        assert expected in paths
    # static routes come before /{broker_account_id}/... so "combined" is never read as an account id
    order = [p for p, _m in paths]
    assert order.index("/combined/analytics") < order.index("/{broker_account_id}/analytics")
    assert order.index("/combined/trades") < order.index("/{broker_account_id}/trades")
    # the combined view only reads the signed-in user's own accounts
    assert "BrokerAccount.user_id == user_id_from(current_user)" in inspect.getsource(api._combined_accounts)


# --------------------------------------------------------------------------- journal, export, combined

def test_tag_filter_and_tag_breakdown():
    trades = metrics.build_trades([row(1, 10, day=date(2026, 12, 1)), row(2, -4, day=date(2026, 12, 2)),
                                   row(3, 6, day=date(2026, 12, 3))])
    trades[0].tags, trades[1].tags = ["Breakout", "London"], ["breakout"]
    only = metrics.filter_trades(trades, metrics.TradeFilter(tag="BREAKOUT"))
    assert [t.id for t in only] == ["P1", "P2"]
    stats = metrics.compute_statistics(trades)
    by_tag = {r["key"]: r for r in stats["breakdowns"]["tag"]}
    assert by_tag["Breakout"]["trades"] == 2 and by_tag["Breakout"]["pnl"] == D("6.00")
    assert by_tag["London"]["trades"] == 1


def test_journal_tags_are_trimmed_unique_and_limited():
    from fastapi import HTTPException
    from app.api.v1 import broker_analytics as api
    assert api.normalize_tags(["  Breakout ", "breakout", "", "a  b", "x" * 50]) == ["Breakout", "a b", "x" * 30]
    with pytest.raises(HTTPException):
        api.normalize_tags([f"t{i}" for i in range(11)])


def test_csv_export_columns_and_formula_safety():
    from app.api.v1 import broker_analytics as api
    trades = metrics.build_trades([row(1, 10, day=date(2026, 12, 1), symbol="=HYPERLINK(1)")])
    trades[0].note, trades[0].tags, trades[0].account_label = "@cmd", ["A", "B"], "X940"
    lines = api.trades_csv(trades).splitlines()
    assert lines[0].split(",")[:3] == ["account", "trade_id", "trade_date"]
    assert "'=HYPERLINK(1)" in lines[1] and "'@cmd" in lines[1] and '"A, B"' in lines[1] and "X940" in lines[1]
    assert ",1,1.1,1.2," in lines[1]  # quantity / prices without trailing zeros


def test_combined_view_picks_one_currency_without_exchange_rates():
    from app.api.v1 import broker_analytics as api
    assert api.pick_currency(["USD", "USD", "EUR"], None) == "USD"
    assert api.pick_currency(["USD", "EUR"], "eur") == "EUR"
    assert api.pick_currency(["USD", "EUR"], "GBP") == "USD"
    assert api.pick_currency([], None) is None


def test_tradelocker_quantity_and_open_price_use_the_broker_field_names():
    rows = broker_sync.normalize_tradelocker_rows(
        [tl("1", closeAmount="0.5", openAmount="1", averageOpenPrice="2650.1", closePrice="2655.3")], zone=timezone.utc)
    assert rows[0]["quantity"] == D("0.5") and rows[0]["open_price"] == D("2650.1") and rows[0]["close_price"] == D("2655.3")


def test_sync_never_places_or_closes_orders():
    source = Path(broker_sync.__file__).read_text()
    for name in ("place_market_order", "close_position", "cancel_order", "modify"):
        assert f".{name}(" not in source

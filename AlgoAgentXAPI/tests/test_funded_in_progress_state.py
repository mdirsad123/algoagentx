"""Automatic EXISTING_IN_PROGRESS funded state from verified TradeLocker history (no broker I/O)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.services.live.funded_in_progress_state import (
    StageRules, compute_in_progress_state, initialization_json, rule_window, stage_rules,
)

UTC = timezone.utc
# Rule day 2026-12-10 starts at 03:30 UTC (GOAT-style reset).
NOW = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)


def ms(*args) -> str:
    return str(int(datetime(*args, tzinfo=UTC).timestamp() * 1000))


def trade(tid, opened, closed, profit, commission="0", swap="0", position=None):
    net = D(profit) + D(commission) + D(swap)
    return {"closeTradeId": tid, "positionId": position or f"P{tid}", "openMilliseconds": ms(*opened),
            "closeMilliseconds": ms(*closed), "profit": profit, "commission": commission, "swap": swap,
            "netProfit": str(net)}


def rules(**over) -> StageRules:
    base = dict(initial=D("5000"), currency="USD", timezone="UTC", reset="03:30",
                daily_mode="STATIC_INITIAL_BALANCE", max_mode="STATIC_INITIAL_BALANCE",
                qualifying_mode="MIN_PROFIT_DAY", min_profit_pct=D("0.005"), phase_number=1, instant=False)
    base.update(over)
    return StageRules(**base)


HISTORY = [
    # 2026-12-08 rule day: +40 net (qualifies: threshold 25)
    trade("1", (2026, 12, 8, 9), (2026, 12, 8, 10), "41.00", "-1.00"),
    # 2026-12-09 rule day: -10.50 net
    trade("2", (2026, 12, 9, 9), (2026, 12, 9, 11), "-10.00", "-0.50"),
    # Opened 2026-12-10 02:00 UTC = still rule day 2026-12-09 (before 03:30), closed 03:00 (before reset)
    trade("3", (2026, 12, 10, 2), (2026, 12, 10, 3), "5.00", "-0.20"),
    # Current rule day 2026-12-10: opened 04:00, closed 05:00, net -20.70 (fee counted once)
    trade("4", (2026, 12, 10, 4), (2026, 12, 10, 5), "-20.00", "-0.70"),
]
NET = D("40") + D("-10.5") + D("4.8") + D("-20.7")


def derive(history=HISTORY, open_rows=(), balance=None, rules_obj=None, complete=True, currency="USD"):
    return compute_in_progress_state(
        closed_rows=list(history), open_rows=list(open_rows), history_complete=complete,
        balance=balance if balance is not None else D("5000") + NET, equity=None, currency=currency,
        rules=rules_obj or rules(), now=NOW, synced_at=NOW)


def test_rule_window_uses_profile_reset():
    assert rule_window(NOW, "UTC", "03:30") == (date(2026, 12, 10), datetime(2026, 12, 10, 3, 30, tzinfo=UTC))
    early = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
    assert rule_window(early, "UTC", "03:30")[0] == date(2026, 12, 9)


def test_verified_derivation_counts_fees_once_and_reconstructs_flat_equity():
    out = derive()
    assert out["status"] == "VERIFIED", out["missing"]
    balance = D("5000") + NET
    # Only trade 4 closed after the 03:30 reset: start = balance - (-20.70)
    assert out["values"]["today_start_balance"] == str((balance + D("20.70")).quantize(D("0.01")))
    assert D(out["values"]["today_start_balance"]) == D("5034.30")
    assert out["values"]["today_start_equity"] == out["values"]["today_start_balance"]
    assert out["fields"]["today_start_equity"]["source"].endswith("FLAT_AT_RESET")
    assert out["broker"]["reconciliation"]["reconciled"] is True
    # Trading days: 12-08 and 12-09 (trade 3 opened 02:00 => rule day 12-09); today traded via trade 4
    assert out["values"]["completed_trading_days"] == 2
    assert out["values"]["today_traded"] is True
    # Qualifying (>= 25 net realized): only 12-08 (+40); 12-09 = -10.50 + 4.80
    assert out["values"]["completed_qualifying_days"] == 1
    # STATIC max drawdown: high-water values are not required and not sent
    assert "existing_high_water_balance" not in out["values"]
    assert out["fields"]["existing_high_water_balance"]["status"] == "NOT_REQUIRED"
    assert out["fields"]["existing_high_water_equity"]["status"] == "NOT_REQUIRED"


def test_position_open_across_reset_keeps_equity_unavailable():
    across = trade("5", (2026, 12, 10, 1), (2026, 12, 10, 6), "3.00")
    out = derive(HISTORY + [across], balance=D("5000") + NET + D("3"))
    assert out["status"] == "INCOMPLETE"
    assert out["fields"]["today_start_balance"]["status"] == "VERIFIED"
    assert [m["field"] for m in out["missing"]] == ["today_start_equity"]
    assert "open across the daily reset" in out["missing"][0]["reason"]
    assert out["values"] == {}


def test_currently_open_position_opened_before_reset_blocks_equity():
    out = derive(open_rows=[{"id": "OPEN1", "openDate": ms(2026, 12, 9, 22)}])
    assert out["status"] == "INCOMPLETE"
    assert out["missing"][0]["field"] == "today_start_equity"


def test_unreconciled_history_fails_closed_with_explicit_difference():
    out = derive(balance=D("5100"))
    assert out["status"] == "INCOMPLETE"
    fields = {m["field"] for m in out["missing"]}
    assert {"today_start_balance", "today_start_equity", "completed_trading_days", "completed_qualifying_days"} <= fields
    assert "does not reconcile" in out["missing"][0]["reason"]
    assert out["broker"]["reconciliation"]["reconciled"] is False


def test_incomplete_pagination_and_currency_mismatch_fail_closed():
    assert derive(complete=False)["status"] == "INCOMPLETE"
    out = derive(currency="EUR")
    assert out["status"] == "INCOMPLETE" and "currency" in out["missing"][0]["reason"]


def test_bad_row_arithmetic_is_untrusted():
    bad = dict(HISTORY[0], netProfit="40.50")
    assert derive([bad] + HISTORY[1:], balance=D("5000") + NET + D("0.5"))["status"] == "INCOMPLETE"


def test_trailing_balance_requires_and_derives_high_water_balance():
    out = derive(rules_obj=rules(max_mode="TRAILING_BALANCE"))
    assert out["status"] == "VERIFIED"
    # path: 5000 -> 5040 -> 5029.5 -> 5034.3 -> 5013.6 => high water 5040
    assert out["values"]["existing_high_water_balance"] == "5040.00"


def test_trailing_equity_high_water_is_never_guessed():
    out = derive(rules_obj=rules(max_mode="TRAILING_EQUITY"))
    assert out["status"] == "INCOMPLETE"
    assert [m["field"] for m in out["missing"]] == ["existing_high_water_equity"]


def test_later_phase_history_cannot_be_scoped():
    out = derive(rules_obj=rules(phase_number=2))
    assert out["status"] == "INCOMPLETE"
    assert {m["field"] for m in out["missing"]} == {"completed_trading_days", "completed_qualifying_days"}
    assert "Phase 2 start" in out["missing"][0]["reason"]


def test_any_trade_day_mode_counts_every_traded_day():
    out = derive(rules_obj=rules(qualifying_mode="ANY_TRADE_DAY", min_profit_pct=None))
    assert out["values"]["completed_qualifying_days"] == out["values"]["completed_trading_days"] == 2


def test_initialization_json_only_from_verified():
    init = initialization_json(derive())
    assert init["auto_derivation"]["rule_date"] == "2026-12-10"
    assert init["auto_derivation"]["source"] == "TRADELOCKER_BROKER_HISTORY"
    with pytest.raises(ValueError):
        initialization_json(derive(balance=D("1")))


def test_stage_rules_reads_profile_reset_and_phase():
    snap = {"profile": {"account_size": "5000", "account_currency": "USD", "challenge_type": "TWO_STEP",
                        "rules_json": {"rule_timezone": "UTC", "daily_reset_time": "03:30"}},
            "phases": [{"phase_number": 1, "daily_drawdown_mode": "STATIC_INITIAL_BALANCE",
                        "max_drawdown_mode": "STATIC_INITIAL_BALANCE", "qualifying_day_mode": "MIN_PROFIT_DAY",
                        "minimum_qualifying_day_profit_pct": "0.005"}]}
    r = stage_rules(snap, 1)
    assert (r.reset, r.daily_mode, r.phase_number, r.min_profit_pct) == ("03:30", "STATIC_INITIAL_BALANCE", 1, D("0.005"))
    with pytest.raises(ValueError):
        stage_rules(snap, 2)


# --------------------------------------------------------------------------- seeding


def _state(**over):
    base = dict(rule_timezone="UTC", daily_reset_time="03:30", max_drawdown_mode="STATIC_INITIAL_BALANCE",
                phase_rules_snapshot={"minimum_trading_days": 3, "qualifying_day_mode": "MIN_PROFIT_DAY",
                                      "minimum_qualifying_day_profit_pct": "0.005"},
                trading_days=0, qualifying_days=0, last_trading_day=None)
    base.update(over)
    return SimpleNamespace(**base)


def test_seed_counts_today_once_and_rejects_stale_derivation():
    from app.services.live.funded_account_state_service import FundedAccountStateError, _seed_existing_in_progress
    init = initialization_json(derive())
    state = _state()
    seeded = _seed_existing_in_progress(state, init, NOW)
    assert state.daily_baseline_balance == D("5034.30") and state.daily_baseline_equity == D("5034.30")
    assert state.trading_days == 3 and state.qualifying_days == 1
    assert state.last_trading_day == date(2026, 12, 10)
    assert seeded["source"] == "TRADELOCKER_BROKER_HISTORY"
    with pytest.raises(FundedAccountStateError, match="derived for funded day 2026-12-10"):
        _seed_existing_in_progress(_state(), init, datetime(2026, 12, 11, 4, 0, tzinfo=UTC))


# --------------------------------------------------------------------------- adapter pagination (read-only)


@pytest.mark.asyncio
async def test_tradelocker_closed_trade_history_paginates_by_cursor():
    from app.services.brokers.tradelocker import TradeLockerAdapter

    adapter = TradeLockerAdapter.__new__(TradeLockerAdapter)
    adapter.account_id, adapter.acc_num = "1", 1
    pages = {None: {"data": [{"closeTradeId": "9"}, {"closeTradeId": "8"}], "links": {"next": {"params": {"lastTradeId": "8"}}}},
             "8": {"data": [{"closeTradeId": "7"}], "links": {"next": {"params": {"lastTradeId": "7"}}}},
             "7": {"data": [], "links": {"next": {"params": {}}}}}
    calls = []

    async def fake_config():
        return {}

    async def fake_request(method, path, *, params=None, body=None, auth=True):
        assert method == "GET" and path == "/trade/reports/close-trades-history"
        calls.append(params)
        return pages[(params or {}).get("lastTradeId")]

    adapter._config, adapter._request = fake_config, fake_request
    result = await adapter.get_closed_trades_history()
    assert [r["closeTradeId"] for r in result["rows"]] == ["9", "8", "7"]
    assert result["complete"] is True and calls == [None, {"lastTradeId": "8"}, {"lastTradeId": "7"}]

    capped = await adapter.get_closed_trades_history(max_pages=1)
    assert capped["complete"] is False


# --------------------------------------------------------------------------- broker I/O ordering (regression)


@pytest.mark.asyncio
async def test_derive_never_persists_by_default_and_persists_only_after_all_reads(monkeypatch):
    """The snapshot UPDATE expires the loaded BrokerAccount; create/validate read it again synchronously
    afterwards (greenlet error seen on DEMO 2026-12-10), so those paths must not persist at all."""
    import app.services.brokers.factory as factory
    import app.services.live.account_snapshot_service as snaps
    from app.services.live import funded_in_progress_state as mod

    calls = []

    class FakeAdapter:
        async def get_account_info(self):
            calls.append("info")
            return {"connected": True, "balance": D("5000") + NET, "account_equity": D("5000") + NET, "currency": "USD"}

        async def get_closed_trades_history(self):
            calls.append("history")
            return {"rows": HISTORY, "complete": True}

        async def get_open_positions_raw(self):
            calls.append("positions")
            return []

    async def fake_persist(db, broker_id, snapshot):
        calls.append("persist")

    monkeypatch.setattr(factory, "get_broker_adapter", lambda broker, db: FakeAdapter())
    monkeypatch.setattr(factory, "get_broker_code", lambda broker: "TRADELOCKER")
    monkeypatch.setattr(snaps, "persist_account_snapshot", fake_persist)
    snap = {"profile": {"account_size": "5000", "account_currency": "USD", "challenge_type": "TWO_STEP",
                        "rules_json": {"rule_timezone": "UTC", "daily_reset_time": "03:30"}},
            "phases": [{"phase_number": 1, "daily_drawdown_mode": "STATIC_INITIAL_BALANCE",
                        "max_drawdown_mode": "STATIC_INITIAL_BALANCE", "qualifying_day_mode": "MIN_PROFIT_DAY",
                        "minimum_qualifying_day_profit_pct": "0.005"}]}
    broker = SimpleNamespace(id="b1")
    out = await mod.derive_in_progress_state(None, broker, snap, 1, now=NOW)
    assert out["status"] == "VERIFIED" and calls == ["info", "history", "positions"]
    calls.clear()
    await mod.derive_in_progress_state(None, broker, snap, 1, now=NOW, persist_snapshot=True)
    assert calls == ["info", "history", "positions", "persist"]


@pytest.mark.asyncio
async def test_verified_derivation_shares_its_fresh_read_and_create_still_requires_verified(monkeypatch):
    """EXISTING_IN_PROGRESS: history is verified once, at create/apply (never in the selection preflight),
    and the same fresh /state read is reused instead of a second broker read."""
    import ast
    import inspect
    import app.services.brokers.factory as factory
    from app.api.v1 import live_deployments as ld
    from app.services.live import funded_in_progress_state as mod

    info = {"connected": True, "balance": D("5000") + NET, "account_equity": D("5000") + NET, "currency": "USD"}

    class FakeAdapter:
        async def get_account_info(self):
            return dict(info)

        async def get_closed_trades_history(self):
            return {"rows": HISTORY, "complete": True}

        async def get_open_positions_raw(self):
            return []

    monkeypatch.setattr(factory, "get_broker_adapter", lambda broker, db: FakeAdapter())
    monkeypatch.setattr(factory, "get_broker_code", lambda broker: "TRADELOCKER")
    snap = {"profile": {"account_size": "5000", "account_currency": "USD", "challenge_type": "TWO_STEP",
                        "rules_json": {"rule_timezone": "UTC", "daily_reset_time": "03:30"}},
            "phases": [{"phase_number": 1, "daily_drawdown_mode": "STATIC_INITIAL_BALANCE",
                        "max_drawdown_mode": "STATIC_INITIAL_BALANCE", "qualifying_day_mode": "MIN_PROFIT_DAY",
                        "minimum_qualifying_day_profit_pct": "0.005"}]}
    sink = {}
    out = await mod.derive_in_progress_state(None, SimpleNamespace(id="b1"), snap, 1, now=NOW, info_sink=sink)
    assert out["status"] == "VERIFIED" and sink["connected"] is True and sink["currency"] == "USD"

    create = ast.parse(inspect.getsource(ld._create_deployment_impl))
    text = ast.unparse(create)
    assert "info_sink=derived_info" in text
    assert "if derived.get('status') != 'VERIFIED'" in text                     # fail closed before init
    assert "initialization_json(derived)" in text
    # The second /state read only happens when no verified derivation supplied one.
    assert "if derived_info.get('connected'):" in text
    preflight = ast.unparse(ast.parse(inspect.getsource(ld.check_funded_follower)))
    for forbidden in ("derive_in_progress_state(", "_create_deployment_impl(", "get_broker_adapter(", "get_closed_trades_history"):
        assert forbidden not in preflight, forbidden

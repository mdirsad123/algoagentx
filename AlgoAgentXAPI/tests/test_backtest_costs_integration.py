"""BT-COST-02/03/04: trading costs through runtime config, engine, reports and funded simulator."""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pandas as pd
import pytest

from app.services.funded_backtest.simulator import FundedBacktestSimulator, FundedOpportunity
from app.services.market_data.price_basis import combine_price_bases, provider_price_basis
from app.services.trading.cost_model import CostModelError, ExitLeg, calculate_trade_costs
from app.services.trading.cost_settings import (
    build_cost_config,
    exit_kind_for_reason,
    resolve_cost_settings,
    trade_cost_fields,
    validate_costs_for_execution,
)
from app.services.trading.pnl_engine import calculate_trade_pnl
from app.services.trading.runtime_config_service import normalize_runtime_config, resolve_runtime_config, validate_runtime_config
from engine.backtest_engine import BacktestParams, run_backtest_engine

SPEC = {
    "symbol": "XAUUSD", "quantity_mode": "LOTS", "tick_size": 0.01, "tick_value_per_lot": 1.0, "pip_size": 0.01,
    "contract_size": 100, "min_lot": 0.01, "lot_step": 0.01, "max_lot": 100, "account_currency": "USD",
    "currency_symbol": "$", "asset_class": "FOREX",
}
FULL = {"enabled": True, "price_basis": "BID", "spread_price": 0.25, "commission_per_lot_round_turn": 7.0,
        "slippage_price": 0.05, "slippage_on": "ENTRY_AND_STOP"}


def costs(**overrides):
    return {**FULL, **overrides}


def strategy(signals):
    class Signals:
        def __init__(self, df):
            self.df = df

        def generate(self):
            df = self.df.copy()
            df["Position"] = 0
            df["strategy_stop_loss"] = float("nan")
            df["strategy_target"] = float("nan")
            for index, (position, sl, tp) in signals.items():
                df.loc[index, ["Position", "strategy_stop_loss", "strategy_target"]] = [position, sl, tp]
            return df
    return Signals


def candles(rows):
    start = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)
    return pd.DataFrame([
        {"Date": start + timedelta(minutes=5 * i), "Open": o, "High": h, "Low": l, "Close": c, "Volume": 1}
        for i, (o, h, l, c) in enumerate(rows)
    ])


def run(rows, signals, cost_section=None, *, opposite=False, partial=False, opportunity=False):
    config = normalize_runtime_config({
        "risk": {"position_size_mode": "FIXED_LOT", "fixed_lot": 1, "risk_percent": 0.01, "initial_capital": 100000},
        "sl_tp": {"sl_mode": "STRATEGY_SUGGESTED", "use_strategy_suggested_sl": True, "rr_ratio": 2},
        "execution": {"exit_on_opposite_signal": opposite},
        "trade_management": {"partial_exit_enabled": partial, "partial_exit_at_r": 1, "partial_exit_percent": 0.5},
    })
    if cost_section is not None:
        config["costs"] = cost_section
    params = BacktestParams(initial_capital=100000, runtime_config=config, instrument_spec=dict(SPEC), opportunity_mode=opportunity)
    return run_backtest_engine(candles(rows), strategy(signals), {}, params)


FLAT = (2000, 2000.5, 1999.5, 2000)
LONG_TP = [FLAT, (2000, 2001, 1999, 2000), (2005, 2010.5, 2004, 2010), FLAT]
LONG_SIGNAL = {0: (1, 1995, 2010)}


# --------------------------------------------------------------------------- zero-cost regression

def test_missing_costs_section_keeps_legacy_outputs():
    base = run(LONG_TP, LONG_SIGNAL)
    disabled = run(LONG_TP, LONG_SIGNAL, {"enabled": False})
    def comparable(trade):  # the snapshot legitimately records the disabled section
        return {k: v for k, v in asdict(trade).items() if k != "runtime_config_snapshot"}
    assert [comparable(t) for t in base.trades] == [comparable(t) for t in disabled.trades]
    assert base.equity_curve == disabled.equity_curve and base.summary == disabled.summary
    trade = base.trades[0]
    assert trade.pnl == pytest.approx(1000.0)
    assert trade_cost_fields(trade) == {}
    assert "cost_model" not in base.summary and "total_costs" not in base.summary


def test_enabled_zero_costs_match_legacy_pnl():
    base = run(LONG_TP, LONG_SIGNAL)
    zero = run(LONG_TP, LONG_SIGNAL, costs(spread_price=0, commission_per_lot_round_turn=0, slippage_price=0))
    assert [t.pnl for t in zero.trades] == pytest.approx([t.pnl for t in base.trades])
    assert zero.final_capital == pytest.approx(base.final_capital)
    assert zero.summary["total_costs"] == 0


# --------------------------------------------------------------------------- engine fills

def test_long_target_all_costs_once():
    result = run(LONG_TP, LONG_SIGNAL, costs())
    trade = result.trades[0]
    assert trade.exit_reason == "TAKE_PROFIT_HIT"
    assert (trade.entry_price, trade.fill_entry_price, trade.fill_exit_price) == (2000, pytest.approx(2000.30), 2010)
    assert trade.stop_loss == 1995 and trade.target == 2010  # intended levels unchanged
    assert trade.gross_pnl == pytest.approx(1000)
    assert (trade.spread_cost, trade.slippage_cost, trade.commission_cost) == (pytest.approx(25), pytest.approx(5), pytest.approx(7))
    assert trade.pnl == pytest.approx(963) and trade.total_cost == pytest.approx(37)
    assert result.final_capital == pytest.approx(100963)
    s = result.summary
    assert s["gross_pnl"] == pytest.approx(1000) and s["total_costs"] == pytest.approx(37)
    assert s["avg_cost_per_trade"] == pytest.approx(37) and s["costs_pct_of_gross_profit"] == pytest.approx(3.7)
    assert s["cost_model"]["spread_price"] == 0.25 and s["net_pnl"] == pytest.approx(963)


@pytest.mark.parametrize("cost_section,expected", [
    (costs(commission_per_lot_round_turn=0, slippage_price=0), {"spread_cost": 25, "pnl": 975}),
    (costs(spread_price=0, slippage_price=0), {"commission_cost": 7, "pnl": 993}),
    (costs(spread_price=0, commission_per_lot_round_turn=0), {"slippage_cost": 5, "pnl": 995}),
    (costs(slippage_on="NONE"), {"slippage_cost": 0, "pnl": 968}),
])
def test_individual_cost_components(cost_section, expected):
    trade = run(LONG_TP, LONG_SIGNAL, cost_section).trades[0]
    for key, value in expected.items():
        assert getattr(trade, key) == pytest.approx(value)


def test_short_stop_triggered_only_by_spread():
    rows = [FLAT, (2000, 2001, 1999, 2000), (2001, 2004.80, 2000, 2002), FLAT]
    signal = {0: (-1, 2005, 1990)}
    no_costs = run(rows, signal).trades[0]
    assert no_costs.exit_reason == "END_OF_BACKTEST"
    trade = run(rows, signal, costs(slippage_price=0, commission_per_lot_round_turn=0)).trades[0]
    assert trade.exit_reason == "SL" and trade.exit_price == 2005
    assert trade.fill_entry_price == 2000 and trade.fill_exit_price == 2005
    assert trade.pnl == pytest.approx(-500)


def test_short_target_uses_ask_and_no_exit_slippage():
    signal = {0: (-1, 2005, 1990)}
    not_reached = [FLAT, (2000, 2001, 1999, 2000), (1995, 1996, 1989.80, 1995), (1995, 1996, 1994, 1995)]
    assert run(not_reached, signal, costs()).trades[0].exit_reason == "END_OF_BACKTEST"
    reached = [FLAT, (2000, 2001, 1999, 2000), (1995, 1996, 1989.75, 1995), FLAT]
    trade = run(reached, signal, costs()).trades[0]
    assert trade.exit_reason == "TAKE_PROFIT_HIT" and trade.fill_exit_price == 1990
    assert trade.fill_entry_price == pytest.approx(1999.95)
    assert trade.slippage_cost == pytest.approx(5) and trade.spread_cost == 0
    assert trade.pnl == pytest.approx(1000 - 5 - 7)


def test_long_stop_slippage():
    rows = [FLAT, (2000, 2001, 1999, 2000), (1998, 1999, 1994, 1995), FLAT]
    trade = run(rows, LONG_SIGNAL, costs()).trades[0]
    assert trade.exit_reason == "SL" and trade.fill_exit_price == pytest.approx(1994.95)
    assert trade.gross_pnl == pytest.approx(-500) and trade.pnl == pytest.approx(-500 - 25 - 10 - 7)


def test_short_opposite_signal_market_exit_pays_spread():
    rows = [FLAT, (2000, 2001, 1999, 2000), (1997, 1998, 1996, 1997), (1996, 1997, 1995, 1996), FLAT]
    signal = {0: (-1, 2010, 1980), 2: (1, 1990, 2020)}
    trade = run(rows, signal, costs(), opposite=True).trades[0]
    assert trade.exit_reason == "OPPOSITE_SIGNAL" and trade.exit_price == 1996
    assert trade.fill_exit_price == pytest.approx(1996.30)
    assert trade.spread_cost == pytest.approx(25) and trade.slippage_cost == pytest.approx(10)
    assert trade.pnl == pytest.approx(400 - 25 - 10 - 7)


def test_end_of_backtest_long_market_exit():
    rows = [FLAT, (2000, 2001, 1999, 2000), (2002, 2004, 2001, 2003)]
    trade = run(rows, {0: (1, 1990, 2050)}, costs()).trades[0]
    assert trade.exit_reason == "END_OF_BACKTEST" and trade.fill_exit_price == pytest.approx(2002.95)
    assert trade.gross_pnl == pytest.approx(300) and trade.pnl == pytest.approx(300 - 25 - 10 - 7)


def test_partial_exit_charges_actual_closed_volume():
    rows = [FLAT, (2000, 2001, 1999, 2000), (2003, 2005.5, 2001, 2005), (2006, 2010.5, 2005, 2010), FLAT]
    result = run(rows, LONG_SIGNAL, costs(spread_price=0, slippage_price=0), partial=True)
    trade = result.trades[0]
    events = [e["event_type"] for e in trade.lifecycle_events]
    assert "PARTIAL_EXIT" in events
    assert trade.gross_pnl == pytest.approx(250 + 500)
    assert trade.commission_cost == pytest.approx(7)  # 3.5 + 3.5, once per closed lot
    assert trade.pnl == pytest.approx(743)
    assert result.final_capital == pytest.approx(100743)


def test_unknown_price_basis_rejected_by_engine():
    with pytest.raises(CostModelError):
        run(LONG_TP, LONG_SIGNAL, costs(price_basis="UNKNOWN"))
    with pytest.raises(CostModelError):
        run(LONG_TP, LONG_SIGNAL, {k: v for k, v in FULL.items() if k != "price_basis"})


def test_costs_require_lots_instrument():
    with pytest.raises(CostModelError):
        validate_costs_for_execution(costs(), {**SPEC, "quantity_mode": "SHARES"})


# --------------------------------------------------------------------------- runtime config

class _Instrument:
    default_spread_price = D("0.30")
    commission_per_lot_round_turn = D("6")
    default_slippage_price = None


def test_old_configs_and_presets_without_costs_stay_cost_free():
    assert "costs" not in normalize_runtime_config({"risk": {"risk_percent": 0.02}})
    assert "costs" not in resolve_runtime_config(strategy_preset={"config_json": {"risk": {"risk_percent": 0.02}}})
    preset = resolve_runtime_config(strategy_preset={"config_json": {"costs": {"enabled": True, "spread_price": 0.2}}})
    assert preset["costs"]["enabled"] is True and preset["costs"]["spread_price"] == 0.2
    assert preset["costs"]["commission_per_lot_round_turn"] is None  # resolved later from the instrument


def test_costs_validation_errors():
    result = validate_runtime_config({"costs": {"enabled": True, "spread_price": -1, "slippage_on": "ALWAYS"}})
    assert not result["valid"]
    assert any("spread_price" in e for e in result["errors"]) and any("slippage_on" in e for e in result["errors"])


def test_instrument_default_resolution():
    resolved = resolve_cost_settings({"enabled": True, "slippage_price": 0.02}, _Instrument(), price_basis="bid")
    assert resolved["spread_price"] == 0.30 and resolved["commission_per_lot_round_turn"] == 6.0
    assert resolved["slippage_price"] == 0.02 and resolved["price_basis"] == "BID"
    assert resolved["sources"] == {"spread_price": "INSTRUMENT_DEFAULT", "commission_per_lot_round_turn": "INSTRUMENT_DEFAULT", "slippage_price": "USER"}
    missing = resolve_cost_settings({"enabled": True}, object(), price_basis="BID")
    assert missing["spread_price"] == 0 and missing["sources"]["spread_price"] == "NOT_CONFIGURED" and missing["warnings"]
    assert resolve_cost_settings({"enabled": False}, _Instrument(), price_basis="BID")["enabled"] is False
    assert resolve_cost_settings({"enabled": True}, _Instrument(), price_basis="weird")["price_basis"] == "UNKNOWN"
    with pytest.raises(CostModelError):
        build_cost_config(resolve_cost_settings({"enabled": True}, _Instrument(), price_basis=None))


def test_price_basis_provider_mapping_and_mixing():
    assert provider_price_basis("CTRADER") == "BID" and provider_price_basis("ctrader_api") == "BID"
    assert provider_price_basis("TRADELOCKER") == "UNKNOWN" and provider_price_basis("MT5") == "UNKNOWN"
    assert combine_price_bases({"BID": 100}) == "BID"
    assert combine_price_bases({"BID": 100, "UNKNOWN": 1}) == "UNKNOWN"
    assert combine_price_bases({"BID": 10, "ASK": 10}) == "UNKNOWN"
    assert combine_price_bases({}) == "UNKNOWN"


# --------------------------------------------------------------------------- stored results

def test_old_stored_trade_rows_remain_readable():
    from app.api.v1.backtests import _normalise_trade_detail_rows, _trade_json_from_service

    legacy = [{"entry_time": "2025-01-02T10:00:00Z", "exit_time": "2025-01-02T11:00:00Z", "side": "LONG",
               "entry_price": 2000, "exit_price": 2010, "stop_loss": 1995, "target": 2010, "quantity": 0, "pnl": 1000}]
    rows = _normalise_trade_detail_rows(legacy)
    assert rows[0]["pnl"] == 1000 and "gross_pnl" not in rows[0]
    assert trade_cost_fields({"pnl": 5}) == {}

    class _Response:
        pass
    response = _Response()
    response.result = run(LONG_TP, LONG_SIGNAL, costs())
    stored = _trade_json_from_service(response)
    assert stored[0]["gross_pnl"] == pytest.approx(1000) and stored[0]["fill_entry_price"] == pytest.approx(2000.30)
    assert _normalise_trade_detail_rows(stored)[0]["total_cost"] == pytest.approx(37)
    response.result = run(LONG_TP, LONG_SIGNAL)
    assert "gross_pnl" not in _trade_json_from_service(response)[0]


# --------------------------------------------------------------------------- funded simulator

PHASE = {"sequence": 1, "phase_number": 1, "phase_name": "Phase 1", "profit_target_pct": "0.50",
         "daily_drawdown_pct": "0.05", "daily_drawdown_mode": "STATIC_INITIAL_BALANCE"}


def opportunity(n, *, side="LONG", entry=D("2000"), exit_=D("1995"), stop=D("1995"), reason="SL", day=5):
    start = datetime(2026, 1, day, 9, tzinfo=timezone.utc) + timedelta(minutes=10 * n)
    return FundedOpportunity(source_trade_id=str(n), entry_time=start, exit_time=start + timedelta(minutes=5),
                             side=side, entry_price=entry, exit_price=exit_, stop_loss=stop, exit_type=reason)


def simulate(opportunities, cost_settings=None):
    return FundedBacktestSimulator().simulate(
        initial_balance="10000", challenge_type="ONE_STEP", phases=[PHASE], payout_config={}, risk_tiers=[],
        instrument_spec=dict(SPEC), opportunities=opportunities, risk_mode="FIXED", fixed_risk_pct="0.01",
        cost_settings=cost_settings,
    )


def test_funded_costs_use_funded_lot_size():
    win = opportunity(1, exit_=D("2010"), reason="TAKE_PROFIT_HIT")
    output = simulate([win], costs())
    trade = output.trades[0]
    lots = trade["calculated_lot_size"]
    assert lots == D("0.2")  # 1% of 10,000 over a 5.00 stop, not the source lot
    expected = calculate_trade_costs(side="LONG", intended_entry_price="2000", lots=lots,
                                     exits=[ExitLeg(lots, "TARGET", "2010")], instrument_spec=SPEC,
                                     cost_config=build_cost_config(costs()))
    assert trade["gross_pnl"] == expected.gross_pnl == D("200")
    assert trade["total_cost"] == expected.total_cost == D("5") + D("1") + D("1.4")
    assert trade["pnl"] == expected.net_pnl
    assert output.summary["total_costs"] == str(expected.total_cost)
    assert output.final_balance == D("10000") + expected.net_pnl
    # Funded execution prices come from the funded simulation's own cost model.
    assert trade["intended_entry_price"] == D("2000") and trade["fill_entry_price"] == expected.fill_entry_price
    assert trade["intended_exit_price"] == D("2010") and trade["fill_exit_price"] == expected.legs[0].fill_exit_price


def test_funded_daily_drawdown_breached_only_net():
    losers = [opportunity(n) for n in range(1, 6)]
    gross = simulate(losers)
    net = simulate(losers, costs(slippage_price=0))
    assert gross.status != "FAILED_DAILY_DD"
    assert net.status == "FAILED_DAILY_DD"
    assert all(t["pnl"] < -t["actual_risk_amount"] for t in net.trades)  # costs on top of each stop-out


def test_funded_without_costs_unchanged_for_legacy_sources():
    legacy = {"entry_datetime": "2026-01-05T09:00:00+00:00", "exit_datetime": "2026-01-05T09:30:00+00:00",
              "direction": "LONG", "entry_price": 2000, "exit_price": 2010, "stop_loss": 1995, "exit_reason": "TAKE_PROFIT_HIT"}

    class _Legacy:
        def __init__(self, data):
            self.__dict__.update(data)
    output = simulate([FundedOpportunity.from_source_trade(_Legacy(legacy), 1)])
    trade = output.trades[0]
    assert "gross_pnl" not in trade and "total_costs" not in output.summary
    assert not any(key in trade for key in ("intended_entry_price", "fill_entry_price", "intended_exit_price", "fill_exit_price"))
    assert trade["pnl"] == D(str(calculate_trade_pnl(2000, 2010, "LONG", "LOTS", None, 0.2, SPEC)["pnl"]))


def test_no_double_charge_between_source_and_funded():
    source = run(LONG_TP, LONG_SIGNAL, costs(), opportunity=True)
    source_trade = source.trades[0]
    assert source_trade.entry_price == 2000 and source_trade.fill_entry_price == pytest.approx(2000.30)
    output = simulate([FundedOpportunity.from_source_trade(source_trade, 1)], costs())
    trade = output.trades[0]
    lots = trade["calculated_lot_size"]
    gross = D(str(calculate_trade_pnl(2000, 2010, "LONG", "LOTS", None, float(lots), SPEC)["pnl"]))
    assert trade["gross_pnl"] == gross  # funded starts from intended prices, not source fills
    assert trade["total_cost"] == lots * (D("25") + D("5") + D("7"))  # charged exactly once
    assert trade["pnl"] == gross - trade["total_cost"]


def test_exit_reason_mapping():
    assert exit_kind_for_reason("SL") == "STOP" and exit_kind_for_reason("stop_loss_hit") == "STOP"
    assert exit_kind_for_reason("TAKE_PROFIT_HIT") == "TARGET"
    assert exit_kind_for_reason("END_OF_BACKTEST") == "MARKET" and exit_kind_for_reason("OPPOSITE_SIGNAL") == "MARKET"
    with pytest.raises(CostModelError):
        exit_kind_for_reason("SOURCE_EXIT")


def test_market_master_cost_defaults_schema():
    from pydantic import ValidationError

    from app.schemas.market_master import InstrumentUpdate, instrument_spec_errors

    update = InstrumentUpdate(default_spread_price=0.25, commission_per_lot_round_turn=7, historical_price_basis="bid")
    assert update.historical_price_basis == "BID"
    with pytest.raises(ValidationError):
        InstrumentUpdate(historical_price_basis="LAST")
    with pytest.raises(ValidationError):
        InstrumentUpdate(default_spread_price=-1)
    base = {"symbol": "XAUUSD", "tick_size": 0.01}
    assert instrument_spec_errors({**base, "default_spread_price": 0.25}) == []
    assert any("price units" in e for e in instrument_spec_errors({**base, "default_spread_price": 0.001}))

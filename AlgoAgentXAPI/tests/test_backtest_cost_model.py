from decimal import Decimal as D

import pytest

from app.services.trading.cost_model import (
    CostConfig,
    CostModelError,
    ExitLeg,
    calculate_trade_costs,
    entry_fill_price,
    exit_fill_price,
    stop_triggered,
    target_triggered,
)
from app.services.trading.pnl_engine import calculate_trade_pnl

# XAUUSD-like: 1 lot = 100 oz, tick 0.01 = 1 USD per lot.
XAU = {"quantity_mode": "LOTS", "tick_size": "0.01", "tick_value_per_lot": "1", "contract_size": "100"}
ZERO_CFG = CostConfig.build(price_basis="BID")
FULL = CostConfig.build(price_basis="BID", spread="0.25", slippage="0.05", commission_per_lot_round_turn="7")


def run(side, entry, exits, cfg=FULL, lots="1", spec=XAU):
    return calculate_trade_costs(side=side, intended_entry_price=entry, lots=lots, exits=exits, instrument_spec=spec, cost_config=cfg)


def assert_identity(r):
    assert r.net_pnl == r.gross_pnl - r.spread_cost - r.slippage_cost - r.commission_cost
    assert r.total_cost == r.spread_cost + r.slippage_cost + r.commission_cost


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
@pytest.mark.parametrize("kind,price", [("TARGET", "2010"), ("STOP", "1995"), ("MARKET", "2003.37")])
def test_zero_cost_matches_existing_pnl_engine(side, kind, price):
    r = run(side, "2000", [ExitLeg("0.37", kind, price)], cfg=ZERO_CFG, lots="0.37")
    legacy = calculate_trade_pnl(2000, float(price), side, "LOTS", None, 0.37, XAU)
    assert r.total_cost == 0
    assert r.net_pnl == r.gross_pnl
    assert r.fill_entry_price == D("2000")
    assert float(r.net_pnl) == pytest.approx(legacy["pnl"])


def test_zero_cost_accepts_any_price_basis():
    cfg = CostConfig.build(price_basis="UNKNOWN")
    assert run("LONG", "2000", [ExitLeg("1", "TARGET", "2001")], cfg=cfg).net_pnl == D("100")


def test_long_target_all_costs():
    r = run("LONG", "2000", [ExitLeg("1", "TARGET", "2010")])
    assert r.fill_entry_price == D("2000.30")
    assert (r.gross_pnl, r.spread_cost, r.slippage_cost, r.commission_cost) == (D("1000"), D("25"), D("5"), D("7"))
    assert r.net_pnl == D("963")
    assert_identity(r)


def test_long_stop_slips_on_exit():
    r = run("LONG", "2000", [ExitLeg("1", "STOP", "1995")])
    assert r.legs[0].fill_exit_price == D("1994.95")
    assert (r.gross_pnl, r.slippage_cost, r.net_pnl) == (D("-500"), D("10"), D("-542"))
    assert_identity(r)


def test_short_stop_and_target():
    stop = run("SHORT", "2000", [ExitLeg("1", "STOP", "2005")])
    assert stop.fill_entry_price == D("1999.95")
    assert stop.legs[0].fill_exit_price == D("2005.05")
    assert (stop.spread_cost, stop.slippage_cost, stop.net_pnl) == (D("0"), D("10"), D("-517"))
    target = run("SHORT", "2000", [ExitLeg("1", "TARGET", "1990")])
    assert (target.spread_cost, target.slippage_cost, target.net_pnl) == (D("0"), D("5"), D("988"))
    assert_identity(stop)
    assert_identity(target)


def test_short_market_exit_pays_spread():
    r = run("SHORT", "2000", [ExitLeg("1", "MARKET", "1990")])
    assert r.legs[0].fill_exit_price == D("1990.30")
    assert (r.gross_pnl, r.spread_cost, r.slippage_cost, r.net_pnl) == (D("1000"), D("25"), D("10"), D("958"))
    assert_identity(r)


@pytest.mark.parametrize("cfg,expected_cost", [
    (CostConfig.build(price_basis="BID", spread="0.25"), D("25")),
    (CostConfig.build(price_basis="BID", slippage="0.05"), D("5")),
    (CostConfig.build(price_basis="BID", commission_per_lot_round_turn="7"), D("7")),
])
def test_single_cost_components_long(cfg, expected_cost):
    r = run("LONG", "2000", [ExitLeg("1", "TARGET", "2010")], cfg=cfg)
    assert r.total_cost == expected_cost
    assert r.net_pnl == D("1000") - expected_cost


def test_partial_exit_commission_pro_rata():
    cfg = CostConfig.build(price_basis="BID", commission_per_lot_round_turn="7")
    r = run("LONG", "2000", [ExitLeg("0.5", "TARGET", "2010"), ExitLeg("0.5", "STOP", "2000")], cfg=cfg)
    assert [leg.commission_cost for leg in r.legs] == [D("3.5"), D("3.5")]
    assert (r.gross_pnl, r.commission_cost, r.net_pnl) == (D("500"), D("7"), D("493"))


def test_exit_lots_must_match_position():
    with pytest.raises(CostModelError):
        run("LONG", "2000", [ExitLeg("0.5", "TARGET", "2010")])
    with pytest.raises(CostModelError):
        run("LONG", "2000", [ExitLeg("0.7", "TARGET", "2010"), ExitLeg("0.7", "STOP", "1995")])


def test_short_stop_hit_only_because_of_spread():
    assert stop_triggered("SHORT", "2005", bid_high="2004.80", bid_low="2000", cfg=FULL)
    assert not stop_triggered("SHORT", "2005", bid_high="2004.80", bid_low="2000", cfg=ZERO_CFG)
    assert not stop_triggered("LONG", "1995", bid_high="2010", bid_low="1995.01", cfg=FULL)


def test_target_triggers_use_bid_for_long_and_ask_for_short():
    assert target_triggered("LONG", "2010", bid_high="2010", bid_low="2000", cfg=FULL)
    assert not target_triggered("SHORT", "1990", bid_high="2000", bid_low="1989.80", cfg=FULL)
    assert target_triggered("SHORT", "1990", bid_high="2000", bid_low="1989.75", cfg=FULL)


def test_fill_price_helpers():
    assert entry_fill_price("BUY", "2000", FULL) == D("2000.30")
    assert entry_fill_price("SELL", "2000", FULL) == D("1999.95")
    assert exit_fill_price("LONG", "TARGET", "2010", FULL) == D("2010")
    assert exit_fill_price("LONG", "MARKET", "2010", FULL) == D("2009.95")
    with pytest.raises(CostModelError):
        exit_fill_price("LONG", "LIMIT", "2010", FULL)


@pytest.mark.parametrize("basis", ["MID", "ASK", "UNKNOWN", ""])
def test_non_bid_basis_rejected_when_costs_nonzero(basis):
    with pytest.raises(CostModelError):
        CostConfig.build(price_basis=basis, spread="0.25")


@pytest.mark.parametrize("kwargs", [{"spread": "-0.1"}, {"slippage": "x"}, {"commission_per_lot_round_turn": None}, {"spread": "NaN"}])
def test_invalid_cost_values_rejected(kwargs):
    with pytest.raises(CostModelError):
        CostConfig.build(price_basis="BID", **kwargs)


@pytest.mark.parametrize("spec", [
    None,
    {"tick_size": "0.01", "tick_value_per_lot": "1"},
    {**XAU, "quantity_mode": "SHARES"},
    {**XAU, "tick_size": None},
    {**XAU, "tick_size": "0"},
    {**XAU, "tick_value_per_lot": "-1"},
    {**XAU, "tick_value_per_lot": ""},
])
def test_invalid_instrument_spec_rejected(spec):
    with pytest.raises(CostModelError):
        run("LONG", "2000", [ExitLeg("1", "TARGET", "2010")], spec=spec)


@pytest.mark.parametrize("side,lots,exits", [
    ("FLAT", "1", [ExitLeg("1", "TARGET", "2010")]),
    ("LONG", "0", [ExitLeg("1", "TARGET", "2010")]),
    ("LONG", "1", []),
    ("LONG", "1", [ExitLeg("1", "TARGET", "0")]),
])
def test_invalid_trade_input_rejected(side, lots, exits):
    with pytest.raises(CostModelError):
        run(side, "2000", exits, lots=lots)

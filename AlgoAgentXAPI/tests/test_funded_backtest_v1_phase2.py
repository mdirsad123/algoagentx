"""Funded Backtest V1 (Phase 2): single-phase validation with hand-calculated examples.

Instrument used throughout (same as the cost tests): XAUUSD, tick 0.01 worth $1 per lot,
so a 1.00 price move is $100 per lot and the standard 5.00 stop costs $500 per lot.
Account $10,000 unless stated. 1% risk = $100 = 0.20 lot on a 5.00 stop.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import pandas as pd
import pytest

from app.services.funded_backtest.phase_simulator import FundedPhaseSimulator
from app.services.funded_backtest.simulator import FundedBacktestSimulator, FundedOpportunity
from app.services.funded_backtest.snapshots import build_profile_snapshot
from app.services.funded_backtest.v1_rules import RulesIncompleteError, phase_rule_issues, resolve_phase_rules
from app.services.trading.cost_model import ExitLeg, calculate_trade_costs
from app.services.trading.cost_settings import build_cost_config

SPEC = {
    "symbol": "XAUUSD", "quantity_mode": "LOTS", "tick_size": 0.01, "tick_value_per_lot": 1.0, "pip_size": 0.01,
    "contract_size": 100, "min_lot": 0.01, "lot_step": 0.01, "max_lot": 100, "account_currency": "USD",
    "currency_symbol": "$", "asset_class": "FOREX",
}
COSTS = {"enabled": True, "price_basis": "BID", "spread_price": 0.25, "commission_per_lot_round_turn": 7.0,
         "slippage_price": 0.05, "slippage_on": "ENTRY_AND_STOP"}


def phase(**over):
    base = {"phase_number": 1, "phase_name": "Phase 1", "sequence": 1, "profit_target_pct": "0.10",
            "daily_drawdown_pct": "0.05", "daily_drawdown_mode": "STATIC_INITIAL_BALANCE",
            "max_drawdown_pct": "0.10", "max_drawdown_mode": "STATIC_INITIAL_BALANCE",
            "minimum_trading_days": 0, "qualifying_day_mode": "ANY_TRADE_DAY",
            "minimum_qualifying_day_profit_pct": None, "profit_target_required": True}
    return {**base, **over}


def profile(phases=None, **rules):
    rules_json = {"rule_timezone": "UTC", "daily_reset_time": "00:00", "profit_target_metric": "BALANCE", **rules}
    return {"challenge_type": "ONE_STEP", "account_size": "10000", "account_currency": "USD", "rules_json": {k: v for k, v in rules_json.items() if v is not None}}, (phases or [phase()])


def rules_for(phase_over=None, phase_number=None, **rule_over):
    prof, phases = profile([phase(**(phase_over or {}))], **rule_over)
    return resolve_phase_rules(prof, phases, phase_number)


def opp(n, start, minutes=30, *, result="TP", entry="2000", stop="1995", target="2010", exit_=None, side="LONG"):
    entry_d, stop_d, target_d = D(entry), D(stop), (None if target is None else D(target))
    if exit_ is None:
        exit_ = {"TP": target_d, "SL": stop_d}[result]
    return FundedOpportunity(source_trade_id=str(n), entry_time=start, exit_time=start + timedelta(minutes=minutes), side=side,
                             entry_price=entry_d, exit_price=D(str(exit_)), stop_loss=stop_d, target=target_d,
                             exit_type={"TP": "TAKE_PROFIT_HIT", "SL": "STOP_LOSS_HIT"}.get(result, "END_OF_BACKTEST"))


def at(day, hour, minute=0):
    return datetime(2026, 1, day, hour, minute, tzinfo=timezone.utc)


def sim(rules, opportunities, *, risk="0.01", buffer="0", spec=None, costs=None, range_start=None, end=None, **kw):
    return FundedPhaseSimulator().simulate(rules=rules, instrument_spec=dict(spec or SPEC), opportunities=opportunities,
                                           risk_mode="FIXED", fixed_risk_pct=risk, safety_buffer_pct=buffer,
                                           cost_settings=costs, range_start=range_start, historical_end_date=end, **kw)


def events(output, kind):
    return [e for e in output.events if e["event_type"] == kind]


# --------------------------------------------------------------------- 1. profile / phase loading

def test_01_profile_and_phase_loading():
    prof, _ = profile()
    phases = [phase(), phase(phase_number=2, phase_name="Phase 2", sequence=2, profit_target_pct="0.05")]
    assert resolve_phase_rules(prof, phases).phase_number == 1                      # default = first phase
    chosen = resolve_phase_rules(prof, phases, 2)
    assert chosen.phase_number == 2 and chosen.phase["profit_target_pct"] == "0.05"
    assert (chosen.rule_timezone, chosen.daily_reset_time, chosen.target_metric) == ("UTC", "00:00", "BALANCE")
    with pytest.raises(RulesIncompleteError) as missing_phase:
        resolve_phase_rules(prof, phases, 3)
    assert missing_phase.value.issues[0]["field"] == "phase_number"

    # Never guess: missing timezone, reset time and target metric are each reported.
    bare = {"challenge_type": "ONE_STEP", "account_size": "10000", "rules_json": {}}
    issues, _ = phase_rule_issues(bare, phases, None)
    assert {i["field"] for i in issues} == {"rules_json.rule_timezone", "rules_json.daily_reset_time", "rules_json.profit_target_metric"}
    # Ambiguous: legacy profile-level DD that disagrees with the phase.
    conflict, _ = profile(daily_drawdown_pct="0.04")
    issues, _ = phase_rule_issues(conflict, phases, 1)
    assert [i["field"] for i in issues] == ["rules_json.daily_drawdown_pct"]


def test_01b_profile_access_is_owner_or_template(monkeypatch):
    from app.api.v1 import funded_backtests as api

    async def schema_ready(db):   # isolate from the process-wide Phase 6 schema-readiness cache
        return True

    monkeypatch.setattr(api, "profile_version_schema_ready", schema_ready)
    captured = {}

    class FakeDB:
        async def execute(self, stmt):
            captured["sql"] = str(stmt.compile(compile_kwargs={"literal_binds": False}))
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    with pytest.raises(Exception):
        asyncio.run(api._load_profile(FakeDB(), uuid4(), {"user_id": str(uuid4()), "role": "USER"}))
    sql = captured["sql"].lower()
    assert "funded_account_profiles.user_id" in sql and "is_template is true" in sql and " or " in sql


# --------------------------------------------------------------------- 2. immutable snapshot

def test_02_run_uses_immutable_snapshot():
    from app.api.v1.funded_backtests import _rules_validation
    from app.schemas.funded_backtests import FundedRunRequest

    prof, phases = profile()
    snapshot = build_profile_snapshot(prof, phases, [])
    phases[0]["profit_target_pct"] = "0.50"            # the live profile is edited after the run was queued
    prof["rules_json"]["profit_target_metric"] = "EQUITY"
    rules = resolve_phase_rules(snapshot["profile"], snapshot["phases"])
    assert rules.phase["profit_target_pct"] == "0.10" and rules.target_metric == "BALANCE"
    payload = FundedRunRequest(profile_id=uuid4(), strategy_id="s", instrument_id=1, timeframe="5m", start_date=date(2026, 1, 1),
                               end_date=date(2026, 1, 31), risk_mode="FIXED", fixed_risk_pct="0.01")
    assert _rules_validation(snapshot, payload) == {"mode": "SINGLE_PHASE_V1", "complete": True, "issues": [], "phase_number": 1, "phase_name": "Phase 1"}


# --------------------------------------------------------------------- 3. daily DD and resets

def test_03_daily_reset_time_and_timezone_define_the_trading_day():
    # Reset 17:00 New York; a firm day D runs from D 17:00 to D+1 17:00 local (live-guard convention).
    # 21:00 UTC = 16:00 NY -> day of Jan 4; 23:00 UTC = 18:00 NY -> day of Jan 5. Same UTC date, two firm days.
    rules = rules_for({"daily_drawdown_mode": "START_OF_DAY_BALANCE", "profit_target_pct": "0.50"}, rule_timezone="America/New_York", daily_reset_time="17:00")
    out = sim(rules, [opp(1, at(5, 21), result="SL"), opp(2, at(5, 23), result="SL")])
    assert [d["trading_date"] for d in out.days] == [date(2026, 1, 4), date(2026, 1, 5)]
    assert out.days[1]["start_balance"] == D("9900")                      # 10,000 - 100
    assert out.trades[1]["daily_floor_after_trade"] == D("9900") * D("0.95")  # 9,405 from start-of-day balance
    assert out.summary["trading_days"] == 2


def test_03b_daily_capacity_pause_and_reset():
    # Static-initial daily allowance 3% = $300; base risk 2% = $200 (0.40 lot).
    rules = rules_for({"daily_drawdown_pct": "0.03", "profit_target_pct": "0.50"})
    out = sim(rules, [opp(1, at(5, 9), result="SL"), opp(2, at(5, 10), result="SL"), opp(3, at(5, 11)), opp(4, at(6, 9), result="SL")], risk="0.02")
    t1, t2, t3 = out.trades
    assert (t1["calculated_lot_size"], t1["pnl"]) == (D("0.4"), D("-200"))
    # Remaining 9,800 - 9,700 = $100 -> reduced to 0.20 lot; equity 9,700 equals the floor (breach is strictly below).
    assert (t2["calculated_lot_size"], t2["pnl"], t2["balance_after_trade"]) == (D("0.2"), D("-100"), D("9700"))
    assert out.summary["days_paused"] == 1 and len(events(out, "DAY_PAUSED")) == 1
    # Next day: floor 9,700 - 300 = 9,400; 2% of 9,700 = $194 -> 0.388 rounds DOWN to 0.38 lot = $190.
    assert t3["source_trade_id"] == "4" and t3["calculated_lot_size"] == D("0.38") and t3["actual_risk_amount"] == D("190")
    assert out.status == "INCOMPLETE" and out.final_balance == D("9510")


# --------------------------------------------------------------------- 4. max / trailing DD

def test_04_trailing_balance_floor_follows_closed_peak():
    rules = rules_for({"max_drawdown_pct": "0.05", "max_drawdown_mode": "TRAILING_BALANCE", "daily_drawdown_pct": "0.5", "profit_target_pct": "0.50"})
    out = sim(rules, [opp(1, at(5, 9)), opp(2, at(5, 10), result="SL"), opp(3, at(5, 11), result="SL"), opp(4, at(5, 12), result="SL"), opp(5, at(5, 13), result="SL")], risk="0.02")
    # +400 -> peak 10,400, floor 9,880. Then 0.41 lot (-205), 0.40 lot (-200), capped 0.23 lot (-115) = 9,880 exactly.
    assert [t["pnl"] for t in out.trades] == [D("400"), D("-205"), D("-200"), D("-115")]
    assert out.trades[-1]["max_floor_after_trade"] == D("9880") and out.final_balance == D("9880")
    assert out.summary["trades_rejected_insufficient_capacity"] == 1 and len(events(out, "ACCOUNT_CAPACITY_EXHAUSTED")) == 1
    assert out.status == "INCOMPLETE" and out.summary["incomplete_reason"] == "RISK_CAPACITY_EXHAUSTED"


@pytest.mark.parametrize("mode", ["TRAILING_EQUITY", "HIGH_WATER_MARK"])
def test_04b_trailing_equity_reserves_for_run_to_target_then_stop(mode):
    rules = rules_for({"max_drawdown_pct": "0.05", "max_drawdown_mode": mode, "daily_drawdown_pct": "0.5"})
    out = sim(rules, [opp(1, at(5, 9), result="SL")], risk="0.02")
    t = out.trades[0]
    # Capacity $500 / (1 + 0.95 x 2R) = $172.41 -> 0.34 lot ($170). Peak bound at target = 10,000 + 340.
    assert t["calculated_lot_size"] == D("0.34") and t["pnl"] == D("-170")
    assert D(out.summary["high_water_equity_bound"]) == D("10340")
    assert t["max_floor_after_trade"] == D("10340") * D("0.95") == D("9823")
    assert out.status != "BREACHED" and out.final_equity == D("9830")


def test_04c_static_max_drawdown_breach():
    rules = rules_for({"daily_drawdown_pct": "0.5", "max_drawdown_pct": "0.02"})
    gap = opp(1, at(5, 9), result="GAP", exit_="1985")   # gapped 10.00 beyond the stop
    out = sim(rules, [gap], risk="0.01")
    assert out.trades[0]["pnl"] == D("-300") and out.status == "BREACHED"
    assert out.summary["breach_rule"] == "MAX_DD" and "9700" in out.summary["breach_reason"]


# --------------------------------------------------------------------- 5. equity / balance accounting

def test_05_equity_balance_accounting():
    out = sim(rules_for(), [opp(1, at(5, 9)), opp(2, at(5, 10), result="SL")])
    t1, t2 = out.trades
    assert (t1["balance_before_trade"], t1["balance_after_trade"], t1["equity_after_trade"]) == (D("10000"), D("10200"), D("10200"))
    # 1% of 10,200 = $102 -> 0.20 lot -> stop-out -$100.
    assert t2["equity_before_trade"] == D("10200") and t2["balance_after_trade"] == t2["equity_after_trade"] == D("10100")
    assert out.final_balance == out.final_equity == D("10100")
    assert D(out.summary["worst_case_open_equity"]) == D("9900")      # first 0.2 lot open, at its stop
    assert D(out.summary["max_drawdown_amount"]) == D("100")            # 10,200 -> 10,100


# --------------------------------------------------------------------- 6. fixed base-risk sizing

def test_06_fixed_base_risk_on_current_balance():
    out = sim(rules_for(), [opp(1, at(5, 9)), opp(2, at(5, 10))])
    first, second = out.trades
    assert (first["requested_risk_amount"], first["calculated_lot_size"]) == (D("100"), D("0.2"))
    # 1% of 10,200 = $102 -> 0.204 rounds down to 0.20 lot ($100 at risk).
    assert (second["requested_risk_amount"], second["calculated_lot_size"], second["actual_risk_amount"]) == (D("102.00"), D("0.2"), D("100"))
    assert out.summary["risk_mode"] == "FIXED" and out.summary["trades_reduced_by_safety_limits"] == 0


# --------------------------------------------------------------------- 7. safety buffer

def test_07_safety_buffer_shrinks_capacity():
    # Daily allowance 2% = $200; buffer 50% leaves $100 of the requested $200.
    out = sim(rules_for({"daily_drawdown_pct": "0.02"}), [opp(1, at(5, 9), result="SL")], risk="0.02", buffer="0.5")
    t = out.trades[0]
    assert t["effective_risk_amount"] == D("100") and t["calculated_lot_size"] == D("0.2")
    assert out.summary["trades_reduced_by_safety_limits"] == 1
    assert events(out, "EFFECTIVE_RISK_REDUCED")[0]["metadata_json"]["limiting_rule"] == "DAILY_DD"


# --------------------------------------------------------------------- 8. existing exposure

def test_08_open_simulated_exposure_consumes_capacity():
    # A (09:00-12:00) holds $200 of risk; B opens at 10:00 with $300 daily allowance -> only $100 left.
    a = opp(1, at(5, 9), minutes=180, result="SL")
    b = opp(2, at(5, 10), minutes=60, result="SL")
    out = sim(rules_for({"daily_drawdown_pct": "0.03"}), [a, b], risk="0.02")
    by_id = {t["source_trade_id"]: t for t in out.trades}
    assert by_id["1"]["calculated_lot_size"] == D("0.4") and by_id["2"]["calculated_lot_size"] == D("0.2")
    assert out.final_balance == D("9700") and out.status != "BREACHED"


# --------------------------------------------------------------------- 9. lot step and min lot

def test_09_lot_step_rounds_down_and_min_lot_is_rejected():
    out = sim(rules_for(), [opp(1, at(5, 9), result="SL")], risk="0.0037")   # $37 -> 0.074 -> 0.07 lot
    assert out.trades[0]["calculated_lot_size"] == D("0.07") and out.trades[0]["actual_risk_amount"] == D("35")
    big_min = {**SPEC, "min_lot": 0.1, "lot_step": 0.01}
    out = sim(rules_for(), [opp(1, at(5, 9), result="SL")], risk="0.004", spec=big_min)  # $40 needs 0.08 < 0.10 minimum
    assert out.trades == [] and out.summary["rejection_reasons"] == {"MIN_LOT_EXCEEDS_SAFE_RISK": 1}
    assert out.final_balance == D("10000")


# --------------------------------------------------------------------- 10. trading costs

def test_10_costs_are_inside_the_risk_budget_and_reported():
    out = sim(rules_for(), [opp(1, at(5, 9), result="SL")], costs=COSTS)
    t = out.trades[0]
    cfg = build_cost_config(COSTS)
    per_lot = calculate_trade_costs(side="LONG", intended_entry_price="2000", lots=D("1"), exits=[ExitLeg(D("1"), "STOP", "1995")],
                                    instrument_spec=SPEC, cost_config=cfg).total_cost
    assert per_lot == D("42")                     # spread 25 + commission 7 + slippage 5 entry + 5 stop
    # 0.20 lot would lose 100 + 8.40 > 100, so size to 100 x 500/542 = 92.25 -> 0.18 lot.
    assert t["calculated_lot_size"] == D("0.18")
    assert -t["pnl"] == D("90") + D("0.18") * per_lot <= D("100")
    assert out.summary["total_costs"] == str(t["total_cost"]) and out.summary["total_swap_cost"] is None
    assert any("Swap" in a for a in out.summary["assumptions"])
    assert out.summary["trades_reduced_by_safety_limits"] == 1


# --------------------------------------------------------------------- 11. target and minimum days

def test_11_target_with_minimum_trading_days():
    rules = rules_for({"profit_target_pct": "0.02", "minimum_trading_days": 2})
    out = sim(rules, [opp(1, at(5, 9)), opp(2, at(6, 9)), opp(3, at(6, 10))])
    assert len(events(out, "TARGET_REACHED")) == 1 and len(events(out, "TARGET_PENDING_QUALIFICATION")) == 1
    assert out.status == "PASS_READY" and len(out.trades) == 2           # trade 3 never opens
    assert out.passed_at == at(6, 9, 30) and out.summary["trading_days"] == 2


def test_11b_min_profit_days_qualify_only_at_day_close():
    rules = rules_for({"profit_target_pct": "0.02", "minimum_trading_days": 2, "qualifying_day_mode": "MIN_PROFIT_DAY",
                       "minimum_qualifying_day_profit_pct": "0.005"})
    out = sim(rules, [opp(1, at(5, 9)), opp(2, at(6, 9)), opp(3, at(7, 9))])
    # Each +200 day beats the $50 threshold; day 2 qualifies when it closes (Jan 7 00:00 reset).
    assert out.status == "PASS_READY" and out.passed_at == at(7, 0)
    assert len(out.trades) == 2 and out.summary["qualifying_days"] == 2


# --------------------------------------------------------------------- 12. target pending vs pass ready

def test_12_target_pending_vs_pass_ready_vs_lost_target():
    pending = sim(rules_for({"profit_target_pct": "0.02", "minimum_trading_days": 3}), [opp(1, at(5, 9)), opp(2, at(6, 9), result="SL"), opp(3, at(6, 10))])
    assert pending.status == "TARGET_PENDING_QUALIFICATION"  # 10,301 >= 10,200 but only 2 of 3 days
    assert "PASS_READY" not in pending.summary["outcome_flags"]

    lost = sim(rules_for({"profit_target_pct": "0.02", "minimum_trading_days": 3}), [opp(1, at(5, 9)), opp(2, at(6, 9), result="SL"), opp(3, at(6, 10), result="SL")])
    assert lost.status == "INCOMPLETE" and lost.summary["target"]["reached_at"] is not None and lost.summary["target"]["currently_met"] is False

    ready = sim(rules_for({"profit_target_pct": "0.02"}), [opp(1, at(5, 9)), opp(2, at(5, 10))])
    assert ready.status == "PASS_READY"
    assert ready.summary["official_confirmation"] == "NOT_CONFIRMED"
    assert "OFFICIALLY_CONFIRMED_PASS" not in ready.summary["outcome_flags"]
    assert ready.summary["outcome_flags"] == ["TARGET_REACHED", "PASS_READY", "PHASE_TRANSITION_PENDING"]


def test_12b_equity_metric_is_explicit():
    rules = rules_for({"profit_target_pct": "0.02"}, profit_target_metric="EQUITY")
    out = sim(rules, [opp(1, at(5, 9))])
    assert out.status == "PASS_READY" and out.summary["target"]["metric"] == "EQUITY"


# --------------------------------------------------------------------- 13. breach and stop

def test_13_daily_breach_stops_new_entries():
    out = sim(rules_for(), [opp(1, at(5, 9), result="GAP", exit_="1985"), opp(2, at(5, 10)), opp(3, at(6, 9))], risk="0.02")
    # 0.40 lot gapped 15.00 = -600 -> 9,400 < daily floor 9,500.
    assert out.status == "BREACHED" and out.summary["breach_rule"] == "DAILY_DD"
    assert len(out.trades) == 1 and out.failed_at == at(5, 9, 30)
    assert out.trades[0]["rule_event"] == "BREACHED_DAILY_DD" and out.phases[0]["phase_status"] == "BREACHED"
    assert "Daily drawdown breached" in out.summary["stop_reason"]


# --------------------------------------------------------------------- 14. phase isolation

def test_14_one_phase_per_run_and_no_automatic_transition():
    prof, _ = profile()
    phases = [phase(daily_drawdown_pct="0.01"), phase(phase_number=2, phase_name="Phase 2", sequence=2, profit_target_pct="0.02")]
    rules = resolve_phase_rules(prof, phases, 2)
    out = sim(rules, [opp(1, at(5, 9)), opp(2, at(5, 10)), opp(3, at(5, 11)), opp(4, at(5, 12))])
    assert [p["phase_number"] for p in out.phases] == [2] and out.phases[0]["starting_balance"] == D("10000")
    assert out.summary["rules"]["daily_drawdown_pct"] == "0.05"          # phase-2 rules, not phase-1
    assert out.status == "PASS_READY" and len(out.trades) == 1 and out.current_phase == 2
    assert [e["event_type"] for e in out.events].count("PHASE_STARTED") == 1
    assert len(events(out, "PHASE_TRANSITION_PENDING")) == 1


# --------------------------------------------------------------------- 15. no historical missed signals

def test_15_missed_or_rejected_signals_never_execute_later():
    rules = rules_for({"daily_drawdown_pct": "0.03", "profit_target_pct": "0.50"})
    early = opp(0, at(4, 9))                       # before the selected range
    paused = opp(3, at(5, 11), minutes=24 * 60)    # rejected while the day is paused; exits the next day
    out = sim(rules, [early, opp(1, at(5, 9), result="SL"), opp(2, at(5, 10), result="SL"), paused, opp(4, at(6, 12))],
              risk="0.02", range_start=at(5, 0))
    assert out.summary["pre_range_opportunities_ignored"] == 1
    assert [t["source_trade_id"] for t in out.trades] == ["1", "2", "4"]
    assert out.summary["day_paused_rejections"] + out.summary["trades_rejected_insufficient_capacity"] >= 1


# --------------------------------------------------------------------- 16. conservative intrabar

def test_16_candle_touching_stop_and_target_exits_at_stop():
    from app.services.trading.runtime_config_service import normalize_runtime_config
    from engine.backtest_engine import BacktestParams, run_backtest_engine

    start = datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
    # Entry fills on the next candle's open; the candle after that touches both 1994 and 2011.
    rows = [(2000, 2000.5, 1999.5, 2000), (2000, 2000.5, 1999.5, 2000), (2000, 2011, 1994, 2005), (2005, 2006, 2004, 2005)]
    df = pd.DataFrame([{"Date": start + timedelta(minutes=5 * i), "Open": o, "High": h, "Low": l, "Close": c, "Volume": 1} for i, (o, h, l, c) in enumerate(rows)])

    class Signals:
        def __init__(self, data):
            self.df = data

        def generate(self):
            out = self.df.copy()
            out["Position"], out["strategy_stop_loss"], out["strategy_target"] = 0, float("nan"), float("nan")
            out.loc[0, ["Position", "strategy_stop_loss", "strategy_target"]] = [1, 1995, 2010]
            return out

    config = normalize_runtime_config({"risk": {"position_size_mode": "FIXED_LOT", "fixed_lot": 1, "initial_capital": 100000},
                                       "sl_tp": {"sl_mode": "STRATEGY_SUGGESTED", "use_strategy_suggested_sl": True, "rr_ratio": 2}})
    result = run_backtest_engine(df, Signals, {}, BacktestParams(initial_capital=100000, runtime_config=config, instrument_spec=dict(SPEC), opportunity_mode=True))
    trade = result.trades[0]
    assert trade.exit_price == 1995 and trade.exit_reason != "TAKE_PROFIT_HIT"
    funded = sim(rules_for(), [FundedOpportunity.from_source_trade(trade, 1)])
    assert funded.trades[0]["pnl"] < 0
    assert any("stop" in a.lower() and "candle" in a.lower() for a in funded.summary["assumptions"])


# --------------------------------------------------------------------- 17. standard backtest regression

def test_17_standard_backtest_and_legacy_paths_unchanged():
    from app.services.trading.runtime_config_service import normalize_runtime_config
    from engine.backtest_engine import BacktestParams, run_backtest_engine

    start = datetime(2026, 1, 5, 9, tzinfo=timezone.utc)
    rows = [(2000, 2000.5, 1999.5, 2000), (2000, 2001, 1999, 2000), (2005, 2010.5, 2004, 2010), (2000, 2000.5, 1999.5, 2000)]
    df = pd.DataFrame([{"Date": start + timedelta(minutes=5 * i), "Open": o, "High": h, "Low": l, "Close": c, "Volume": 1} for i, (o, h, l, c) in enumerate(rows)])

    class Signals:
        def __init__(self, data):
            self.df = data

        def generate(self):
            out = self.df.copy()
            out["Position"], out["strategy_stop_loss"], out["strategy_target"] = 0, float("nan"), float("nan")
            out.loc[0, ["Position", "strategy_stop_loss", "strategy_target"]] = [1, 1995, 2010]
            return out

    config = normalize_runtime_config({"risk": {"position_size_mode": "FIXED_LOT", "fixed_lot": 1, "initial_capital": 100000},
                                       "sl_tp": {"sl_mode": "STRATEGY_SUGGESTED", "use_strategy_suggested_sl": True, "rr_ratio": 2}})
    standard = run_backtest_engine(df, Signals, {}, BacktestParams(initial_capital=100000, runtime_config=config, instrument_spec=dict(SPEC)))
    assert len(standard.trades) == 1 and standard.trades[0].pnl == pytest.approx(1000) and standard.final_capital == pytest.approx(101000)
    # The legacy multi-phase simulator (INSTANT/payout path) is unchanged.
    legacy = FundedBacktestSimulator().simulate(initial_balance="10000", challenge_type="ONE_STEP", phases=[phase()], payout_config={}, risk_tiers=[],
                                                instrument_spec=dict(SPEC), opportunities=[opp(1, at(5, 9))], risk_mode="FIXED", fixed_risk_pct="0.01")
    assert legacy.trades[0]["pnl"] == D("200") and legacy.status == "INCOMPLETE"


# --------------------------------------------------------------------- 18. restart-safe execution and retrieval

def _run_row(status="RUNNING", summary=None, snapshot=None):
    return SimpleNamespace(id=uuid4(), status=status, summary_json=summary or {}, created_at=datetime.now(timezone.utc),
                           funded_profile_snapshot=snapshot, failure_reason=None)


def test_18_restart_safe_execution_and_report_retrieval(monkeypatch):
    from app.api.v1 import funded_backtests as api
    from app.schemas.funded_backtests import FundedRunRequest

    payload = FundedRunRequest(profile_id=uuid4(), strategy_id="s", instrument_id=1, timeframe="5m", start_date=date(2026, 1, 1),
                               end_date=date(2026, 1, 31), risk_mode="FIXED", fixed_risk_pct="0.01")

    class FakeDB:
        def __init__(self, run):
            self.run, self.commits, self.added = run, 0, []

        async def get(self, model, key):
            return self.run

        async def commit(self):
            self.commits += 1

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        def add(self, obj):
            self.added.append(obj)

        async def flush(self):
            for obj in self.added:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid4()

    # Redelivered task for a finished run: no re-execution, no credits, no writes.
    done = _run_row("PASS_READY", {"status": "PASS_READY"})
    db = FakeDB(done)
    res = asyncio.run(api._execute_funded_backtest_run(db, done.id, payload, "u"))
    assert db.commits == 0 and res["data"]["already_finished"] is True

    # Incomplete rules: blocked after the (cheap) reference/cost checks, before any credits are consumed.
    async def refs(db, payload, user):
        return SimpleNamespace(), SimpleNamespace(id="s", name="S"), SimpleNamespace(id=1, symbol="XAUUSD")

    async def quote(*a, **k):
        return {"credit_cost": 5}, None

    async def no_costs(*a, **k):
        return None

    async def consume(*a, **k):
        pytest.fail("credits consumed for a RULES_INCOMPLETE run")

    monkeypatch.setattr(api, "_validate_run_references", refs)
    monkeypatch.setattr(api, "build_funded_credit_quote", quote)
    monkeypatch.setattr(api, "_check_funded_trading_costs", no_costs)
    monkeypatch.setattr(api.BacktestService, "_instrument_to_spec", staticmethod(lambda inst: dict(SPEC)))
    monkeypatch.setattr(api.CreditManagementService, "consume_credits_for_backtest", consume)
    prof, phases = profile(profit_target_metric=None)
    blocked = _run_row(snapshot=build_profile_snapshot(prof, phases, []))
    db = FakeDB(blocked)
    asyncio.run(api._execute_funded_backtest_run(db, blocked.id, payload, "u"))
    assert blocked.status == "RULES_INCOMPLETE" and blocked.summary_json["credits_consumed"] == 0
    assert blocked.summary_json["rules_issues"][0]["field"] == "rules_json.profit_target_metric"

    # A worker that died mid-run (no heartbeat for longer than the window) becomes a terminal error.
    old = (datetime.now(timezone.utc) - timedelta(seconds=api.FUNDED_STALE_RUN_SECONDS + 60)).isoformat()
    stale = _run_row(summary={"execution_started_at": old, "execution_heartbeat_at": old})
    fresh = _run_row(summary={"execution_started_at": old, "execution_heartbeat_at": datetime.now(timezone.utc).isoformat()})
    assert api._stale_running_run(stale) and not api._stale_running_run(fresh)
    db = FakeDB(stale)
    assert asyncio.run(api._expire_stale_run(db, stale)) is True
    assert stale.status == "SIMULATION_ERROR" and stale.summary_json["error_code"] == "WORKER_INTERRUPTED" and db.commits == 1

    # Phase output persists with the existing tables and the summary is JSON-safe for retrieval.
    out = sim(rules_for({"profit_target_pct": "0.02"}), [opp(1, at(5, 9)), opp(2, at(5, 10))])
    target = _run_row()
    target.initial_capital = D("10000")
    db = FakeDB(target)
    asyncio.run(api._persist_output(db, target, out))
    kinds = {type(o).__name__ for o in db.added}
    assert {"FundedBacktestPhase", "FundedBacktestTrade", "FundedBacktestDailySnapshot", "FundedBacktestEvent"} <= kinds
    phase_row = next(o for o in db.added if type(o).__name__ == "FundedBacktestPhase")
    assert phase_row.phase_status == "PASS_READY" and len(phase_row.phase_status) <= 40
    assert all(len(o.event_type) <= 80 for o in db.added if type(o).__name__ == "FundedBacktestEvent")
    json.dumps(api._json_safe(out.summary))

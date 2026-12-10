"""Funded Backtest V1: deterministic single-phase simulation.

One run simulates exactly one challenge phase from the profile's account size. It
never moves to another phase or account on its own: reaching PASS_READY emits
PHASE_TRANSITION_PENDING and the user picks the next profile/phase manually.

Fidelity (stated in every report, never overstated):
* Trade level only. Opportunities come from the existing strategy engine on candle
  (OHLC) data; there is no tick path, and that engine resolves a candle touching
  both stop and target as a STOP (conservative).
* Floating P&L between entry and exit is unknown, so equity-based rules use
  conservative bounds: a position's worst case is its full loss at the stop
  (plus estimated costs); its best case is its P&L at the target.
* The source engine holds one position at a time. Overlapping opportunities are
  still accounted for (open risk consumes capacity), but multi-position equity is
  not reconstructed.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from app.services.live.funded_account_state_service import rule_date_for
from app.services.trading.cost_model import ExitLeg, calculate_trade_costs
from app.services.trading.cost_settings import costs_enabled, exit_kind_for_reason, validate_costs_for_execution
from app.services.trading.pnl_engine import calculate_trade_pnl
from app.services.trading.risk_engine import calculate_position_size

from . import FUNDED_RULE_ENGINE_VERSION
from .risk_policy import apply_effective_risk_guard, resolve_dynamic_risk
from .rule_engine import calculate_daily_floor, calculate_max_loss_floor, qualifies_trading_day, qualifying_profit_threshold
from .simulator import FundedOpportunity, SimulationOutput, _d, _dt, _json_num, _safe_div
from .v1_rules import (
    BREACHED, DAY_PAUSED, INCOMPLETE, OFFICIALLY_CONFIRMED_PASS, PASS_READY, PHASE_TRANSITION_PENDING,
    TARGET_PENDING_QUALIFICATION, TARGET_REACHED, PhaseRuleSet,
)

ZERO = Decimal("0")
ONE = Decimal("1")
PHASE_ENGINE_VERSION = "2.1.0-phase-v1"
TRAILING_EQUITY_MODES = {"TRAILING_EQUITY", "HIGH_WATER_MARK"}


@dataclass
class _Open:
    opp: FundedOpportunity
    index: int
    lots: Decimal | None
    quantity: Decimal | None
    quantity_mode: str
    stop_loss_amount: Decimal       # worst case incl. estimated costs
    actual_risk: Decimal            # price risk to the stop (sizing engine)
    favorable_bound: Decimal        # best-case floating P&L (target), for equity peaks
    balance_before: Decimal
    equity_before: Decimal
    entry_day: date
    requested_pct: Decimal
    effective_pct: Decimal
    requested_amount: Decimal
    effective_amount: Decimal
    tier_id: str | None
    tier_name: str
    risk_reason: str
    account_return: Decimal


class FundedPhaseSimulator:
    version = PHASE_ENGINE_VERSION

    def simulate(
        self,
        *,
        rules: PhaseRuleSet,
        instrument_spec: dict[str, Any],
        opportunities: Iterable[FundedOpportunity | Any],
        risk_mode: str = "FIXED",
        fixed_risk_pct: Any | None = None,
        risk_tiers: Iterable[dict[str, Any]] = (),
        safety_buffer_pct: Any = ZERO,
        configured_max_risk_pct: Any | None = None,
        cost_settings: dict[str, Any] | None = None,
        range_start: datetime | None = None,
        historical_end_date: date | None = None,
    ) -> SimulationOutput:
        phase = rules.phase
        tz_name, reset_text = rules.rule_timezone, rules.daily_reset_time
        tz = ZoneInfo(tz_name)
        hh, mm = (int(x) for x in reset_text.split(":"))
        reset_time = time(hh, mm)
        initial = rules.account_size
        mode = str(risk_mode or "FIXED").upper()
        if mode not in {"FIXED", "DYNAMIC"}:
            raise ValueError("risk_mode must be FIXED or DYNAMIC")
        if mode == "FIXED" and _d(fixed_risk_pct) <= 0:
            raise ValueError("fixed_risk_pct must be greater than 0 in FIXED mode")
        tiers = [dict(t) for t in risk_tiers if bool(t.get("is_active", True))]
        if mode == "DYNAMIC" and not tiers:
            raise ValueError("DYNAMIC risk mode requires active risk tiers")
        buffer = _d(safety_buffer_pct)
        if buffer < 0 or buffer >= 1:
            raise ValueError("safety_buffer_pct must be >= 0 and < 1")
        cost_cfg = validate_costs_for_execution(cost_settings, instrument_spec) if costs_enabled(cost_settings) else None

        daily_pct, daily_mode = _d(phase["daily_drawdown_pct"]), str(phase["daily_drawdown_mode"]).upper()
        max_pct, max_mode = _d(phase["max_drawdown_pct"]), str(phase["max_drawdown_mode"]).upper()
        target_required = bool(phase.get("profit_target_required", True))
        target_pct = None if phase.get("profit_target_pct") is None else _d(phase.get("profit_target_pct"))
        target_amount = None if target_pct is None else initial * target_pct
        target_value = None if target_amount is None else initial + target_amount
        min_days = int(phase.get("minimum_trading_days") or 0)
        q_mode = str(phase.get("qualifying_day_mode") or "ANY_TRADE_DAY").upper()
        q_min_pct = phase.get("minimum_qualifying_day_profit_pct")
        phase_number = rules.phase_number
        phase_name = phase.get("phase_name") or f"Phase {phase_number}"

        normalized = [o if isinstance(o, FundedOpportunity) else FundedOpportunity.from_source_trade(o, i) for i, o in enumerate(opportunities, start=1)]
        normalized.sort(key=lambda x: (x.entry_time, x.exit_time, x.source_trade_id))
        pre_range = 0
        if range_start is not None:
            start = _dt(range_start)
            kept = [o for o in normalized if o.entry_time >= start]
            pre_range = len(normalized) - len(kept)
            normalized = kept

        # Entries and exits as one chronological stream. At equal timestamps exits
        # come first (they free capacity); a zero-duration trade exits after its entry.
        stream: list[tuple[datetime, int, int, str]] = []
        for i, opp in enumerate(normalized):
            stream.append((opp.entry_time, 1, i, "ENTRY"))
            stream.append((opp.exit_time, 2 if opp.exit_time == opp.entry_time else 0, i, "EXIT"))
        stream.sort(key=lambda x: (x[0], x[1], x[2]))

        balance = equity = initial
        hw_balance = hw_equity = initial
        status = "RUNNING"
        outcome_flags: list[str] = []
        events: list[dict[str, Any]] = []
        trades: list[dict[str, Any]] = []
        days: list[dict[str, Any]] = []
        open_positions: dict[int, _Open] = {}
        rejections: dict[str, int] = {}
        reduced = 0
        rejected_capacity = 0
        day_paused_rejections = 0
        paused_days = 0
        wins = losses = 0
        gross_profit = gross_loss = ZERO
        cost_totals = {"gross": ZERO, "spread": ZERO, "commission": ZERO, "slippage": ZERO}
        actual_risks: list[Decimal] = []
        requested_pcts: list[Decimal] = []
        effective_pcts: list[Decimal] = []
        max_dd_amount = max_dd_pct = ZERO
        worst_daily_amount = worst_daily_pct = ZERO
        worst_case_equity = initial
        trading_days = qualifying_days = 0
        target_reached_at = None
        target_pending_flagged = False
        pass_ready_at = None
        breach_rule = breach_reason = None
        failed_at = None
        capacity_exhausted_flagged = False
        overnight_warnings = 0
        sod_estimated_days = 0
        day: dict[str, Any] | None = None

        def ev(ts, kind, title, **meta):
            events.append({"event_timestamp": _dt(ts), "event_type": kind, "event_title": title, "message": title,
                           "metadata_json": {"phase_number": phase_number, **meta}})

        def flag(name):
            if name not in outcome_flags:
                outcome_flags.append(name)

        def open_risk() -> Decimal:
            return sum((p.stop_loss_amount for p in open_positions.values()), ZERO)

        def open_favorable() -> Decimal:
            return sum((p.favorable_bound for p in open_positions.values()), ZERO)

        def daily_floor() -> Decimal:
            return calculate_daily_floor(daily_mode, initial_balance=initial, start_balance=day["start_balance"],
                                         start_equity=day["start_equity"], drawdown_pct=daily_pct)

        def max_floor() -> Decimal:
            return calculate_max_loss_floor(max_mode, initial_balance=initial, high_water_balance=hw_balance,
                                            high_water_equity=hw_equity, drawdown_pct=max_pct)

        def reset_moment(key: date) -> datetime:
            return datetime.combine(key, reset_time, tzinfo=tz).astimezone(timezone.utc)

        def new_day(key: date) -> dict[str, Any]:
            nonlocal sod_estimated_days
            # Start-of-day equity with open positions is unknown: take the best case
            # (all open positions at target), which gives the higher, stricter floor.
            estimated = bool(open_positions)
            sod_estimated_days += int(estimated)
            sod_equity = balance + open_favorable()
            return {"trading_date": key, "start_balance": balance, "start_equity": sod_equity, "sod_equity_estimated": estimated,
                    "end_balance": balance, "end_equity": balance, "day_pnl": ZERO, "peak_equity": sod_equity, "low_equity": sod_equity,
                    "trades_count": 0, "trades_closed": 0, "winning_trades": 0, "losing_trades": 0, "paused": False,
                    "state": "RUNNING", "failure_reason": None, "last_timestamp": None}

        def finalize_day():
            nonlocal day, trading_days, qualifying_days
            if day is None:
                return
            pnl = day["end_balance"] - day["start_balance"]
            qualifies = qualifies_trading_day(day_closed_profit=pnl, trades_count=day["trades_count"], account_size=initial,
                                              mode=q_mode, minimum_profit_pct=q_min_pct)
            threshold = qualifying_profit_threshold(initial, q_min_pct) if q_mode == "MIN_PROFIT_DAY" and q_min_pct is not None else ZERO
            trading_days += int(day["trades_count"] > 0)
            qualifying_days += int(bool(qualifies))
            dd_amount = max(ZERO, day["start_equity"] - day["low_equity"])
            row = {**day, "phase_number": phase_number, "day_pnl": pnl, "day_return_pct": _safe_div(pnl, day["start_balance"]),
                   "daily_drawdown_amount": dd_amount, "daily_drawdown_pct": _safe_div(dd_amount, day["start_equity"]),
                   "qualifying_day": bool(qualifies), "qualifying_profit_threshold": threshold, "consistency_pct": None,
                   "state": day["state"] if day["state"] != "RUNNING" else (DAY_PAUSED if day["paused"] else status)}
            if qualifies:
                ev(day["last_timestamp"] or reset_moment(day["trading_date"]), "QUALIFYING_DAY_RECORDED", "Qualifying trading day recorded", trading_date=str(day["trading_date"]))
            days.append(row)
            day = None

        def day_requirement_met(include_open_day: bool) -> tuple[bool, int]:
            if q_mode == "MIN_PROFIT_DAY":
                count = qualifying_days  # decided only when a day closes
            else:
                count = trading_days + (1 if include_open_day and day is not None and day["trades_count"] > 0 else 0)
            return count >= min_days, count

        def target_met() -> bool:
            if not target_required:
                return True
            # Both metrics are evaluated only while flat, where equity == balance. Intra-trade
            # floating touches of an EQUITY target are not observable at trade level.
            value = balance if rules.target_metric == "BALANCE" else equity
            return target_value is not None and value >= target_value

        def evaluate_pass(ts) -> bool:
            nonlocal status, pass_ready_at, target_pending_flagged
            if status != "RUNNING" or open_positions or not target_met():
                return False
            ok, count = day_requirement_met(include_open_day=True)
            if not ok:
                if not target_pending_flagged and target_required:
                    target_pending_flagged = True
                    ev(ts, "TARGET_PENDING_QUALIFICATION", "Profit target met; waiting for minimum trading/qualifying days",
                       days_completed=count, days_required=min_days, qualifying_mode=q_mode)
                return False
            status = PASS_READY
            pass_ready_at = ts
            flag(PASS_READY)
            flag(PHASE_TRANSITION_PENDING)
            ev(ts, "PASS_READY", "Phase requirements calculated as met (not an official firm confirmation)",
               balance=_json_num(balance), target_value=_json_num(target_value), days_completed=count)
            ev(ts, "PHASE_TRANSITION_PENDING", "Select the next account, profile and phase manually; no phase or broker login is changed automatically")
            ev(ts, "SIMULATION_STOPPED", "New entries stopped: phase is pass-ready")
            return True

        def roll_to(ts: datetime):
            nonlocal day
            key = rule_date_for(ts, tz_name, reset_text)
            if day is not None and day["trading_date"] == key:
                return
            if day is not None:
                closed_key = day["trading_date"]
                finalize_day()
                evaluate_pass(reset_moment(closed_key + timedelta(days=1)))
            if status == "RUNNING":
                day = new_day(key)

        ev(normalized[0].entry_time if normalized else datetime.now(timezone.utc), "PHASE_STARTED", f"{phase_name} started",
           starting_balance=_json_num(initial), rule_timezone=tz_name, daily_reset_time=reset_text, profit_target_metric=rules.target_metric)

        for ts, _, idx, kind in stream:
            if status != "RUNNING":
                break
            opp = normalized[idx]
            roll_to(ts)
            if status != "RUNNING":
                break

            if kind == "ENTRY":
                def reject(reason: str, title: str, **meta):
                    rejections[reason] = rejections.get(reason, 0) + 1
                    ev(ts, "TRADE_REJECTED", title, source_trade_id=opp.source_trade_id, reason=reason, **meta)

                if day["paused"]:
                    day_paused_rejections += 1
                    reject(DAY_PAUSED, "Entry skipped: daily loss capacity exhausted until the next reset")
                    continue
                d_floor, m_floor = daily_floor(), max_floor()
                held = open_risk()
                remaining_daily = equity - d_floor - held
                remaining_max = equity - m_floor - held
                rr = None
                if opp.target is not None and opp.entry_price != opp.stop_loss:
                    rr = abs(opp.target - opp.entry_price) / abs(opp.entry_price - opp.stop_loss)
                if max_mode in TRAILING_EQUITY_MODES:
                    # A trailing-equity floor follows the best floating peak. Reserve for the
                    # worst path: run to the target (raising the floor), then reverse to the stop.
                    remaining_max -= (ONE - max_pct) * open_favorable()
                    if rr is not None:
                        remaining_max = remaining_max / (ONE + (ONE - max_pct) * rr)
                if mode == "FIXED":
                    requested = _d(fixed_risk_pct)
                    tier_id, tier_name, reason_text = None, "FIXED", "Fixed base risk"
                    account_return = _safe_div(balance - initial, initial)
                else:
                    decision = resolve_dynamic_risk(initial, balance, tiers)
                    requested, tier_id, tier_name, reason_text = decision.requested_risk_percentage, decision.selected_tier_id, decision.selected_tier_name or "DYNAMIC", decision.reason
                    account_return = decision.account_return_percentage
                guard = apply_effective_risk_guard(current_balance=balance, requested_risk_percentage=requested,
                                                   remaining_daily_capacity=max(ZERO, remaining_daily), remaining_max_capacity=max(ZERO, remaining_max),
                                                   configured_max_risk=configured_max_risk_pct or requested, safety_buffer_percentage=buffer)
                requested_pcts.append(requested)
                budget = guard.effective_risk_amount
                daily_limited = guard.limiting_rule == "DAILY_DD"
                if budget <= 0:
                    rejected_capacity += 1
                    if daily_limited:
                        day["paused"] = True
                        paused_days += 1
                        flag(DAY_PAUSED)
                        ev(ts, "DAY_PAUSED", "Daily loss capacity exhausted; entries paused until the next daily reset", daily_floor=_json_num(d_floor), equity=_json_num(equity))
                    elif not capacity_exhausted_flagged:
                        capacity_exhausted_flagged = True
                        ev(ts, "ACCOUNT_CAPACITY_EXHAUSTED", "Maximum-loss capacity exhausted; entries cannot be sized safely", max_floor=_json_num(m_floor), equity=_json_num(equity))
                    reject("INSUFFICIENT_CAPACITY", "Entry rejected: no funded loss capacity remains", limiting_rule=guard.limiting_rule)
                    continue

                sized = self._size(opp, balance, budget, instrument_spec, cost_cfg)
                if sized["status"] != "OK":
                    rejected_capacity += 1
                    if daily_limited and sized["reason"] == "MIN_LOT_EXCEEDS_SAFE_RISK":
                        day["paused"] = True
                        paused_days += 1
                        flag(DAY_PAUSED)
                        ev(ts, "DAY_PAUSED", "Remaining daily capacity cannot fund a minimum-size trade; entries paused until the next daily reset", allowed_risk_amount=_json_num(budget))
                    reject(sized["reason"], sized["message"], allowed_risk_amount=_json_num(budget), min_lot=instrument_spec.get("min_lot"))
                    continue
                effective_amount = sized["stop_loss_amount"]
                effective_pct = _safe_div(effective_amount, balance)
                if guard.effective_risk_amount < guard.requested_risk_amount or sized["cost_resized"]:
                    reduced += 1
                    ev(ts, "EFFECTIVE_RISK_REDUCED", "Risk reduced by funded safety limits", source_trade_id=opp.source_trade_id,
                       requested_risk_amount=_json_num(guard.requested_risk_amount), allowed_risk_amount=_json_num(budget),
                       limiting_rule=guard.limiting_rule or ("TRADING_COSTS" if sized["cost_resized"] else None))
                effective_pcts.append(effective_pct)
                favorable = ZERO
                if opp.target is not None:
                    favorable = max(ZERO, self._gross(opp, opp.target, sized, instrument_spec) or ZERO)
                worst_case_equity = min(worst_case_equity, equity - held - sized["stop_loss_amount"])
                open_positions[idx] = _Open(
                    opp=opp, index=idx, lots=sized["lots"], quantity=sized["quantity"], quantity_mode=sized["quantity_mode"],
                    stop_loss_amount=sized["stop_loss_amount"], actual_risk=sized["actual_risk"], favorable_bound=favorable,
                    balance_before=balance, equity_before=equity, entry_day=day["trading_date"],
                    requested_pct=requested, effective_pct=effective_pct, requested_amount=guard.requested_risk_amount,
                    effective_amount=effective_amount, tier_id=tier_id, tier_name=tier_name, risk_reason=reason_text, account_return=account_return,
                )
                day["trades_count"] += 1
                continue

            # EXIT
            pos = open_positions.pop(idx, None)
            if pos is None:
                continue  # entry was rejected; a skipped signal is never executed later
            trade_costs = None
            if cost_cfg is not None:
                trade_costs = calculate_trade_costs(side=opp.side, intended_entry_price=opp.entry_price, lots=pos.lots,
                                                    exits=[ExitLeg(pos.lots, exit_kind_for_reason(opp.exit_type), opp.exit_price)],
                                                    instrument_spec=instrument_spec, cost_config=cost_cfg)
                pnl = trade_costs.net_pnl
                gross = trade_costs.gross_pnl
                cost_totals["gross"] += trade_costs.gross_pnl
                cost_totals["spread"] += trade_costs.spread_cost
                cost_totals["commission"] += trade_costs.commission_cost
                cost_totals["slippage"] += trade_costs.slippage_cost
            else:
                gross = self._gross(opp, opp.exit_price, {"lots": pos.lots, "quantity": pos.quantity, "quantity_mode": pos.quantity_mode}, instrument_spec)
                if gross is None:
                    raise ValueError(f"Funded PnL could not be calculated for source trade {opp.source_trade_id}")
                pnl = gross
            before_balance = balance
            balance += pnl
            equity = balance  # trade-level: open positions' floating P&L is not reconstructed
            peak_bound = before_balance + max(pos.favorable_bound, gross, ZERO)
            hw_balance = max(hw_balance, balance)
            hw_equity = max(hw_equity, balance, peak_bound if max_mode in TRAILING_EQUITY_MODES else balance)
            day["end_balance"] = balance
            day["end_equity"] = equity
            day["peak_equity"] = max(day["peak_equity"], equity)
            day["low_equity"] = min(day["low_equity"], equity)
            day["day_pnl"] += pnl
            day["trades_closed"] += 1
            day["winning_trades"] += int(pnl > 0)
            day["losing_trades"] += int(pnl < 0)
            day["last_timestamp"] = opp.exit_time
            if pnl > 0:
                wins += 1
                gross_profit += pnl
            elif pnl < 0:
                losses += 1
                gross_loss += -pnl
            actual_risks.append(pos.actual_risk)
            if pos.entry_day != day["trading_date"] and pnl >= 0:
                # Spanned a reset and closed without loss: the stop was never realised, but the
                # open risk could not have been checked against the new day's floor at entry.
                if equity - pnl - pos.stop_loss_amount < daily_floor():
                    overnight_warnings += 1
                    ev(opp.exit_time, "OVERNIGHT_RISK_WARNING", "An open position's stop would have breached the next day's daily floor", source_trade_id=opp.source_trade_id)

            d_floor, m_floor = daily_floor(), max_floor()
            daily_dd = max(ZERO, day["start_equity"] - equity)
            daily_dd_pct = _safe_div(daily_dd, day["start_equity"])
            dd = max(ZERO, hw_equity - equity)
            dd_pct = _safe_div(dd, hw_equity)
            max_dd_amount, max_dd_pct = max(max_dd_amount, dd), max(max_dd_pct, dd_pct)
            worst_daily_amount, worst_daily_pct = max(worst_daily_amount, daily_dd), max(worst_daily_pct, daily_dd_pct)
            rule_event = None
            if equity < d_floor:
                breach_rule, rule_event = "DAILY_DD", "BREACHED_DAILY_DD"
                breach_reason = f"Daily drawdown breached: equity {equity} fell below daily floor {d_floor} ({daily_mode})"
            elif equity < m_floor:
                breach_rule, rule_event = "MAX_DD", "BREACHED_MAX_DD"
                basis = " (conservative trailing-equity peak bound)" if max_mode in TRAILING_EQUITY_MODES and hw_equity > hw_balance else ""
                breach_reason = f"Maximum drawdown breached: equity {equity} fell below maximum-loss floor {m_floor} ({max_mode}){basis}"
            trade_row = {
                "source_trade_id": opp.source_trade_id, "trade_number": len(trades) + 1, "phase_number": phase_number,
                "entry_time": opp.entry_time, "exit_time": opp.exit_time, "side": opp.side, "entry_price": opp.entry_price,
                "exit_price": opp.exit_price, "stop_loss": opp.stop_loss, "target": opp.target, "rr_ratio": opp.rr_ratio, "exit_type": opp.exit_type,
                "balance_before_trade": pos.balance_before, "equity_before_trade": pos.equity_before, "account_return_pct_before_trade": pos.account_return,
                "selected_risk_tier_id": pos.tier_id, "selected_risk_tier_name": pos.tier_name, "requested_risk_pct": pos.requested_pct,
                "effective_risk_pct": pos.effective_pct, "requested_risk_amount": pos.requested_amount, "effective_risk_amount": pos.effective_amount,
                "actual_risk_amount": pos.actual_risk, "quantity_mode": pos.quantity_mode, "calculated_lot_size": pos.lots, "calculated_quantity": pos.quantity,
                "pnl": pnl, "r_multiple": _safe_div(pnl, pos.actual_risk), "balance_after_trade": balance, "equity_after_trade": equity,
                "daily_pnl_after_trade": day["day_pnl"], "daily_dd_pct_used": daily_dd_pct, "max_dd_pct_used": dd_pct,
                "qualifying_day_state": "PENDING_DAY_CLOSE", "consistency_contribution": None, "rule_event": rule_event,
                "account_state_after_trade": BREACHED if rule_event else status, "risk_reason": pos.risk_reason,
                "daily_floor_after_trade": d_floor, "max_floor_after_trade": m_floor,
            }
            if trade_costs is not None:
                trade_row.update({
                    "gross_pnl": trade_costs.gross_pnl, "spread_cost": trade_costs.spread_cost, "commission_cost": trade_costs.commission_cost,
                    "slippage_cost": trade_costs.slippage_cost, "total_cost": trade_costs.total_cost,
                    "intended_entry_price": trade_costs.intended_entry_price, "fill_entry_price": trade_costs.fill_entry_price,
                    "intended_exit_price": trade_costs.legs[0].intended_exit_price if trade_costs.legs else None,
                    "fill_exit_price": trade_costs.legs[0].fill_exit_price if trade_costs.legs else None,
                })
            trades.append(trade_row)
            if rule_event:
                status = BREACHED
                failed_at = opp.exit_time
                flag(BREACHED)
                day["state"] = BREACHED
                day["failure_reason"] = breach_reason
                ev(failed_at, "PHASE_BREACHED", "Funded rule breached", reason=breach_reason, breach_rule=breach_rule, trade_number=trade_row["trade_number"])
                ev(failed_at, "SIMULATION_STOPPED", "New entries stopped: account breached")
                break
            if target_required and target_value is not None and not open_positions and target_met() and target_reached_at is None:
                target_reached_at = opp.exit_time
                flag(TARGET_REACHED)
                ev(opp.exit_time, "TARGET_REACHED", "Profit target reached (calculated, not officially confirmed)",
                   metric=rules.target_metric, value=_json_num(balance), target_value=_json_num(target_value))
            evaluate_pass(opp.exit_time)

        range_end = (datetime.combine(historical_end_date, time.max, tzinfo=timezone.utc) if historical_end_date
                     else (trades[-1]["exit_time"] if trades else datetime.now(timezone.utc)))
        if day is not None:
            finalize_day()
        if status == "RUNNING":
            evaluate_pass(range_end)
        incomplete_reason = None
        if status == "RUNNING":
            if target_required and target_met():
                status = TARGET_PENDING_QUALIFICATION
                flag(TARGET_PENDING_QUALIFICATION)
            else:
                status = INCOMPLETE
                if not trades:
                    incomplete_reason = "NO_TRADES"
                elif capacity_exhausted_flagged:
                    incomplete_reason = "RISK_CAPACITY_EXHAUSTED"
                else:
                    incomplete_reason = "REQUIREMENTS_NOT_MET_BEFORE_RANGE_END"
        end_time = failed_at or pass_ready_at or range_end
        ok_days, day_count = day_requirement_met(include_open_day=False)

        phase_row = {
            "phase_number": phase_number, "phase_name": phase_name, "starting_at": normalized[0].entry_time if normalized else None,
            "starting_balance": initial, "target_pct": target_pct, "target_amount": target_amount,
            "target_reached": target_reached_at is not None, "target_reached_at": target_reached_at,
            "trading_days": trading_days, "qualifying_days": qualifying_days, "maximum_drawdown": max_dd_amount,
            "worst_daily_drawdown": worst_daily_amount, "status": status, "phase_status": status,
            "ending_at": end_time, "ending_balance": balance, "passed_at": pass_ready_at,
            "failed_at": failed_at, "failure_reason": breach_reason,
        }
        stop_reason = {
            PASS_READY: "Target and minimum-day requirements calculated as met; entries stopped awaiting manual phase selection.",
            BREACHED: breach_reason,
            TARGET_PENDING_QUALIFICATION: "Profit target held at range end but minimum trading/qualifying days were not completed.",
            INCOMPLETE: f"Historical range ended before requirements were met ({incomplete_reason}).",
        }[status]
        n = len(trades)
        total_costs = cost_totals["spread"] + cost_totals["commission"] + cost_totals["slippage"]
        progress = ONE if target_amount in (None, ZERO) else min(ONE, max(ZERO, balance - initial) / target_amount)
        summary = {
            "status": status,
            "simulation_mode": "SINGLE_PHASE_V1",
            "outcome_flags": outcome_flags,
            "official_confirmation": "NOT_CONFIRMED",
            "official_confirmation_note": f"{OFFICIALLY_CONFIRMED_PASS} can only come from the prop firm; simulations never produce it.",
            "phase_number": phase_number, "phase_name": phase_name,
            "stop_reason": stop_reason, "breach_rule": breach_rule, "breach_reason": breach_reason,
            "incomplete_reason": incomplete_reason, "zero_trade_reason": "NO_TRADES" if n == 0 else None,
            "initial_balance": _json_num(initial), "final_balance": _json_num(balance), "final_equity": _json_num(equity),
            "net_pnl": _json_num(balance - initial), "return_pct": _json_num(_safe_div(balance - initial, initial)),
            "target": {
                "required": target_required, "metric": rules.target_metric, "target_pct": _json_num(target_pct),
                "target_amount": _json_num(target_amount), "target_value": _json_num(target_value),
                "progress_pct": _json_num(progress), "reached_at": target_reached_at.isoformat() if target_reached_at else None,
                "currently_met": bool(target_met()),
            },
            "target_reached_at": target_reached_at.isoformat() if target_reached_at else None,
            "pass_ready_at": pass_ready_at.isoformat() if pass_ready_at else None,
            "rules": rules.as_json(),
            "daily_drawdown": {"pct": _json_num(daily_pct), "mode": daily_mode, "limit_amount_at_start": _json_num(initial * daily_pct)},
            "max_drawdown": {"pct": _json_num(max_pct), "mode": max_mode, "limit_amount_at_start": _json_num(initial * max_pct),
                             "final_floor": _json_num(calculate_max_loss_floor(max_mode, initial_balance=initial, high_water_balance=hw_balance, high_water_equity=hw_equity, drawdown_pct=max_pct))},
            "max_drawdown_amount": _json_num(max_dd_amount), "max_drawdown_pct": _json_num(max_dd_pct),
            "worst_daily_drawdown_amount": _json_num(worst_daily_amount), "worst_daily_drawdown_pct": _json_num(worst_daily_pct),
            "worst_case_open_equity": _json_num(worst_case_equity),
            "high_water_balance": _json_num(hw_balance), "high_water_equity_bound": _json_num(hw_equity),
            "trading_days": trading_days, "qualifying_days": qualifying_days, "minimum_trading_days": min_days,
            "qualifying_day_mode": q_mode, "day_requirement_met": ok_days, "days_toward_requirement": day_count,
            "calendar_days": ((end_time.date() - normalized[0].entry_time.date()).days + 1) if normalized else 0,
            "total_trades": n, "wins": wins, "losses": losses,
            "win_rate": _json_num(Decimal(wins) / Decimal(n) if n else ZERO),
            "profit_factor": _json_num(gross_profit / gross_loss) if gross_loss > 0 else None,
            "average_r": _json_num(sum((_d(t["r_multiple"]) for t in trades), ZERO) / n) if n else _json_num(ZERO),
            "risk_mode": mode, "fixed_risk_pct": _json_num(_d(fixed_risk_pct)) if mode == "FIXED" else None,
            "safety_buffer_pct": _json_num(buffer), "configured_max_risk_pct": _json_num(_d(configured_max_risk_pct)) if configured_max_risk_pct is not None else None,
            "average_requested_risk_pct": _json_num(sum(requested_pcts, ZERO) / len(requested_pcts)) if requested_pcts else None,
            "average_effective_risk_pct": _json_num(sum(effective_pcts, ZERO) / len(effective_pcts)) if effective_pcts else None,
            "minimum_actual_risk_amount": _json_num(min(actual_risks)) if actual_risks else None,
            "maximum_actual_risk_amount": _json_num(max(actual_risks)) if actual_risks else None,
            "trades_reduced_by_safety_limits": reduced, "risk_reductions_count": reduced,
            "trades_rejected_insufficient_capacity": rejected_capacity, "day_paused_rejections": day_paused_rejections,
            "days_paused": paused_days, "rejection_reasons": rejections,
            "skipped_unsafe_opportunities": rejected_capacity + day_paused_rejections,
            "opportunities_considered": len(normalized), "pre_range_opportunities_ignored": pre_range,
            "overnight_risk_warnings": overnight_warnings, "start_of_day_equity_estimated_days": sod_estimated_days,
            "engine_version": self.version, "rule_engine_version": FUNDED_RULE_ENGINE_VERSION,
            "rule_timezone": tz_name, "daily_reset_time": reset_text, "breach_operator": "<",
            "drawdown_evaluation_mode": "TRADE_LEVEL",
            "overlapping_position_policy": "SOURCE_ENGINE_SINGLE_POSITION",
            "progress": {"target": float(progress), "minimum_days": 1.0 if min_days == 0 else min(1.0, day_count / min_days)},
            "assumptions": self._assumptions(cost_cfg, cost_settings, max_mode, daily_mode),
            "limitations": self._limitations(),
        }
        if cost_cfg is not None:
            summary.update({
                "gross_pnl": _json_num(cost_totals["gross"]), "total_spread_cost": _json_num(cost_totals["spread"]),
                "total_commission_cost": _json_num(cost_totals["commission"]), "total_slippage_cost": _json_num(cost_totals["slippage"]),
                "total_swap_cost": None, "total_costs": _json_num(total_costs), "avg_cost_per_trade": _json_num(_safe_div(total_costs, Decimal(n))),
                "cost_model": dict(cost_settings or {}),
            })
        ev(end_time, "SIMULATION_COMPLETED", "Funded phase simulation completed", status=status)
        return SimulationOutput(
            status=status, final_balance=balance, final_equity=equity, current_phase=phase_number,
            passed_at=pass_ready_at, failed_at=failed_at, failure_reason=breach_reason,
            trades=trades, days=days, phases=[phase_row], events=events, summary=summary,
        )

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _gross(opp: FundedOpportunity, price: Decimal, sized: dict, spec: dict) -> Decimal | None:
        result = calculate_trade_pnl(
            entry_price=float(opp.entry_price), exit_price=float(price), side=opp.side,
            quantity_mode=str(sized.get("quantity_mode") or spec.get("quantity_mode") or "LOTS").upper(),
            quantity=None if sized.get("quantity") is None else float(sized["quantity"]),
            lot_size=None if sized.get("lots") is None else float(sized["lots"]), instrument_spec=spec,
        )
        return None if result.get("status") != "OK" else _d(result.get("pnl"))

    @staticmethod
    def _stop_cost(opp: FundedOpportunity, lots: Decimal, spec: dict, cost_cfg) -> Decimal:
        if cost_cfg is None or lots is None or lots <= 0:
            return ZERO
        costs = calculate_trade_costs(side=opp.side, intended_entry_price=opp.entry_price, lots=lots,
                                      exits=[ExitLeg(lots, "STOP", opp.stop_loss)], instrument_spec=spec, cost_config=cost_cfg)
        return costs.total_cost

    def _size(self, opp: FundedOpportunity, balance: Decimal, budget: Decimal, spec: dict, cost_cfg) -> dict[str, Any]:
        """Lots rounded down to the step; a stop-out incl. estimated costs must fit the budget."""
        cost_resized = False
        target_budget = budget
        for _ in range(3):
            # Pass the budget itself as capital at 100% (exact Decimal strings): a float
            # percentage of the balance can land a hair under the budget and drop a lot step.
            sizing = calculate_position_size(entry_price=opp.entry_price, stop_loss=opp.stop_loss, capital=target_budget,
                                             risk_percent=ONE, instrument_spec=spec,
                                             position_size_mode="RISK_BASED", side=opp.side)
            if sizing.get("status") == "REJECTED":
                return {"status": "REJECTED", "reason": "MIN_LOT_EXCEEDS_SAFE_RISK" if "minimum" in str(sizing.get("rejected_reason") or "").lower() else "SIZING_REJECTED",
                        "message": f"Entry rejected: {sizing.get('rejected_reason')}"}
            lots = None if sizing.get("final_lot_size") is None else _d(sizing.get("final_lot_size"))
            quantity = None if sizing.get("final_quantity") is None else _d(sizing.get("final_quantity"))
            actual = _d(sizing.get("actual_risk_amount"))
            stop_total = actual + self._stop_cost(opp, lots, spec, cost_cfg)
            if actual > 0 and stop_total <= budget:
                return {"status": "OK", "lots": lots, "quantity": quantity, "actual_risk": actual, "stop_loss_amount": stop_total,
                        "quantity_mode": str(sizing.get("quantity_mode") or spec.get("quantity_mode") or "LOTS").upper(), "cost_resized": cost_resized}
            if bool(sizing.get("min_lot_fallback_applied")) or actual <= 0:
                return {"status": "REJECTED", "reason": "MIN_LOT_EXCEEDS_SAFE_RISK",
                        "message": "Entry rejected: broker minimum lot would exceed the funded safe risk budget"}
            # Costs push a stop-out over budget: scale the price-risk budget down and re-round.
            per_lot = actual / lots if lots else ZERO
            cost_per_lot = (stop_total - actual) / lots if lots else ZERO
            if per_lot <= 0:
                break
            target_budget = budget * per_lot / (per_lot + cost_per_lot)
            cost_resized = True
        return {"status": "REJECTED", "reason": "INSUFFICIENT_CAPACITY", "message": "Entry rejected: costs leave no safe position size"}

    @staticmethod
    def _assumptions(cost_cfg, cost_settings, max_mode, daily_mode) -> list[str]:
        items = [
            "Market data is OHLC candles; results are not tick-accurate.",
            "When one candle touches both stop and target, the source engine takes the stop (conservative).",
            "Realized P&L counts toward the firm trading day of the exit; a trading day is a day with at least one entry.",
            "Position size uses fixed base risk on the current balance, reduced to fit daily/max loss capacity after the safety buffer, and rounded down to the lot step.",
            "Entries whose minimum lot would exceed the safe risk budget are rejected, never rounded up.",
            "Rejected or paused signals are never executed later.",
        ]
        if cost_cfg is not None:
            s = cost_settings or {}
            items.append(f"Costs: spread {s.get('spread_price')} (price), commission {s.get('commission_per_lot_round_turn')} per lot round turn, slippage {s.get('slippage_price')} on {s.get('slippage_on')}; a stop-out including estimated costs must fit the risk budget.")
        else:
            items.append("Trading costs disabled: spread, commission and slippage are zero in this run.")
        items.append("Swap/overnight financing is not modelled (no swap data); it is reported as not included rather than estimated.")
        if max_mode in TRAILING_EQUITY_MODES:
            items.append("Trailing-equity peak is bounded conservatively at each trade's target profit; sizing reserves for a run to target followed by a stop-out.")
        if daily_mode == "START_OF_DAY_EQUITY":
            items.append("Start-of-day equity with a position open across the reset is taken at its best case (target), which gives the stricter floor.")
        return items

    @staticmethod
    def _limitations() -> list[str]:
        return [
            "Trade-level simulation: floating equity between entry and exit is not reconstructed; equity is exact only while flat.",
            "The strategy engine holds one position at a time; multi-position accuracy is not claimed.",
            "An EQUITY profit target is only evaluated while flat, so an intra-trade touch is not detected.",
            "PASS_READY is a calculation, not an official prop-firm confirmation.",
            "No automatic phase or account transition: the next phase must be selected manually.",
        ]

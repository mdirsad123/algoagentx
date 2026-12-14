"""Funded V1 Phase 4: account-level target / breach / day-pause lifecycle.

Evaluated once per VERIFIED broker balance/equity snapshot, inside the same locked transaction as
record_verified_broker_snapshot (O(1): no history scans, no per-deployment loops). Every rule comes
from the frozen profile/phase snapshot on the account state row; nothing here invents a rule:

* Breach: verified equity at/below the daily-loss floor or the maximum-loss floor (static or
  trailing, per the frozen mode) => BREACHED, terminal. The exact rule, threshold, measured value
  and timestamp are recorded. A breached account never unlocks automatically.
* DAY_PAUSED: equity is still above every floor, but the remaining DAILY capacity after counted
  open/reserved risk is exhausted and is the binding limit (the Phase 2 simulator's day pause).
  Entries are blocked until a verified snapshot establishes the next funded day's baseline. It is
  never used for an actual floor breach.
* Target: profit_target_metric (BALANCE|EQUITY, profile rules_json) >= initial size x (1 + phase
  profit_target_pct). Qualification: minimum_trading_days counted by qualifying_day_mode
  (ANY_TRADE_DAY counts days with a newly observed broker position; MIN_PROFIT_DAY counts closed
  funded days whose closed-balance profit reached the threshold).
    target met, qualification met         => PASS_READY (locked; protection flattens the account)
    target met, qualification not yet met  => TARGET_PENDING_QUALIFICATION (entries still allowed)
    target met, qualification not defined  => TARGET_REACHED (locked; protection flattens; manual)
  None of these is an official pass. OFFICIALLY_CONFIRMED_PASS is set only by confirm_official_pass,
  an explicit user action; PHASE_TRANSITION_PENDING only by start_phase_transition. No phase, profile
  or broker account is ever changed or created here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from ...db.models.funded_live import ENTRY_ALLOWED_STATUSES, EVALUATED_STATUSES

DAILY_RESET_MODES = ("STATIC_INITIAL_BALANCE", "START_OF_DAY_BALANCE", "START_OF_DAY_EQUITY")
TRAILING_MODES = ("TRAILING_BALANCE", "TRAILING_EQUITY", "HIGH_WATER_MARK")
QUALIFYING_MODES = ("ANY_TRADE_DAY", "MIN_PROFIT_DAY")
PROTECTION_TRIGGER_STATUSES = ("BREACHED", "PASS_READY", "TARGET_REACHED")
_PCT_Q = Decimal("0.000001")


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def _s(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def entries_allowed(status: str | None) -> bool:
    return str(status or "") in ENTRY_ALLOWED_STATUSES


# --------------------------------------------------------------------------- rule views


@dataclass(frozen=True)
class Breach:
    rule: str          # DAILY_DRAWDOWN | MAX_DRAWDOWN | TRAILING_DRAWDOWN
    mode: str
    threshold: Decimal
    measured: Decimal
    metric: str = "EQUITY"

    @property
    def trigger(self) -> str:
        return f"{self.rule}_BREACH"

    @property
    def reason(self) -> str:
        label = "daily-loss" if self.rule == "DAILY_DRAWDOWN" else "max-loss"
        return (f"{self.rule} ({self.mode}): verified {self.metric.lower()} {_s(self.measured)} at or below "
                f"{label} floor {_s(self.threshold)}")


def detect_breach(state, equity: Decimal, daily_floor: Decimal | None) -> Breach | None:
    """Max-loss first (the stricter, permanent rule), then the daily floor. Equity includes floating P&L."""
    rules = state.phase_rules_snapshot or {}
    max_floor = _dec(state.max_loss_floor)
    if max_floor is not None and equity <= max_floor:
        mode = str(state.max_drawdown_mode or rules.get("max_drawdown_mode") or "").upper()
        return Breach("TRAILING_DRAWDOWN" if mode in TRAILING_MODES else "MAX_DRAWDOWN", mode, max_floor, equity)
    if daily_floor is not None and equity <= daily_floor:
        from .funded_daily_rule import daily_mode
        return Breach("DAILY_DRAWDOWN", daily_mode(getattr(state, "profile_snapshot", None), rules.get("daily_drawdown_mode")),
                      daily_floor, equity)
    return None


def target_rules(state) -> dict[str, Any]:
    phase = state.phase_rules_snapshot or {}
    profile_rules = ((state.profile_snapshot or {}).get("profile") or {}).get("rules_json") or {}
    required = bool(phase.get("profit_target_required", True))
    out: dict[str, Any] = {"required": required, "evaluable": False, "metric": None, "pct": None, "value": None, "issue": None}
    if not required:
        return out
    pct = _dec(phase.get("profit_target_pct"))
    metric = str(profile_rules.get("profit_target_metric") or "").upper()
    if pct is None or pct <= 0:
        out["issue"] = "Phase profit_target_pct is not defined"
        return out
    if metric not in ("BALANCE", "EQUITY"):
        out["issue"] = "Profile rules_json.profit_target_metric (BALANCE or EQUITY) is not defined"
        return out
    initial = Decimal(str(state.initial_account_size))
    out.update(evaluable=True, metric=metric, pct=pct, value=initial + initial * pct)
    return out


def qualification_rules(state) -> dict[str, Any]:
    phase = state.phase_rules_snapshot or {}
    out: dict[str, Any] = {"evaluable": False, "minimum_trading_days": None, "mode": None,
                           "minimum_qualifying_day_profit_pct": None, "issue": None}
    raw_days = phase.get("minimum_trading_days")
    try:
        min_days = None if raw_days is None else int(raw_days)
    except (TypeError, ValueError):
        min_days = None
    mode = str(phase.get("qualifying_day_mode") or "ANY_TRADE_DAY").upper()
    if min_days is None or min_days < 0:
        out["issue"] = "Phase minimum_trading_days is not defined"
        return out
    if mode not in QUALIFYING_MODES:
        out["issue"] = f"Unsupported qualifying_day_mode {mode}"
        return out
    min_pct = _dec(phase.get("minimum_qualifying_day_profit_pct"))
    if mode == "MIN_PROFIT_DAY" and min_pct is None:
        out["issue"] = "minimum_qualifying_day_profit_pct is required for MIN_PROFIT_DAY"
        return out
    out.update(evaluable=True, minimum_trading_days=min_days, mode=mode, minimum_qualifying_day_profit_pct=min_pct)
    return out


def qualification_progress(state) -> dict[str, Any]:
    q = qualification_rules(state)
    days = int(state.qualifying_days or 0) if q["mode"] == "MIN_PROFIT_DAY" else int(state.trading_days or 0)
    met = bool(q["evaluable"]) and days >= int(q["minimum_trading_days"] or 0)
    return {**{k: _s(v) if isinstance(v, Decimal) else v for k, v in q.items()}, "days_completed": days, "met": met}


def daily_reset_allowed(state) -> bool:
    """A day pause may reset only if the frozen rules define a per-day resetting daily drawdown."""
    rules = state.phase_rules_snapshot or {}
    return (str(rules.get("daily_drawdown_mode") or "").upper() in DAILY_RESET_MODES
            and bool(state.rule_timezone) and bool(state.daily_reset_time))


# --------------------------------------------------------------------------- trading-day accounting


def note_trading_day(state, day: date) -> bool:
    """Record that a NEW broker position was observed on funded day `day` (idempotent per day)."""
    if state.phase_started_at is None or (state.last_trading_day is not None and day <= state.last_trading_day):
        return False
    state.last_trading_day = day
    state.trading_days = int(state.trading_days or 0) + 1
    qualification = dict(state.qualification_json or {})
    traded = set(str(x) for x in (qualification.get("traded_rule_dates") or []) if x)
    traded.add(day.isoformat())
    qualification["traded_rule_dates"] = sorted(traded)
    q = qualification_rules(state)
    if q["mode"] != "MIN_PROFIT_DAY":
        state.qualifying_days = state.trading_days
        qualified = set(str(x) for x in (qualification.get("qualifying_rule_dates") or []) if x)
        qualified.add(day.isoformat())
        qualification["qualifying_rule_dates"] = sorted(qualified)
    state.qualification_json = qualification
    return True


def close_funded_day(state, closing_day: date | None, closing_balance: Decimal | None) -> dict[str, Any] | None:
    """At a verified day rollover: decide whether the closed day qualified (MIN_PROFIT_DAY only)."""
    q = qualification_rules(state)
    if closing_day is None or q["mode"] != "MIN_PROFIT_DAY" or not q["evaluable"]:
        return None
    start = _dec(state.daily_baseline_balance)
    qualification = dict(state.qualification_json or {})
    known_traded = set(str(x) for x in (qualification.get("traded_rule_dates") or []) if x)
    traded = state.last_trading_day == closing_day or closing_day.isoformat() in known_traded
    known_qualified = set(str(x) for x in (qualification.get("qualifying_rule_dates") or []) if x)
    if start is None or closing_balance is None:
        return None
    profit = closing_balance - start
    threshold = Decimal(str(state.initial_account_size)) * q["minimum_qualifying_day_profit_pct"]
    qualifies = traded and profit >= threshold
    if qualifies and closing_day.isoformat() not in known_qualified:
        state.qualifying_days = int(state.qualifying_days or 0) + 1
        known_qualified.add(closing_day.isoformat())
    qualification["qualifying_rule_dates"] = sorted(known_qualified)
    record = {"day": closing_day.isoformat(), "traded": traded, "closed_profit": _s(profit),
              "threshold": _s(threshold), "qualified": qualifies}
    state.qualification_json = {**qualification, "last_closed_day": record}
    return record


# --------------------------------------------------------------------------- snapshot evaluation


@dataclass
class Transition:
    event_type: str | None = None
    outcome: str | None = None
    protection_trigger: str | None = None
    protection_reason: str | None = None
    notifications: list[tuple[str, str, str, str]] = field(default_factory=list)  # (type, severity, title, message)
    detail: dict[str, Any] = field(default_factory=dict)


def _lock(state, reason: str, at: datetime) -> None:
    state.lock_reason, state.locked_at = reason, state.locked_at or at


def evaluate_snapshot(state, *, balance: Decimal, equity: Decimal, at: datetime, rolled: bool,
                      daily_floor: Decimal | None) -> Transition:
    """Apply the lifecycle rules to an already-updated state row. Caller holds the row lock."""
    out = Transition()
    t = target_rules(state)
    if t["evaluable"]:
        measured = balance if t["metric"] == "BALANCE" else equity
        initial = Decimal(str(state.initial_account_size))
        gain = t["value"] - initial
        state.target_metric, state.target_value = t["metric"], t["value"]
        state.target_progress_pct = ((measured - initial) / gain * 100).quantize(_PCT_Q) if gain > 0 else None
    if state.status not in EVALUATED_STATUSES:
        return out

    breach = detect_breach(state, equity, daily_floor)
    if breach is not None:
        state.status, state.breached_at = "BREACHED", at
        state.breach_rule, state.breach_reason = breach.rule, breach.reason
        state.breach_threshold, state.breach_measured_value, state.breach_metric = breach.threshold, breach.measured, breach.metric
        state.lock_reason, state.locked_at = breach.reason, at
        out.event_type, out.outcome = "ACCOUNT_BREACHED", "BREACHED"
        out.protection_trigger, out.protection_reason = breach.trigger, breach.reason
        title = {"DAILY_DRAWDOWN": "Funded daily drawdown breached"}.get(breach.rule, "Funded maximum drawdown breached")
        out.notifications.append((f"FUNDED_{breach.rule}_BREACH", "critical", title,
                                  f"{breach.reason}. The account is locked permanently for this phase; "
                                  "all positions are being closed and pending entry orders cancelled."))
        out.detail.update(breach_rule=breach.rule, breach_threshold=_s(breach.threshold),
                          breach_measured_value=_s(breach.measured), breach_at=at.isoformat())
        return out

    if state.status == "DAY_PAUSED":
        if not (rolled and daily_reset_allowed(state) and state.day_paused_rule_date != state.daily_rule_date):
            return out
        # Verified new funded day: the new baseline is already on the row.
        state.status, state.lock_reason, state.locked_at = "ACTIVE", None, None
        state.day_paused_at = state.day_paused_rule_date = None
        out.event_type, out.outcome = "DAY_PAUSE_RESET", "UPDATED"
        out.detail["day_pause_reset_for"] = _s(state.daily_rule_date)

    if state.status in ENTRY_ALLOWED_STATUSES and t["required"] and t["evaluable"]:
        measured = balance if t["metric"] == "BALANCE" else equity
        q = qualification_progress(state)
        if measured >= t["value"]:
            state.target_reached_at = state.target_reached_at or at
            target_text = f"{t['metric'].lower()} {_s(measured)} >= target {_s(t['value'])}"
            if not q["evaluable"]:
                state.status = "TARGET_REACHED"
                _lock(state, f"TARGET_REACHED: {target_text}; qualification cannot be evaluated ({q['issue']})", at)
                out.event_type, out.outcome = "TARGET_REACHED", "TARGET_REACHED"
                out.protection_trigger, out.protection_reason = "TARGET_REACHED", state.lock_reason
                out.notifications.append(("FUNDED_TARGET_REACHED", "warning", "Funded profit target reached",
                                          f"{target_text}. Qualification rules are incomplete ({q['issue']}), so the "
                                          "account is locked and flattened; check the firm portal manually."))
            elif q["met"]:
                state.status, state.pass_ready_at = "PASS_READY", at
                _lock(state, f"PASS_READY: {target_text}; {q['days_completed']}/{q['minimum_trading_days']} days", at)
                out.event_type, out.outcome = "PASS_READY", "PASS_READY"
                out.protection_trigger, out.protection_reason = "PASS_READY", state.lock_reason
                out.notifications.append(("FUNDED_PASS_READY", "success", "Funded phase pass-ready (not official)",
                                          f"{target_text} and {q['days_completed']}/{q['minimum_trading_days']} "
                                          "qualifying days. New entries are blocked and the account is being "
                                          "flattened. This is a calculation, not the firm's official decision: "
                                          "confirm the pass in the firm portal, then confirm it here."))
            elif state.status == "ACTIVE":
                state.status = "TARGET_PENDING_QUALIFICATION"
                out.event_type, out.outcome = "TARGET_PENDING_QUALIFICATION", "TARGET_PENDING_QUALIFICATION"
                out.notifications.append(("FUNDED_TARGET_PENDING_QUALIFICATION", "info",
                                          "Funded target reached; qualification pending",
                                          f"{target_text}, but {q['days_completed']}/{q['minimum_trading_days']} "
                                          f"{'qualifying' if q['mode'] == 'MIN_PROFIT_DAY' else 'trading'} days are "
                                          "complete. Trading continues; nothing is closed."))
            out.detail.update(target_value=_s(t["value"]), target_measured=_s(measured), qualification=q)
        elif state.status == "TARGET_PENDING_QUALIFICATION":
            state.status = "ACTIVE"
            out.event_type, out.outcome = "TARGET_PENDING_CLEARED", "UPDATED"
            out.detail.update(target_value=_s(t["value"]), target_measured=_s(measured))

    if state.status in ENTRY_ALLOWED_STATUSES and daily_reset_allowed(state) and daily_floor is not None:
        held = (_dec(state.open_exposure_risk) or Decimal("0")) + (_dec(state.reserved_risk) or Decimal("0"))
        max_floor = _dec(state.max_loss_floor)
        daily_cap = equity - daily_floor - held
        max_cap = None if max_floor is None else equity - max_floor - held
        if daily_cap <= 0 and (max_cap is None or daily_cap <= max_cap):
            state.status, state.day_paused_at, state.day_paused_rule_date = "DAY_PAUSED", at, state.daily_rule_date
            state.lock_reason, state.locked_at = (f"DAY_PAUSED: daily loss capacity exhausted (equity {_s(equity)}, "
                                                  f"daily floor {_s(daily_floor)}, counted open risk {_s(held)}); "
                                                  "entries resume after the next verified daily reset"), at
            out.event_type, out.outcome = "DAY_PAUSED", "DAY_PAUSED"
            out.notifications.append(("FUNDED_DAY_PAUSED", "warning", "Funded entries paused for today",
                                      state.lock_reason + ". This is not a breach; open positions keep their stops."))
    return out


# --------------------------------------------------------------------------- manual confirmations


class LifecycleActionError(ValueError):
    pass


def confirm_official_pass(state, *, user_id: Any, protection_status: str | None, note: str | None,
                          now: datetime | None = None) -> None:
    """Explicit user confirmation that the FIRM officially passed the phase. Nothing else changes."""
    now = now or datetime.now(timezone.utc)
    if state.status not in ("PASS_READY", "TARGET_REACHED"):
        raise LifecycleActionError(f"Only a PASS_READY or TARGET_REACHED account can be confirmed (status {state.status})")
    if protection_status != "VERIFIED_FLAT":
        raise LifecycleActionError("The account must be verified flat before the official pass can be confirmed")
    state.status, state.official_pass_confirmed_at = "OFFICIALLY_CONFIRMED_PASS", now
    state.official_pass_confirmed_by = user_id
    state.official_pass_note = (note or "").strip()[:2000] or None
    state.passed_at = state.passed_at or now


def start_phase_transition(state, *, now: datetime | None = None) -> None:
    """Record that the user is setting up the next phase manually. Creates and assigns nothing."""
    now = now or datetime.now(timezone.utc)
    if state.status != "OFFICIALLY_CONFIRMED_PASS":
        raise LifecycleActionError("Confirm the official pass before starting the phase transition")
    state.status, state.phase_transition_pending_at = "PHASE_TRANSITION_PENDING", now

"""Funded Backtest V1: explicit rule resolution for single-phase simulation.

V1 never guesses firm rules. Everything the phase simulator needs is read from
the run's immutable profile snapshot; anything missing or ambiguous is reported
as RULES_INCOMPLETE and the run is blocked before credits are consumed.

New profile-level keys live in ``FundedAccountProfile.rules_json`` (JSONB, so no
schema migration is needed):

* ``rule_timezone``        IANA zone the firm uses for its trading day.
* ``daily_reset_time``     ``HH:MM`` local time at which the firm's day resets.
* ``profit_target_metric`` ``BALANCE`` (closed P&L) or ``EQUITY`` (incl. floating).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TARGET_METRICS = ("BALANCE", "EQUITY")
DAILY_DD_MODES = ("STATIC_INITIAL_BALANCE", "START_OF_DAY_BALANCE", "START_OF_DAY_EQUITY")
MAX_DD_MODES = ("STATIC_INITIAL_BALANCE", "TRAILING_BALANCE", "TRAILING_EQUITY", "HIGH_WATER_MARK")
QUALIFYING_MODES = ("ANY_TRADE_DAY", "MIN_PROFIT_DAY")
_RESET_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

# Run outcomes (FundedBacktestRun.status for V1 phase runs).
RULES_INCOMPLETE = "RULES_INCOMPLETE"
PASS_READY = "PASS_READY"
TARGET_PENDING_QUALIFICATION = "TARGET_PENDING_QUALIFICATION"
BREACHED = "BREACHED"
INCOMPLETE = "INCOMPLETE"
# Milestones/flags. A simulation can never produce OFFICIALLY_CONFIRMED_PASS: only the
# prop firm confirms a pass. The constant exists so reports can say so explicitly.
TARGET_REACHED = "TARGET_REACHED"
DAY_PAUSED = "DAY_PAUSED"
PHASE_TRANSITION_PENDING = "PHASE_TRANSITION_PENDING"
OFFICIALLY_CONFIRMED_PASS = "OFFICIALLY_CONFIRMED_PASS"

V1_OUTCOMES = (PASS_READY, TARGET_PENDING_QUALIFICATION, BREACHED, INCOMPLETE, RULES_INCOMPLETE)


class RulesIncompleteError(ValueError):
    def __init__(self, issues: list[dict[str, str]]):
        self.issues = issues
        super().__init__("; ".join(f"{i['field']}: {i['message']}" for i in issues) or "Funded rules incomplete")


@dataclass(frozen=True)
class PhaseRuleSet:
    phase: dict[str, Any]
    phase_number: int
    account_size: Decimal
    rule_timezone: str
    daily_reset_time: str
    target_metric: str

    def as_json(self) -> dict[str, Any]:
        return {
            "phase_number": self.phase_number,
            "phase_name": self.phase.get("phase_name"),
            "account_size": str(self.account_size),
            "rule_timezone": self.rule_timezone,
            "daily_reset_time": self.daily_reset_time,
            "profit_target_metric": self.target_metric,
            "profit_target_pct": _s(self.phase.get("profit_target_pct")),
            "profit_target_required": bool(self.phase.get("profit_target_required", True)),
            "daily_drawdown_pct": _s(self.phase.get("daily_drawdown_pct")),
            "daily_drawdown_mode": self.phase.get("daily_drawdown_mode"),
            "max_drawdown_pct": _s(self.phase.get("max_drawdown_pct")),
            "max_drawdown_mode": self.phase.get("max_drawdown_mode"),
            "minimum_trading_days": int(self.phase.get("minimum_trading_days") or 0),
            "qualifying_day_mode": self.phase.get("qualifying_day_mode") or "ANY_TRADE_DAY",
            "minimum_qualifying_day_profit_pct": _s(self.phase.get("minimum_qualifying_day_profit_pct")),
        }


def _s(value):
    return None if value is None else str(value)


def _dec(value) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def validate_rules_json_keys(rules: dict[str, Any] | None) -> list[str]:
    """Shape errors for the V1 keys when present (used by profile create/update)."""
    rules = rules or {}
    errors: list[str] = []
    tz = rules.get("rule_timezone")
    if tz not in (None, ""):
        try:
            ZoneInfo(str(tz))
        except (ZoneInfoNotFoundError, ValueError):
            errors.append(f"rule_timezone '{tz}' is not a valid IANA timezone")
    reset = rules.get("daily_reset_time")
    if reset not in (None, "") and not _RESET_RE.match(str(reset)):
        errors.append("daily_reset_time must be HH:MM (24h)")
    metric = rules.get("profit_target_metric")
    if metric not in (None, "") and str(metric).upper() not in TARGET_METRICS:
        errors.append(f"profit_target_metric must be one of {list(TARGET_METRICS)}")
    return errors


def phase_rule_issues(profile: dict[str, Any], phases: list[dict[str, Any]], phase_number: int | None) -> tuple[list[dict[str, str]], dict | None]:
    issues: list[dict[str, str]] = []

    def issue(field: str, message: str):
        issues.append({"field": field, "message": message})

    rules = dict(profile.get("rules_json") or {})
    size = _dec(profile.get("account_size"))
    if size is None or size <= 0:
        issue("account_size", "Account size must be greater than 0.")
    tz = rules.get("rule_timezone")
    if tz in (None, ""):
        issue("rules_json.rule_timezone", "The firm's rule timezone is not defined.")
    else:
        try:
            ZoneInfo(str(tz))
        except (ZoneInfoNotFoundError, ValueError):
            issue("rules_json.rule_timezone", f"'{tz}' is not a valid IANA timezone.")
    reset = rules.get("daily_reset_time")
    if reset in (None, ""):
        issue("rules_json.daily_reset_time", "The firm's daily reset time is not defined.")
    elif not _RESET_RE.match(str(reset)):
        issue("rules_json.daily_reset_time", "Daily reset time must be HH:MM (24h).")
    metric = rules.get("profit_target_metric")
    if metric in (None, ""):
        issue("rules_json.profit_target_metric", "Whether the profit target is measured on BALANCE or EQUITY is not defined.")
    elif str(metric).upper() not in TARGET_METRICS:
        issue("rules_json.profit_target_metric", f"Must be one of {list(TARGET_METRICS)}.")

    ordered = sorted(phases or [], key=lambda p: int(p.get("sequence") or p.get("phase_number") or 0))
    if not ordered:
        issue("phases", "The profile has no challenge phases.")
        return issues, None
    if phase_number is None:
        phase = ordered[0]
    else:
        matches = [p for p in ordered if int(p.get("phase_number") or 0) == int(phase_number)]
        if not matches:
            issue("phase_number", f"Phase {phase_number} does not exist in this profile.")
            return issues, None
        phase = matches[0]

    label = f"phases[{phase.get('phase_number')}]"
    for key, modes in (("daily_drawdown", DAILY_DD_MODES), ("max_drawdown", MAX_DD_MODES)):
        pct = _dec(phase.get(f"{key}_pct"))
        mode = str(phase.get(f"{key}_mode") or "").upper()
        if pct is None or not (Decimal("0") < pct < Decimal("1")):
            issue(f"{label}.{key}_pct", "Must be defined and between 0 and 100%.")
        if mode not in modes:
            issue(f"{label}.{key}_mode", f"Must be one of {list(modes)}.")
        # Legacy rules_json DD keys are only meant for INSTANT profiles. If they exist
        # on a phase profile and disagree with the phase, the firm rule is ambiguous.
        legacy_pct, legacy_mode = rules.get(f"{key}_pct"), rules.get(f"{key}_mode")
        if legacy_pct is not None and pct is not None and _dec(legacy_pct) != pct:
            issue(f"rules_json.{key}_pct", f"Conflicts with {label}.{key}_pct; the firm rule is ambiguous.")
        if legacy_mode and mode and str(legacy_mode).upper() != mode:
            issue(f"rules_json.{key}_mode", f"Conflicts with {label}.{key}_mode; the firm rule is ambiguous.")
    if bool(phase.get("profit_target_required", True)):
        target = _dec(phase.get("profit_target_pct"))
        if target is None or target <= 0:
            issue(f"{label}.profit_target_pct", "A required profit target must be greater than 0.")
    qmode = str(phase.get("qualifying_day_mode") or "ANY_TRADE_DAY").upper()
    if qmode not in QUALIFYING_MODES:
        issue(f"{label}.qualifying_day_mode", f"Must be one of {list(QUALIFYING_MODES)}.")
    if qmode == "MIN_PROFIT_DAY" and _dec(phase.get("minimum_qualifying_day_profit_pct")) is None:
        issue(f"{label}.minimum_qualifying_day_profit_pct", "Required for MIN_PROFIT_DAY.")
    if phase.get("minimum_trading_days") is None or int(phase.get("minimum_trading_days")) < 0:
        issue(f"{label}.minimum_trading_days", "Must be defined (0 or more).")
    return issues, phase


def resolve_phase_rules(profile: dict[str, Any], phases: list[dict[str, Any]], phase_number: int | None = None) -> PhaseRuleSet:
    issues, phase = phase_rule_issues(profile, phases, phase_number)
    if issues or phase is None:
        raise RulesIncompleteError(issues)
    rules = dict(profile.get("rules_json") or {})
    return PhaseRuleSet(
        phase=dict(phase),
        phase_number=int(phase.get("phase_number") or 1),
        account_size=Decimal(str(profile.get("account_size"))),
        rule_timezone=str(rules["rule_timezone"]),
        daily_reset_time=str(rules["daily_reset_time"]),
        target_metric=str(rules["profit_target_metric"]).upper(),
    )


# --------------------------------------------------------------------------- Phase 6: profile-level validation

COMPLETE = "COMPLETE"
KNOWN_CHALLENGE_TYPES = ("ONE_STEP", "TWO_STEP", "INSTANT", "CUSTOM")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
SYSTEM_MAX_RISK = Decimal("0.10")


def profile_level_issues(profile: dict[str, Any]) -> list[dict[str, str]]:
    """Critical non-phase fields: challenge model, size, currency, user risk defaults (if set)."""
    issues: list[dict[str, str]] = []
    ctype = str(profile.get("challenge_type") or "").upper()
    if ctype not in KNOWN_CHALLENGE_TYPES:
        issues.append({"field": "challenge_type", "message": f"Must be one of {list(KNOWN_CHALLENGE_TYPES)}."})
    size = _dec(profile.get("account_size"))
    if size is None or size <= 0:
        issues.append({"field": "account_size", "message": "Account size must be greater than 0."})
    if not _CURRENCY_RE.match(str(profile.get("account_currency") or "").upper()):
        issues.append({"field": "account_currency", "message": "Account currency must be a 3-letter code."})
    risk = dict((profile.get("metadata_json") or {}).get("risk_defaults") or {})
    if risk:
        mode = str(risk.get("risk_mode") or "").upper()
        if mode not in ("FIXED", "DYNAMIC"):
            issues.append({"field": "metadata_json.risk_defaults.risk_mode", "message": "Must be FIXED or DYNAMIC."})
        fixed = _dec(risk.get("fixed_risk_pct"))
        if mode == "FIXED" and (fixed is None or not (Decimal("0") < fixed <= SYSTEM_MAX_RISK)):
            issues.append({"field": "metadata_json.risk_defaults.fixed_risk_pct",
                           "message": "Fixed base risk must be greater than 0 and at most 10%."})
        buffer = _dec(risk.get("safety_buffer_pct"))
        if risk.get("safety_buffer_pct") not in (None, "") and (buffer is None or not (Decimal("0") <= buffer < Decimal("1"))):
            issues.append({"field": "metadata_json.risk_defaults.safety_buffer_pct",
                           "message": "Safety buffer must be a fraction from 0 up to (not including) 100%."})
    return issues


def instant_rule_issues(profile: dict[str, Any]) -> list[dict[str, str]]:
    """INSTANT accounts keep DD rules in rules_json; the timezone and reset must be the firm's."""
    issues: list[dict[str, str]] = []
    rules = dict(profile.get("rules_json") or {})
    for key, label in (("rule_timezone", "rule timezone"), ("daily_reset_time", "daily reset time")):
        if rules.get(key) in (None, ""):
            issues.append({"field": f"rules_json.{key}", "message": f"The firm's {label} is not defined."})
    issues.extend({"field": f"rules_json.{e.split(' ')[0]}", "message": e} for e in validate_rules_json_keys(rules))
    for key, modes in (("daily_drawdown", DAILY_DD_MODES), ("max_drawdown", MAX_DD_MODES)):
        pct = _dec(rules.get(f"{key}_pct"))
        if pct is None or not (Decimal("0") < pct < Decimal("1")):
            issues.append({"field": f"rules_json.{key}_pct", "message": "Must be defined and between 0 and 100%."})
        if str(rules.get(f"{key}_mode") or "").upper() not in modes:
            issues.append({"field": f"rules_json.{key}_mode", "message": f"Must be one of {list(modes)}."})
    return issues


def profile_rule_validation(profile: dict[str, Any], phases: list[dict[str, Any]],
                            phase_number: int | None = None) -> dict[str, Any]:
    """COMPLETE or RULES_INCOMPLETE for a whole profile (every phase), or for one selected phase.

    Never fills a missing firm rule. `phases` holds the per-phase verdicts so the UI can say which
    phase is unusable; `issues` is the union relevant to the requested scope.
    """
    issues = profile_level_issues(profile)
    per_phase: dict[str, dict[str, Any]] = {}
    if str(profile.get("challenge_type") or "").upper() == "INSTANT":
        issues.extend(instant_rule_issues(profile))
    else:
        ordered = sorted(phases or [], key=lambda p: int(p.get("sequence") or p.get("phase_number") or 0))
        numbers = [int(p.get("phase_number") or 0) for p in ordered] or [None]
        for number in numbers:
            phase_issues, _ = phase_rule_issues(profile, phases, number)
            per_phase[str(number)] = {"status": COMPLETE if not phase_issues else RULES_INCOMPLETE, "issues": phase_issues}
        if phase_number is not None:
            selected = per_phase.get(str(int(phase_number)))
            if selected is None:
                issues.append({"field": "phase_number", "message": f"Phase {phase_number} does not exist in this profile."})
            else:
                issues.extend(selected["issues"])
        else:
            seen = set()
            for verdict in per_phase.values():
                for item in verdict["issues"]:
                    key = (item["field"], item["message"])
                    if key not in seen:
                        seen.add(key)
                        issues.append(item)
    return {"status": COMPLETE if not issues else RULES_INCOMPLETE, "issues": issues, "phases": per_phase,
            "phase_number": phase_number}


def profile_dict_from_snapshot(snapshot: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    return dict(snapshot.get("profile") or {}), list(snapshot.get("phases") or [])


def snapshot_version(snapshot: dict[str, Any] | None) -> int:
    """Profile version carried by a frozen snapshot; snapshots taken before versioning are version 1."""
    try:
        return int(((snapshot or {}).get("profile") or {}).get("version") or 1)
    except (TypeError, ValueError):
        return 1

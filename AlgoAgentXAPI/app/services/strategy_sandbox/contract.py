"""Pure (non-executing) parts of the user-strategy contract.

Shared by the API (validation, hashing) and the verification workflow. Nothing in
this module executes user code.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

CONTRACT_VERSION = "backtest-compat-v1"

ENGINE_MODE_USER_SANDBOX = "USER_SANDBOX"

CREATION_METHODS = ("INDICATOR_BUILDER", "PYTHON_EDITOR", "PYTHON_UPLOAD")

MAX_SOURCE_BYTES = 1024 * 1024  # 1 MiB, same as the upload limit in the UI.

# Lifecycle values stored in strategies.lifecycle_status for user-authored rows.
LIFECYCLE_DRAFT = "DRAFT"
LIFECYCLE_VERIFICATION_PENDING = "VERIFICATION_PENDING"
LIFECYCLE_VERIFICATION_RUNNING = "VERIFICATION_RUNNING"
LIFECYCLE_VERIFICATION_FAILED = "VERIFICATION_FAILED"
LIFECYCLE_BACKTEST_READY = "BACKTEST_READY"
LIFECYCLE_ARCHIVED = "ARCHIVED"
VERIFICATION_IN_PROGRESS = (LIFECYCLE_VERIFICATION_PENDING, LIFECYCLE_VERIFICATION_RUNNING)

# Verification run statuses (strategy_verifications.status).
RUN_QUEUED = "QUEUED"
RUN_RUNNING = "RUNNING"
RUN_PASSED = "PASSED"
RUN_FAILED = "FAILED"
RUN_ERROR = "ERROR"  # infrastructure problem (timeout waiting for worker, sandbox crash)
RUN_ACTIVE = (RUN_QUEUED, RUN_RUNNING)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def compute_content_sha256(
    source_code: str,
    strategy_params: dict[str, Any] | None,
    builder: dict[str, Any] | None,
    default_runtime_config: dict[str, Any] | None,
) -> str:
    """Hash of everything that changes backtest behaviour. Metadata (name, market...) is excluded."""
    payload = {
        "contract": CONTRACT_VERSION,
        "source_code": source_code or "",
        "strategy_params": strategy_params or {},
        "builder": builder or None,
        "default_runtime_config": default_runtime_config or None,
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def content_sha256_for_row(parameters: dict[str, Any] | None, default_runtime_config: dict[str, Any] | None) -> str:
    params = parameters if isinstance(parameters, dict) else {}
    authoring = params.get("authoring") if isinstance(params.get("authoring"), dict) else {}
    return compute_content_sha256(
        str(params.get("source_code") or ""),
        params.get("strategy_params") if isinstance(params.get("strategy_params"), dict) else {},
        authoring.get("builder") if isinstance(authoring.get("builder"), dict) else None,
        default_runtime_config if isinstance(default_runtime_config, dict) else None,
    )


# --------------------------------------------------------------------------- builder

# Mirrors AlgoAgentXApp/lib/strategy-authoring/indicators.ts (key: (min, max, integer)).
INDICATOR_PARAMS: dict[str, dict[str, tuple[float, float, bool]]] = {
    "SMA": {"period": (1, 1000, True)},
    "EMA": {"period": (1, 1000, True)},
    "RSI": {"period": (2, 500, True)},
    "MACD": {"fast": (1, 500, True), "slow": (2, 1000, True), "signal": (1, 500, True)},
    "ADX": {"period": (2, 500, True)},
    "ATR": {"period": (1, 500, True)},
    "BBANDS": {"period": (2, 1000, True), "stddev": (0.1, 10, False)},
    "STOCH": {"k_period": (1, 500, True), "k_smooth": (1, 100, True), "d_period": (1, 100, True)},
    "VWAP": {},
}
INDICATOR_OUTPUTS: dict[str, tuple[str, ...]] = {
    "SMA": ("value",), "EMA": ("value",), "RSI": ("value",), "ATR": ("value",), "VWAP": ("value",),
    "MACD": ("macd", "signal", "hist"), "ADX": ("adx", "plus_di", "minus_di"),
    "BBANDS": ("upper", "middle", "lower"), "STOCH": ("k", "d"),
}
PRICE_FIELDS = ("Open", "High", "Low", "Close", "Volume")
COMPARATORS = (">", "<", ">=", "<=", "crosses_above", "crosses_below")
SL_MODES = ("ATR", "SWING", "FIXED_PERCENT")
TRAILING_MODES = ("ATR_TRAIL", "EMA20_TRAIL", "SWING_TRAIL")


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(float(value)) else None


def validate_builder_config(builder: Any) -> list[str]:
    """Structural + range validation of an Indicator Builder configuration."""
    if not isinstance(builder, dict):
        return ["Indicator Builder configuration is missing or not an object."]
    errors: list[str] = []
    indicators = builder.get("indicators")
    if not isinstance(indicators, list):
        return ["Indicator Builder configuration has no indicator list."]
    by_id: dict[str, str] = {}
    for index, ind in enumerate(indicators):
        label = f"Indicator #{index + 1}"
        if not isinstance(ind, dict):
            errors.append(f"{label} is not an object.")
            continue
        ind_id, ind_type = ind.get("id"), ind.get("type")
        if not isinstance(ind_id, str) or not ind_id.replace("_", "").isalnum() or not ind_id[:1].isalpha():
            errors.append(f"{label} has an invalid id.")
            continue
        if ind_id in by_id:
            errors.append(f"Indicator id '{ind_id}' is duplicated.")
        if ind_type not in INDICATOR_PARAMS:
            errors.append(f"Indicator '{ind_id}' has unsupported type {ind_type!r}.")
            continue
        by_id[ind_id] = ind_type
        params = ind.get("params") if isinstance(ind.get("params"), dict) else {}
        for key, (low, high, integer) in INDICATOR_PARAMS[ind_type].items():
            value = _num(params.get(key))
            if value is None:
                errors.append(f"{ind_type} '{ind_id}' parameter '{key}' must be a number.")
            elif not (low <= value <= high) or (integer and not float(value).is_integer()):
                errors.append(f"{ind_type} '{ind_id}' parameter '{key}' must be {'a whole number ' if integer else ''}between {low:g} and {high:g}.")
        if ind_type == "MACD" and _num(params.get("fast")) is not None and _num(params.get("slow")) is not None:
            if params["fast"] >= params["slow"]:
                errors.append(f"MACD '{ind_id}' fast period must be shorter than the slow period.")
        source = ind.get("source")
        if source is not None and source not in PRICE_FIELDS:
            errors.append(f"Indicator '{ind_id}' has an invalid source column.")

    def operand_error(operand: Any) -> str | None:
        if not isinstance(operand, dict):
            return "operand is not an object"
        kind = operand.get("kind")
        if kind == "value":
            return None if _num(operand.get("value")) is not None else "comparison value is not a finite number"
        if kind == "price":
            return None if operand.get("field") in PRICE_FIELDS else "unknown price column"
        if kind == "indicator":
            ind_type = by_id.get(str(operand.get("indicatorId")))
            if ind_type is None:
                return "references a missing indicator"
            return None if operand.get("output") in INDICATOR_OUTPUTS[ind_type] else f"unknown {ind_type} output"
        return "unknown operand kind"

    active = 0
    for side in ("longEntry", "shortEntry"):
        group = builder.get(side)
        if not isinstance(group, dict):
            errors.append(f"{side} is missing.")
            continue
        conditions = group.get("conditions") if isinstance(group.get("conditions"), list) else []
        if group.get("logic") not in ("AND", "OR"):
            errors.append(f"{side} logic must be AND or OR.")
        if not group.get("enabled"):
            continue
        if not conditions:
            errors.append(f"{side} is enabled but has no conditions.")
            continue
        active += 1
        for index, condition in enumerate(conditions):
            label = f"{side} condition #{index + 1}"
            if not isinstance(condition, dict):
                errors.append(f"{label} is not an object.")
                continue
            if condition.get("comparator") not in COMPARATORS:
                errors.append(f"{label} has an unsupported comparator.")
            for part in ("left", "right"):
                problem = operand_error(condition.get(part))
                if problem:
                    errors.append(f"{label} {part}: {problem}.")
            left, right = condition.get("left") or {}, condition.get("right") or {}
            if isinstance(left, dict) and isinstance(right, dict) and left.get("kind") == right.get("kind") == "value":
                errors.append(f"{label} compares two constants.")
    if active == 0:
        errors.append("Enable at least one entry side with one or more conditions.")

    exits = builder.get("exits") if isinstance(builder.get("exits"), dict) else None
    risk = builder.get("risk") if isinstance(builder.get("risk"), dict) else None
    if exits is None or risk is None:
        errors.append("Exit and risk settings are required.")
        return errors
    if exits.get("slMode") not in SL_MODES:
        errors.append("Stop-loss mode is not supported.")
    rr = _num(exits.get("rrRatio"))
    if rr is None or not (0 < rr <= 10):
        errors.append("Reward:risk ratio must be greater than 0 and at most 10.")
    if exits.get("trailingEnabled") and exits.get("trailingMode") not in TRAILING_MODES:
        errors.append("Trailing mode is not supported.")
    risk_pct = _num(risk.get("riskPercent"))
    if risk_pct is None or not (0 < risk_pct <= 0.10):
        errors.append("Risk per trade must be greater than 0% and at most 10%.")
    max_trades = risk.get("maxTradesPerDay")
    if max_trades is not None and (_num(max_trades) is None or max_trades <= 0 or not float(max_trades).is_integer()):
        errors.append("Max trades per day must be a positive whole number or empty.")
    return errors

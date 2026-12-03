"""V9.6 extended native-incremental parity helpers and release gates.

This module deliberately separates signal parity from release eligibility:
matching a bounded replay does not certify a parent engine that still replays
full history for every new candle.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import math
from typing import Any, Iterable

import numpy as np
import pandas as pd

REPORT_SCHEMA = "V96_EXTENDED_INCREMENTAL_PARITY_V1"
REQUIRED_WARMUP_BARS = 80_000
MIN_WINDOWS_FOR_APPROVAL = 4
MIN_STEPS_PER_WINDOW_FOR_APPROVAL = 24


@dataclass(frozen=True)
class ParityMismatch:
    window: int
    candle_time: str
    field: str
    expected: Any
    actual: Any

    def as_dict(self) -> dict[str, Any]:
        return {
            "window": self.window,
            "candle_time": self.candle_time,
            "field": self.field,
            "expected": _json_scalar(self.expected),
            "actual": _json_scalar(self.actual),
        }


def _json_scalar(value: Any) -> Any:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, (pd.Timestamp,)):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _reason(value: Any) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value)


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def compare_signal_rows(expected: Any, actual: Any, *, window: int,
                        candle_time: Any, tolerance: float = 1e-8) -> list[ParityMismatch]:
    """Compare all strategy decision fields used by the AlgoAgentX runner."""
    mismatches: list[ParityMismatch] = []
    time_text = str(pd.Timestamp(candle_time))

    exp_position = int(_number(expected.get("Position")) or 0)
    act_position = int(_number(actual.get("Position")) or 0)
    if exp_position != act_position:
        mismatches.append(ParityMismatch(window, time_text, "Position", exp_position, act_position))

    for field in ("strategy_stop_loss", "strategy_target"):
        left, right = _number(expected.get(field)), _number(actual.get(field))
        if left is None and right is None:
            continue
        if left is None or right is None or not math.isclose(left, right, rel_tol=tolerance, abs_tol=tolerance):
            mismatches.append(ParityMismatch(window, time_text, field, left, right))

    left_reason, right_reason = _reason(expected.get("signal_reason")), _reason(actual.get("signal_reason"))
    if left_reason != right_reason:
        mismatches.append(ParityMismatch(window, time_text, "signal_reason", left_reason, right_reason))
    return mismatches




def trim_non_m5_prefix(frame: pd.DataFrame, *, timestamp_col: str = "Date",
                       timeframe_minutes: int = 5) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Remove a leading non-M5 preamble before selecting an authentic M5 warmup.

    Some historical imports store a daily OHLC preamble in the M5 timeframe
    bucket before the first real intraday M5 run. The strategy's V9.42 validator
    defines the first real M5 row as the left-hand row of the first exact
    timeframe-sized adjacent pair. Mirror that rule here so the parity window
    is sliced from 80,000 authentic M5 rows rather than counting the preamble.

    Natural session/weekend gaps after the first M5 pair are preserved. This
    function does not synthesize candles, resample prices, or silently discard
    rows after the M5 stream begins.
    """
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise ValueError("M5_SOURCE_FRAME_EMPTY")
    if timestamp_col not in frame.columns:
        raise ValueError(f"M5_SOURCE_MISSING_TIMESTAMP_COLUMN:{timestamp_col}")

    result = frame.copy().reset_index(drop=True)
    dates = pd.DatetimeIndex(pd.to_datetime(result[timestamp_col], errors="raise"))
    if dates.hasnans or dates.has_duplicates or not dates.is_monotonic_increasing:
        raise ValueError("M5_SOURCE_TIMESTAMPS_INVALID_OR_NOT_ASCENDING")

    expected = pd.Timedelta(minutes=int(timeframe_minutes))
    delta = dates[1:] - dates[:-1]
    if (delta < expected).any():
        raise ValueError("M5_SOURCE_CONTAINS_SUB_TIMEFRAME_INTERVALS")

    right_indices = np.flatnonzero(np.asarray(delta == expected))
    if right_indices.size == 0:
        raise ValueError(
            f"M5_SOURCE_HAS_NO_ADJACENT_{int(timeframe_minutes)}_MINUTE_CANDLE_PAIR; "
            "cannot distinguish authentic intraday candles from daily preamble"
        )

    # delta[k] describes rows[k] -> rows[k + 1]; the left member of
    # the first valid adjacent M5 pair is the first authentic M5 row.
    # This is equivalent to V942's first_pair_location - 1 rule.
    first_real_index = max(0, int(right_indices[0]))
    cleaned = result.iloc[first_real_index:].copy().reset_index(drop=True)
    cleaned_dates = pd.DatetimeIndex(pd.to_datetime(cleaned[timestamp_col], errors="raise"))
    if len(cleaned) < 2 or cleaned_dates[1] - cleaned_dates[0] != expected:
        raise RuntimeError("M5_SOURCE_PREFIX_TRIM_DID_NOT_START_ON_FIRST_AUTHENTIC_M5_BAR")

    metadata = {
        "timeframe_minutes": int(timeframe_minutes),
        "rows_before_trim": int(len(result)),
        "discarded_non_m5_prefix_rows": int(first_real_index),
        "rows_after_trim": int(len(cleaned)),
        "first_real_m5_timestamp": str(cleaned_dates[0]),
        "second_real_m5_timestamp": str(cleaned_dates[1]),
        "last_timestamp": str(cleaned_dates[-1]),
        "first_m5_pair_verified": True,
        "natural_session_gaps_preserved": True,
    }
    return cleaned, metadata


def choose_contiguous_window_starts(frame: pd.DataFrame, *, warmup_bars: int,
                                    steps_per_window: int, windows: int,
                                    timeframe_minutes: int = 5) -> list[int]:
    """Choose evenly spaced chronological starts whose post-warmup bars are contiguous."""
    if warmup_bars < 1 or steps_per_window < 1 or windows < 1:
        raise ValueError("warmup_bars, steps_per_window and windows must be positive")
    if "Date" not in frame or len(frame) < warmup_bars + steps_per_window:
        raise ValueError("Not enough ordered candles for requested warmup and test windows")
    dates = pd.DatetimeIndex(pd.to_datetime(frame["Date"], errors="raise"))
    if dates.has_duplicates or not dates.is_monotonic_increasing:
        raise ValueError("Candle timestamps must be unique and ascending")
    expected = pd.Timedelta(minutes=timeframe_minutes)
    delta = dates[1:] - dates[:-1]
    contiguous_edge = np.zeros(len(dates), dtype=bool)
    contiguous_edge[1:] = np.asarray(delta == expected)
    valid: list[int] = []
    end = len(dates) - steps_per_window
    for start in range(warmup_bars, end + 1):
        # The first test candle must follow the warmup's final candle by 5m.
        if bool(contiguous_edge[start:start + steps_per_window].all()):
            valid.append(start)
    if len(valid) < windows:
        raise ValueError(
            f"Need {windows} distinct contiguous windows of {steps_per_window} M5 bars "
            f"after {warmup_bars} warmup bars; found {len(valid)}"
        )
    positions = np.linspace(0, len(valid) - 1, num=windows).round().astype(int)
    starts = [valid[int(pos)] for pos in positions]
    if len(set(starts)) != windows:
        raise ValueError("Could not select distinct chronological parity windows")
    return starts


def build_release_gates(*, source_sha256: str, static_compatible: bool,
                        dynamic_native: bool, windows: list[dict[str, Any]],
                        required_warmup_bars: int, parent_engine_mode: str | None,
                        bos_policy: str | None, parent_replay_detected: bool = True,
                        bos_inference_manifest: dict[str, Any] | None = None,
                        min_windows: int = MIN_WINDOWS_FOR_APPROVAL,
                        min_steps_per_window: int = MIN_STEPS_PER_WINDOW_FOR_APPROVAL) -> dict[str, Any]:
    """Return evidence gates; no DB writes occur here."""
    mismatches = sum(int(w.get("mismatch_count", 0)) for w in windows)
    tested_bars = sum(int(w.get("tested_bars", 0)) for w in windows)
    warmup_ok = bool(windows) and all(int(w.get("warmup_bars", 0)) >= required_warmup_bars for w in windows)
    window_depth_ok = len(windows) >= min_windows and all(
        int(w.get("tested_bars", 0)) >= min_steps_per_window for w in windows
    )
    restore_ok = bool(windows) and all(bool(w.get("snapshot_restore_passed")) for w in windows)
    duplicate_ok = bool(windows) and all(bool(w.get("duplicate_idempotency_passed")) for w in windows)
    gap_ok = bool(windows) and all(bool(w.get("gap_rejected_without_state_mutation")) for w in windows)
    signal_parity_ok = tested_bars > 0 and mismatches == 0

    mode = str(parent_engine_mode or "UNKNOWN")
    # The currently supplied V9.32 parent wrapper recalculates its full parent
    # history on each update. A parity match does not make that O(1) incremental.
    parent_fully_retained = (
        bool(mode) and "HYBRID" not in mode.upper() and "REPLAY" not in mode.upper()
        and mode != "UNKNOWN" and parent_replay_detected is False
    )
    bos_text = str(bos_policy or "UNKNOWN").upper()
    manifest = bos_inference_manifest if isinstance(bos_inference_manifest, dict) else {}
    sha_fields = ("model_sha256", "feature_schema_sha256", "training_data_sha256")
    manifest_hashes_ok = all(len(str(manifest.get(key) or "")) == 64 for key in sha_fields)
    manifest_valid = bool(
        manifest_hashes_ok
        and manifest.get("causal") is True
        and manifest.get("future_event_inference") is True
        and manifest.get("chronological_holdout_passed") is True
        and manifest.get("independent_holdout_passed") is True
        and manifest.get("user_accepted") is True
    )
    bos_disabled = "DISABLED" in bos_text
    future_bos_inference_available = bool(
        bos_text and "ALLOWLIST_ONLY" not in bos_text and not bos_disabled and bos_text != "UNKNOWN"
        and manifest_valid
    )
    # If the V9.5 BOS_RETEST add-on is explicitly disabled, no future BOS
    # inference model is required. Pre-existing V9.32 baseline rules remain.
    bos_policy_satisfied = bool(bos_disabled or future_bos_inference_available)
    verification_gates = {
        "source_sha_present": bool(source_sha256 and len(source_sha256) == 64),
        "static_native_protocol_compatible": bool(static_compatible),
        "dynamic_native_loader_passed": bool(dynamic_native),
        "warmup_80000_passed": warmup_ok and required_warmup_bars == REQUIRED_WARMUP_BARS,
        "chronological_extended_windows_passed": window_depth_ok,
        "signal_parity_zero_mismatches": signal_parity_ok,
        "snapshot_restore_passed": restore_ok,
        "duplicate_idempotency_passed": duplicate_ok,
        "gap_fail_closed_passed": gap_ok,
    }
    release_gates = {
        "parent_engine_is_fully_retained": parent_fully_retained,
        "bos_policy_satisfied": bos_policy_satisfied,
    }
    failed_verification = [key for key, value in verification_gates.items() if not value]
    release_blockers = [key for key, value in release_gates.items() if not value]
    verification_passed = not failed_verification
    approval_eligible = verification_passed and not release_blockers
    gates = {**verification_gates, **release_gates}
    return {
        "schema": REPORT_SCHEMA,
        "source_sha256": source_sha256,
        "passed": verification_passed,
        "verification_passed": verification_passed,
        "approval_eligible": approval_eligible,
        "gates": {**gates, "future_bos_inference_available": future_bos_inference_available, "bos_disabled": bos_disabled},
        "failed_gates": failed_verification + release_blockers,
        "failed_verification_gates": failed_verification,
        "release_blockers": release_blockers,
        "windows": len(windows),
        "tested_bars": tested_bars,
        "mismatch_count": mismatches,
        "parent_engine_mode": mode,
        "bos_policy": bos_policy,
        "bos_disabled": bos_disabled,
        "future_bos_inference_available": future_bos_inference_available,
        "requirements": {
            "warmup_bars": REQUIRED_WARMUP_BARS,
            "minimum_windows": min_windows,
            "minimum_steps_per_window": min_steps_per_window,
            "orders_approved": False,
            "required_bos_manifest_fields": [
                "model_sha256", "feature_schema_sha256", "training_data_sha256",
                "causal=true", "future_event_inference=true",
                "chronological_holdout_passed=true",
                "independent_holdout_passed=true", "user_accepted=true",
            ],
        },
    }

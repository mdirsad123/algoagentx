"""V9.5 BOS_RETEST incremental candidate-state component.

This implements only the BOS_RETEST family used by the frozen V9.6 source.
It does not implement the V9.42 parent, the 133-row historical allowlist merge,
or order execution. The caller must provide the same-row V9.42 baseline
Position. The allowlist is a research-time finite list, not a model for unseen
future events.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime
from math import isfinite
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .v96_exact_rolling import PandasEwmMean, same_bits


class V95BOSRetestIncrementalState:
    # V2: ATR uses a bit-exact replica of pandas ewm(alpha=1/14, adjust=False,
    # min_periods=14) - the batch detector's kernel. The V1 recurrence
    # atr + (tr - atr) / 14 drifted by 1 ulp and changed a stop level.
    VERSION = "V95_BOS_RETEST_STATE_V2_EXACT_ATR"
    SIGNAL_TAG = "V10.2_SMC_ADD_ONLY"

    def __init__(self, warmup_m5_bars: int = 80_000, target_rr: float = 2.0):
        self.warmup_m5_bars = int(warmup_m5_bars)
        self.target_rr = float(target_rr)
        if self.warmup_m5_bars < 0 or self.target_rr <= 0:
            raise ValueError("V95_BOS_INVALID_CONFIGURATION")
        self.last_ts = None
        self.bar_index = -1
        self.first_m5_index = None
        self.warmup_start_index = None
        self.atr = None
        self._atr_k: PandasEwmMean | None = None
        self.prev_close = None
        self.highs48: deque[float] = deque(maxlen=48)
        self.lows48: deque[float] = deque(maxlen=48)
        self.active_long = None
        self.active_short = None
        self.raw_signals = 0
        self.added_signals = 0
        self.blocked_by_baseline = 0
        self.conflict_bars = 0

    @staticmethod
    def _timestamp(value: Any) -> pd.Timestamp:
        ts = pd.Timestamp(value)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        return ts

    @classmethod
    def _record(cls, bar: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "Date": cls._timestamp(bar["Date"]),
            "Open": float(bar["Open"]),
            "High": float(bar["High"]),
            "Low": float(bar["Low"]),
            "Close": float(bar["Close"]),
            "Volume": float(bar["Volume"]),
        }

    @staticmethod
    def _zone(low: float, high: float, born: int) -> dict[str, Any]:
        return {"low": float(low), "high": float(high), "born": int(born),
                "expires": int(born + 12), "family": "BOS_RETEST"}

    def initialize(self, history: Any, context: Any = None) -> "V95BOSRetestIncrementalState":
        rows = history.to_dict("records") if hasattr(history, "to_dict") else list(history)
        rows = [self._record(x) for x in rows]
        n = len(rows)
        if n < 52:
            raise ValueError("V95_BOS_REQUIRES_52_WARMUP_BARS")
        dates = pd.DatetimeIndex([x["Date"] for x in rows])
        if dates.hasnans or dates.has_duplicates or not dates.is_monotonic_increasing:
            raise ValueError("V95_BOS_INVALID_HISTORY_TIMESTAMPS")
        if (pd.Series(dates).diff().dropna() < pd.Timedelta(minutes=5)).any():
            raise ValueError("V95_BOS_HISTORY_CONTAINS_SUB5MIN_INTERVAL")
        ts = dates.to_numpy(dtype="datetime64[ns]")
        step_locations = np.flatnonzero(np.diff(ts) == np.timedelta64(5, "m"))
        first_m5 = int(step_locations[0]) if len(step_locations) else n
        warmup_start = first_m5 + self.warmup_m5_bars
        if n < warmup_start:
            raise ValueError(f"V95_BOS_REQUIRES_{self.warmup_m5_bars}_REAL_M5_WARMUP_BARS")

        o = np.asarray([x["Open"] for x in rows], dtype=float)
        h = np.asarray([x["High"] for x in rows], dtype=float)
        l = np.asarray([x["Low"] for x in rows], dtype=float)
        c = np.asarray([x["Close"] for x in rows], dtype=float)
        v = np.asarray([x["Volume"] for x in rows], dtype=float)
        if not np.isfinite(np.column_stack((o, h, l, c, v))).all() or (v < 0).any():
            raise ValueError("V95_BOS_INVALID_OHLCV")
        if (h < np.maximum.reduce((o, c, l))).any() or (l > np.minimum.reduce((o, c, h))).any():
            raise ValueError("V95_BOS_INVALID_OHLC_ENVELOPE")

        prev = np.r_[np.nan, c[:-1]]
        tr = np.maximum.reduce((h - l, np.abs(h - prev), np.abs(l - prev)))
        atr = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean().to_numpy(dtype=float)
        kernel = PandasEwmMean(alpha=1.0 / 14.0, min_periods=14)
        primed = [kernel.update(float(x)) for x in tr]
        if not same_bits(primed, atr):
            raise RuntimeError("V95_BOS_EXACT_ATR_REPLICA_DIVERGES_FROM_INSTALLED_PANDAS")
        self._atr_k = kernel
        p_hi48 = pd.Series(h).rolling(48, min_periods=48).max().shift(1).to_numpy(dtype=float)
        p_lo48 = pd.Series(l).rolling(48, min_periods=48).min().shift(1).to_numpy(dtype=float)
        p_hi24 = pd.Series(h).rolling(24, min_periods=24).max().shift(1).to_numpy(dtype=float)
        p_lo24 = pd.Series(l).rolling(24, min_periods=24).min().shift(1).to_numpy(dtype=float)

        self.first_m5_index = first_m5
        self.warmup_start_index = warmup_start
        self.bar_index = n - 1
        self.last_ts = dates[-1]
        self.atr = float(atr[-1])
        self.prev_close = float(c[-1])
        self.highs48 = deque(h[-48:].tolist(), maxlen=48)
        self.lows48 = deque(l[-48:].tolist(), maxlen=48)
        self.active_long = None
        self.active_short = None
        self.raw_signals = self.added_signals = 0
        self.blocked_by_baseline = self.conflict_bars = 0

        # Zones expire after 12 bars; only the last 13 processed rows can
        # contribute to active state at the end of cold initialization.
        scan_start = max(50, warmup_start, n - 13)
        for i in range(scan_start, n):
            a = float(atr[i])
            if not isfinite(a) or a <= 0 or not isfinite(p_hi24[i]) or not isfinite(p_lo24[i]):
                continue
            if self.active_long is not None:
                z = self.active_long
                if i > z["born"] and i <= z["expires"]:
                    if l[i] <= z["high"] + 0.15 * a and c[i] >= z["high"] and c[i] > o[i]:
                        self.active_long = None
                elif i > z["expires"]:
                    self.active_long = None
            if self.active_short is not None:
                z = self.active_short
                if i > z["born"] and i <= z["expires"]:
                    if h[i] >= z["low"] - 0.15 * a and c[i] <= z["low"] and c[i] < o[i]:
                        self.active_short = None
                elif i > z["expires"]:
                    self.active_short = None
            if i >= 2 and isfinite(p_hi48[i]) and isfinite(p_lo48[i]):
                if c[i] > p_hi48[i] + 0.05 * a and c[i - 1] <= p_hi48[i]:
                    self.active_long = self._zone(float(p_hi48[i]), float(p_hi48[i]), i)
                if c[i] < p_lo48[i] - 0.05 * a and c[i - 1] >= p_lo48[i]:
                    self.active_short = self._zone(float(p_lo48[i]), float(p_lo48[i]), i)
        return self

    def on_closed_bar(self, bar: Mapping[str, Any], baseline_position: int = 0) -> dict[str, Any]:
        if self.last_ts is None:
            raise ValueError("V95_BOS_NOT_INITIALIZED")
        cur = self._record(bar)
        t = cur["Date"]
        if t <= self.last_ts:
            return {"status": "DUPLICATE", "Position": 0, "signal_reason": "V95_BOS_DUPLICATE_IGNORE"}
        if t - self.last_ts < pd.Timedelta(minutes=5):
            raise ValueError("V95_BOS_SUB5MIN_BAR_INTERVAL")

        i = self.bar_index + 1
        o, h, l, c = cur["Open"], cur["High"], cur["Low"], cur["Close"]
        previous_close = float(self.prev_close)
        tr = max(h - l, abs(h - previous_close), abs(l - previous_close))
        self.atr = self._atr_k.update(float(tr))
        a = float(self.atr)
        p_hi24 = max(list(self.highs48)[-24:]) if len(self.highs48) >= 24 else float("nan")
        p_lo24 = min(list(self.lows48)[-24:]) if len(self.lows48) >= 24 else float("nan")
        p_hi48 = max(self.highs48) if len(self.highs48) >= 48 else float("nan")
        p_lo48 = min(self.lows48) if len(self.lows48) >= 48 else float("nan")
        base_pos = int(baseline_position)
        if base_pos not in (-1, 0, 1):
            raise ValueError("V95_BOS_BASELINE_POSITION_INVALID")

        long_stop = None
        short_stop = None
        if i >= self.warmup_start_index and isfinite(a) and a > 0 and isfinite(p_hi24) and isfinite(p_lo24):
            if self.active_long is not None:
                z = self.active_long
                if i > z["born"] and i <= z["expires"]:
                    if l <= z["high"] + 0.15 * a and c >= z["high"] and c > o:
                        long_stop = float(min(l, z["low"]) - 0.15 * a)
                        self.active_long = None
                elif i > z["expires"]:
                    self.active_long = None
            if self.active_short is not None:
                z = self.active_short
                if i > z["born"] and i <= z["expires"]:
                    if h >= z["low"] - 0.15 * a and c <= z["low"] and c < o:
                        short_stop = float(max(h, z["high"]) + 0.15 * a)
                        self.active_short = None
                elif i > z["expires"]:
                    self.active_short = None

        long_triggers = [long_stop] if long_stop is not None else []
        short_triggers = [short_stop] if short_stop is not None else []
        position = 0
        stop = target = float("nan")
        reason = ""
        self.raw_signals += len(long_triggers) + len(short_triggers)
        if long_triggers and short_triggers:
            self.conflict_bars += 1
        elif long_triggers or short_triggers:
            side = 1 if long_triggers else -1
            stop_value = float(long_triggers[0] if side > 0 else short_triggers[0])
            risk = float(c - stop_value) if side > 0 else float(stop_value - c)
            min_risk = max(0.20, 0.25 * a)
            max_risk = 3.50 * a
            if isfinite(risk) and min_risk <= risk <= max_risk:
                if base_pos != 0:
                    self.blocked_by_baseline += 1
                else:
                    position = side
                    stop = stop_value
                    target = float(c + side * self.target_rr * risk)
                    reason = f"{self.SIGNAL_TAG}|BOS_RETEST|{'LONG' if side > 0 else 'SHORT'}"
                    self.added_signals += 1

        # New zones are detected only after current-bar retests have been
        # evaluated. They can trigger from a strictly later closed bar.
        if i >= 2 and isfinite(p_hi48) and isfinite(p_lo48) and isfinite(a) and a > 0:
            bull_bos = c > p_hi48 + 0.05 * a and previous_close <= p_hi48
            bear_bos = c < p_lo48 - 0.05 * a and previous_close >= p_lo48
            if bull_bos:
                self.active_long = self._zone(float(p_hi48), float(p_hi48), i)
            if bear_bos:
                self.active_short = self._zone(float(p_lo48), float(p_lo48), i)

        self.highs48.append(h)
        self.lows48.append(l)
        self.prev_close = c
        self.last_ts = t
        self.bar_index = i
        return {"status": "PROCESSED", "Date": t, "Position": position,
                "strategy_stop_loss": stop, "strategy_target": target,
                "signal_reason": reason,
                "raw_signal": bool(long_triggers or short_triggers),
                "candidate_added": position != 0}

    def snapshot(self) -> dict[str, Any]:
        if self.last_ts is None:
            raise ValueError("V95_BOS_NOT_INITIALIZED")
        return {
            "version": self.VERSION,
            "config": {"warmup_m5_bars": self.warmup_m5_bars, "target_rr": self.target_rr},
            "last_ts": str(self.last_ts), "bar_index": self.bar_index,
            "first_m5_index": self.first_m5_index, "warmup_start_index": self.warmup_start_index,
            "atr": float(self.atr), "atr_kernel": self._atr_k.state(), "prev_close": float(self.prev_close),
            "highs48": list(self.highs48), "lows48": list(self.lows48),
            "active_long": self.active_long, "active_short": self.active_short,
            "counters": {"raw_signals": self.raw_signals, "added_signals": self.added_signals,
                         "blocked_by_baseline": self.blocked_by_baseline, "conflict_bars": self.conflict_bars},
        }

    def restore(self, snapshot: Mapping[str, Any], context: Any = None) -> "V95BOSRetestIncrementalState":
        if snapshot.get("version") != self.VERSION or snapshot.get("config") != {
            "warmup_m5_bars": self.warmup_m5_bars, "target_rr": self.target_rr
        }:
            raise ValueError("V95_BOS_SNAPSHOT_SCHEMA_MISMATCH")
        self.last_ts = self._timestamp(snapshot["last_ts"])
        self.bar_index = int(snapshot["bar_index"])
        self.first_m5_index = int(snapshot["first_m5_index"])
        self.warmup_start_index = int(snapshot["warmup_start_index"])
        self.atr = float(snapshot["atr"])
        self._atr_k = PandasEwmMean.from_state(snapshot["atr_kernel"])
        self.prev_close = float(snapshot["prev_close"])
        self.highs48 = deque([float(x) for x in snapshot["highs48"]], maxlen=48)
        self.lows48 = deque([float(x) for x in snapshot["lows48"]], maxlen=48)
        self.active_long = snapshot.get("active_long")
        self.active_short = snapshot.get("active_short")
        counters = snapshot.get("counters", {})
        self.raw_signals = int(counters.get("raw_signals", 0))
        self.added_signals = int(counters.get("added_signals", 0))
        self.blocked_by_baseline = int(counters.get("blocked_by_baseline", 0))
        self.conflict_bars = int(counters.get("conflict_bars", 0))
        return self


class V95HistoricalAllowlistGate:
    """Exact streaming replay gate for the frozen 133-event V9.5 allowlist.

    The gate confirms that a candidate at a signal timestamp has the expected
    next-candle timestamp, side, SL and TP. Candidates outside the historical
    allowlist are suppressed. This intentionally does not generalize to future
    BOS events.
    """
    VERSION = "V95_HISTORICAL_ALLOWLIST_GATE_V1"
    SIGNAL_TAG = "V9.5_BOS_RETEST_ADD_ONLY"

    def __init__(self, events: Any, tolerance: float = 1e-7):
        rows = events.to_dict("records") if hasattr(events, "to_dict") else list(events)
        self.tolerance = float(tolerance)
        if self.tolerance < 0:
            raise ValueError("V95_ALLOWLIST_INVALID_TOLERANCE")
        self.events = {}
        for row in rows:
            key = V95BOSRetestIncrementalState._timestamp(row["signal_time"])
            if key in self.events:
                raise ValueError("V95_ALLOWLIST_DUPLICATE_SIGNAL_TIME")
            direction = str(row["direction"]).upper()
            if direction not in ("LONG", "SHORT"):
                raise ValueError("V95_ALLOWLIST_INVALID_DIRECTION")
            self.events[key] = {
                "signal_time": key,
                "entry_datetime": V95BOSRetestIncrementalState._timestamp(row["entry_datetime"]),
                "direction": direction,
                "stop_loss": float(row["stop_loss"]),
                "target": float(row["target"]),
                "pred_r": float(row["pred_r"]),
                "fold": str(row["fold"]),
            }
        self.seen = set()

    def evaluate(self, *, signal_time: Any, entry_time: Any,
                 raw_candidate: Mapping[str, Any], baseline_position: int = 0) -> dict[str, Any] | None:
        signal_ts = V95BOSRetestIncrementalState._timestamp(signal_time)
        event = self.events.get(signal_ts)
        if event is None:
            return None
        entry_ts = V95BOSRetestIncrementalState._timestamp(entry_time)
        if entry_ts != event["entry_datetime"]:
            raise ValueError(f"V95_ALLOWLIST_NEXT_CANDLE_MISMATCH:{signal_ts}")
        if int(baseline_position) != 0:
            raise ValueError(f"V95_ALLOWLIST_BASELINE_COLLISION:{signal_ts}")
        side = int(raw_candidate.get("Position", 0) or 0)
        expected_side = 1 if event["direction"] == "LONG" else -1
        got_sl = float(raw_candidate.get("strategy_stop_loss", float("nan")))
        got_tp = float(raw_candidate.get("strategy_target", float("nan")))
        if (side != expected_side or not isfinite(got_sl) or not isfinite(got_tp)
                or abs(got_sl - event["stop_loss"]) > self.tolerance
                or abs(got_tp - event["target"]) > self.tolerance):
            raise ValueError(
                f"V95_ALLOWLIST_CANDIDATE_MISMATCH:{signal_ts}:"
                f"position={side}/{expected_side}:sl={got_sl}/{event['stop_loss']}:"
                f"tp={got_tp}/{event['target']}"
            )
        self.seen.add(signal_ts)
        return {
            "Position": expected_side,
            "strategy_stop_loss": event["stop_loss"],
            "strategy_target": event["target"],
            "signal_reason": (
                f"{self.SIGNAL_TAG}|BOS_RETEST|{event['direction']}|"
                f"PRED_R={event['pred_r']:.6f}|FOLD={event['fold']}"
            ),
            "signal_time": signal_ts,
            "entry_time": entry_ts,
        }

    def finalize(self, candle_start: Any, candle_end: Any, *,
                 eligible_start: Any | None = None) -> dict[str, Any]:
        start = V95BOSRetestIncrementalState._timestamp(candle_start)
        end = V95BOSRetestIncrementalState._timestamp(candle_end)
        eligible = (
            max(start, V95BOSRetestIncrementalState._timestamp(eligible_start))
            if eligible_start is not None else start
        )
        in_candle_range = {k for k in self.events if start <= k <= end}
        excluded_before_warmup = {k for k in in_candle_range if k < eligible}
        scoped = {k for k in in_candle_range if k >= eligible}
        missing = sorted(scoped.difference(self.seen))
        if missing:
            raise ValueError(f"V95_ALLOWLIST_EVENTS_NOT_VALIDATED:{len(missing)}:{missing[:5]}")
        return {
            "events_total": len(self.events),
            "events_in_range": len(in_candle_range),
            "events_excluded_before_warmup": len(excluded_before_warmup),
            "events_post_warmup": len(scoped),
            "events_validated": len(self.seen.intersection(scoped)),
            "all_post_warmup_events_validated": True,
        }

    def snapshot(self) -> dict[str, Any]:
        return {"version": self.VERSION, "tolerance": self.tolerance,
                "event_count": len(self.events),
                "seen": [x.isoformat() for x in sorted(self.seen)]}

    def restore(self, snapshot: Mapping[str, Any]) -> "V95HistoricalAllowlistGate":
        if snapshot.get("version") != self.VERSION or int(snapshot.get("event_count", -1)) != len(self.events):
            raise ValueError("V95_ALLOWLIST_SNAPSHOT_SCHEMA_MISMATCH")
        if float(snapshot.get("tolerance", -1)) != self.tolerance:
            raise ValueError("V95_ALLOWLIST_SNAPSHOT_TOLERANCE_MISMATCH")
        seen = {V95BOSRetestIncrementalState._timestamp(x) for x in snapshot.get("seen", [])}
        if not seen.issubset(self.events):
            raise ValueError("V95_ALLOWLIST_SNAPSHOT_UNKNOWN_EVENT")
        self.seen = seen
        return self

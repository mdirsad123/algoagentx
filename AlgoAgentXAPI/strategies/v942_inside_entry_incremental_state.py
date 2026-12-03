"""V9.42 incremental state for the additional INSIDE_BREAK BUY candidate only.

The frozen batch parent V9.32 is NOT implemented here. The caller must provide
its same-row baseline Position so this component can add the V9.42 candidate
only when the baseline row is HOLD. Natural session/weekend gaps are accepted;
the exact 9-candle continuity condition is evaluated as in the batch source.
"""
from __future__ import annotations

from datetime import datetime
from math import isfinite, isnan
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .v96_exact_rolling import PandasEwmMean, PandasRollingMean, same_bits


class V942InsideEntryIncrementalState:
    TAG = "V9.42 INSIDE_BREAK BUY B0.8 RV1.6 aligned"
    # V3: ATR / 48-bar volume mean / H1 EMA20-EMA50 use bit-exact replicas of the
    # pandas kernels used by the batch mask (v942_additional_closed_candle_mask).
    VERSION = "V942_INSIDE_ENTRY_STATE_V3_EXACT_KERNELS"

    def __init__(self, minimum_history_bars: int = 80_000):
        self.minimum_history_bars = int(minimum_history_bars)
        if self.minimum_history_bars < 2:
            raise ValueError("V942_INVALID_MINIMUM_HISTORY")
        self.last_ts = None
        self.bar_index = -1
        self.first_m5_index = None
        self.atr = None
        self.prev_close = None
        self.recent = []
        self.vol48 = []
        self.h1_ema20 = None
        self.h1_ema50 = None
        self.h1_bucket = None
        self.h1_count = 0
        self.h1_last_close = None
        self._atr_k: PandasEwmMean | None = None
        self._vol_k: PandasRollingMean | None = None
        self._ema20_k: PandasEwmMean | None = None
        self._ema50_k: PandasEwmMean | None = None
        self._prev_volume = None

    @staticmethod
    def _rec(bar: Mapping[str, Any]) -> dict[str, Any]:
        stamp = pd.Timestamp(bar["Date"])
        if stamp.tzinfo is not None:
            stamp = stamp.tz_convert("UTC").tz_localize(None)
        return {
            "Date": stamp,
            "Open": float(bar["Open"]),
            "High": float(bar["High"]),
            "Low": float(bar["Low"]),
            "Close": float(bar["Close"]),
            "Volume": float(bar["Volume"]),
        }

    @staticmethod
    def _validate_rows(rows: list[dict[str, Any]]) -> tuple[pd.Series, int]:
        dates = pd.to_datetime([x["Date"] for x in rows], errors="raise")
        if dates.isna().any() or dates.duplicated().any() or not dates.is_monotonic_increasing:
            raise ValueError("V942_INVALID_CANDLE_TIMESTAMPS")
        diffs = dates.to_series().diff().dropna()
        if (diffs < pd.Timedelta(minutes=5)).any():
            raise ValueError("V942_INVALID_SUB5MIN_TIMESTAMP")
        m5_steps = dates.to_series().diff().eq(pd.Timedelta(minutes=5)).to_numpy()
        locations = [i for i, flag in enumerate(m5_steps) if flag]
        first_m5 = locations[0] - 1 if locations else len(rows)
        return pd.Series(dates), int(first_m5)

    def initialize(self, history: Any, context: Any = None) -> "V942InsideEntryIncrementalState":
        rows = history.to_dict("records") if hasattr(history, "to_dict") else list(history)
        rows = [self._rec(x) for x in rows]
        if len(rows) < self.minimum_history_bars:
            raise ValueError(f"V942_REQUIRES_{self.minimum_history_bars}_HISTORY_BARS")
        dates, first_m5 = self._validate_rows(rows)
        if len(rows) - first_m5 < self.minimum_history_bars:
            raise ValueError("V942_REQUIRES_80000_REAL_M5_BARS_NOT_DAILY_RECORDS")

        c = pd.Series([x["Close"] for x in rows], dtype=float)
        h = pd.Series([x["High"] for x in rows], dtype=float)
        l = pd.Series([x["Low"] for x in rows], dtype=float)
        v = pd.Series([x["Volume"] for x in rows], dtype=float)
        o = pd.Series([x["Open"] for x in rows], dtype=float)
        if not pd.concat([c, h, l, v, o], axis=1).apply(lambda x: x.map(isfinite)).all().all():
            raise ValueError("V942_NONFINITE_OHLCV")
        if (h < pd.concat([o, c, l], axis=1).max(axis=1)).any() or (l > pd.concat([o, c, h], axis=1).min(axis=1)).any() or (v < 0).any():
            raise ValueError("V942_INVALID_OHLCV_ENVELOPE")

        # Same TR as the batch mask: np.maximum.reduce with a NaN previous close
        # on the first row (NaN propagates), then pandas ewm(alpha=1/14).
        cv = c.to_numpy(dtype=float); hv = h.to_numpy(dtype=float); lv = l.to_numpy(dtype=float)
        prevv = np.r_[np.nan, cv[:-1]]
        tr = np.maximum.reduce([hv - lv, abs(hv - prevv), abs(lv - prevv)])
        self._atr_k = PandasEwmMean(alpha=1 / 14, min_periods=14)
        atr_series = np.fromiter((self._atr_k.update(x) for x in tr), dtype=float, count=len(tr))
        ref_atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean().to_numpy()
        # Batch: pd.Series(v).shift(1).rolling(48, min_periods=48).mean()
        vv = v.to_numpy(dtype=float)
        shifted = np.r_[np.nan, vv[:-1]]
        self._vol_k = PandasRollingMean(48, 48)
        vol_series = np.fromiter((self._vol_k.update(x) for x in shifted), dtype=float, count=len(shifted))
        ref_vol = pd.Series(vv).shift(1).rolling(48, min_periods=48).mean().to_numpy()
        if not (same_bits(atr_series, ref_atr) and same_bits(vol_series, ref_vol)):
            raise RuntimeError("V942_EXACT_KERNEL_SELF_CHECK_FAILED")
        self._prev_volume = float(vv[-1])
        self.atr = float(atr_series[-1])
        self.prev_close = float(c.iloc[-1])
        self.last_ts = pd.Timestamp(dates.iloc[-1])
        self.bar_index = len(rows) - 1
        self.first_m5_index = first_m5
        self.recent = rows[-9:]
        self.vol48 = [float(x) for x in v.iloc[-48:]]

        hourly = pd.DataFrame({"Date": dates, "Close": c}).set_index("Date")
        r = hourly.Close.resample("1h", label="left", closed="left")
        hc = r.agg(["last", "count"])
        hc = hc[hc["count"] == 12]
        if hc.empty:
            raise ValueError("V942_NO_COMPLETE_H1_BAR")
        closes = hc["last"].to_numpy(dtype=float)
        self._ema20_k = PandasEwmMean(span=20)
        self._ema50_k = PandasEwmMean(span=50)
        e20 = np.fromiter((self._ema20_k.update(x) for x in closes), dtype=float, count=len(closes))
        e50 = np.fromiter((self._ema50_k.update(x) for x in closes), dtype=float, count=len(closes))
        if not (same_bits(e20, hc["last"].ewm(span=20, adjust=False).mean().to_numpy())
                and same_bits(e50, hc["last"].ewm(span=50, adjust=False).mean().to_numpy())):
            raise RuntimeError("V942_EXACT_KERNEL_SELF_CHECK_FAILED")
        self.h1_ema20 = float(e20[-1])
        self.h1_ema50 = float(e50[-1])
        self.h1_bucket = str(self.last_ts.floor("h"))
        bucket_mask = dates.dt.floor("h") == self.last_ts.floor("h")
        self.h1_count = int(bucket_mask.sum())
        self.h1_last_close = float(c.iloc[-1])
        return self

    def on_closed_bar(self, bar: Mapping[str, Any], parent_position: int = 0) -> dict[str, Any]:
        if self.last_ts is None:
            raise ValueError("V942_NOT_INITIALIZED")
        cur = self._rec(bar)
        t = pd.Timestamp(cur["Date"])
        if t <= self.last_ts:
            return {"status": "DUPLICATE", "Position": 0, "signal_reason": "V942_DUPLICATE_IGNORE"}
        delta = t - self.last_ts
        if delta < pd.Timedelta(minutes=5):
            raise ValueError("V942_INVALID_SUB5MIN_TIMESTAMP")
        # A real market/session gap is not an error. The exact recent-9-bar
        # continuity predicate below will remain false until nine bars line up.

        h, l, c, o, v = cur["High"], cur["Low"], cur["Close"], cur["Open"], cur["Volume"]
        tr = max(h - l, abs(h - self.prev_close), abs(l - self.prev_close))
        self.atr = self._atr_k.update(tr)
        vol_avg_exact = self._vol_k.update(self._prev_volume)

        bucket = str(t.floor("h"))
        if bucket != self.h1_bucket:
            self.h1_bucket = bucket
            self.h1_count = 0
        self.h1_count += 1
        self.h1_last_close = c
        if self.h1_count == 12 and t.minute == 55:
            self.h1_ema20 = self._ema20_k.update(c)
            self.h1_ema50 = self._ema50_k.update(c)

        tail = self.recent[-8:] + [cur]
        consecutive = (
            len(tail) == 9
            and all(
                tail[k]["Date"] - tail[k - 1]["Date"] == pd.Timedelta(minutes=5)
                for k in range(1, 9)
            )
        )
        inside = (
            self.recent[-1]["High"] <= self.recent[-2]["High"]
            and self.recent[-1]["Low"] >= self.recent[-2]["Low"]
        )
        body = abs(c - o) / max(h - l, 0.01)
        # Batch: rvol = v / np.maximum(volume_average, 1.)  (NaN propagates)
        rvol = float("nan") if isnan(vol_avg_exact) else v / max(vol_avg_exact, 1.0)
        stop = min([l] + [x["Low"] for x in self.recent[-4:]]) - 0.15 * self.atr
        risk = c - stop
        warmup = self.bar_index + 1 >= self.first_m5_index + self.minimum_history_bars
        flag = bool(
            t >= pd.Timestamp("2022-08-19 08:10:00")
            and warmup and consecutive and inside and c > o
            and c > self.recent[-2]["High"] + 0.08 * self.atr
            and body >= 0.80 and rvol >= 1.6 and self.h1_ema20 > self.h1_ema50
            and self.atr > 0 and risk > 0.50 * self.atr and risk < 3.5 * self.atr and risk >= 0.2
        )
        parent_position = int(parent_position)
        added = bool(flag and parent_position == 0)
        self.last_ts = t
        self.bar_index += 1
        self.prev_close = c
        self._prev_volume = v
        self.recent = (self.recent + [cur])[-9:]
        self.vol48 = (self.vol48 + [v])[-48:]
        return {
            "status": "PROCESSED",
            "Position": 1 if added else parent_position,
            "strategy_stop_loss": float(stop) if added else float("nan"),
            "strategy_target": float(c + 2.0 * risk) if added else float("nan"),
            "signal_reason": self.TAG if added else "",
            "candidate_added": added,
            "candidate_flag": bool(flag),
            "candidate_stop": float(stop),
            "candidate_target": float(c + 2.0 * risk),
        }

    def snapshot(self) -> dict[str, Any]:
        if self.last_ts is None:
            raise ValueError("V942_NOT_INITIALIZED")
        return {
            "version": self.VERSION,
            "minimum_history_bars": self.minimum_history_bars,
            "last_ts": str(self.last_ts),
            "bar_index": self.bar_index,
            "first_m5_index": self.first_m5_index,
            "atr": float(self.atr),
            "prev_close": float(self.prev_close),
            "recent": [dict(x, Date=str(x["Date"])) for x in self.recent],
            "vol48": list(self.vol48),
            "h1_ema20": float(self.h1_ema20),
            "h1_ema50": float(self.h1_ema50),
            "h1_bucket": str(self.h1_bucket),
            "h1_count": int(self.h1_count),
            "h1_last_close": float(self.h1_last_close),
            "prev_volume": float(self._prev_volume),
            "kernels": {"atr": self._atr_k.state(), "vol": self._vol_k.state(),
                        "ema20": self._ema20_k.state(), "ema50": self._ema50_k.state()},
        }

    def restore(self, snapshot: Mapping[str, Any], context: Any = None) -> "V942InsideEntryIncrementalState":
        if snapshot.get("version") != self.VERSION or int(snapshot.get("minimum_history_bars", -1)) != self.minimum_history_bars:
            raise ValueError("V942_SNAPSHOT_SCHEMA_MISMATCH")
        self.last_ts = pd.Timestamp(snapshot["last_ts"])
        self.bar_index = int(snapshot["bar_index"])
        self.first_m5_index = int(snapshot["first_m5_index"])
        self.atr = float(snapshot["atr"])
        self.prev_close = float(snapshot["prev_close"])
        self.recent = [self._rec(x) for x in snapshot["recent"]]
        self.vol48 = [float(x) for x in snapshot["vol48"]]
        self.h1_ema20 = float(snapshot["h1_ema20"])
        self.h1_ema50 = float(snapshot["h1_ema50"])
        self.h1_bucket = str(snapshot["h1_bucket"])
        self.h1_count = int(snapshot["h1_count"])
        self.h1_last_close = float(snapshot["h1_last_close"])
        self._prev_volume = float(snapshot["prev_volume"])
        k = snapshot["kernels"]
        self._atr_k = PandasEwmMean.from_state(k["atr"])
        self._vol_k = PandasRollingMean.from_state(k["vol"])
        self._ema20_k = PandasEwmMean.from_state(k["ema20"])
        self._ema50_k = PandasEwmMean.from_state(k["ema50"])
        # Plain floats in the snapshot are not bit-exact; kernels are authoritative.
        self.atr = self._atr_k.weighted
        self.h1_ema20 = self._ema20_k.weighted
        self.h1_ema50 = self._ema50_k.weighted
        return self

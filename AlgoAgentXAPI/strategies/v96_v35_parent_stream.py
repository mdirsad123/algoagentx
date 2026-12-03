"""Exact retained-state adapter for the V3.5 supply/demand parent component.

This is a parent *component*, not a complete V9.6 engine. It advances the
V3.5 zone/setup/trade state one closed M5 candle at a time and incrementally
updates its rolling ATR and completed-15m structure context. The broader
V9.32/V9.42 V62 arbitration and filter stack is intentionally not represented
here; callers must not mark the complete strategy native-ready based on this
component alone.
"""
from __future__ import annotations

import base64
from collections import deque
from datetime import timedelta
import inspect
import json
import zlib
from io import StringIO
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .v64_hybrid_incremental import (
    ActiveSetup,
    SRZone,
    XAUUSD5MSupplyDemandRejectionV35CandidateA as _V35Base,
)


class _V35StreamingEngine(_V35Base):
    def __init__(self, df: pd.DataFrame, **kwargs):
        super().__init__(df, **kwargs)
        self._v96_stream_ready = False
        self._v96_stream_len = 0
        self._v96_tr_tail: deque[float] = deque(maxlen=max(1, self.atr_period))
        self._v96_htf: dict[str, Any] = {}

    def _atr(self, df: pd.DataFrame) -> pd.Series:
        if not self._v96_stream_ready:
            return super()._atr(df)
        if len(df) != self._v96_stream_len + 1 or "_rr_atr" not in df.columns:
            raise RuntimeError("V35_STREAM_ATR_PREFIX_MISMATCH")
        last = df.iloc[-1]
        prev_close = float(df.iloc[-2]["Close"])
        high, low = float(last["High"]), float(last["Low"])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        self._v96_tr_tail.append(float(tr))
        value = float(sum(self._v96_tr_tail) / len(self._v96_tr_tail))
        values = pd.to_numeric(df["_rr_atr"], errors="coerce").to_numpy(dtype=float, copy=True)
        values[-1] = value
        return pd.Series(values, index=df.index, dtype=float)

    @staticmethod
    def _bias_snapshot(highs: list[float], lows: list[float], available_time: pd.Timestamp) -> dict:
        last_high = highs[-1] if highs else None
        previous_high = highs[-2] if len(highs) >= 2 else None
        last_low = lows[-1] if lows else None
        previous_low = lows[-2] if len(lows) >= 2 else None
        bias, reason = "NEUTRAL", "INSUFFICIENT_CONFIRMED_SWINGS"
        if None not in (last_high, previous_high, last_low, previous_low):
            if last_high > previous_high and last_low > previous_low:
                bias, reason = "BULLISH", "HH_AND_HL"
            elif last_high < previous_high and last_low < previous_low:
                bias, reason = "BEARISH", "LH_AND_LL"
            else:
                reason = "MIXED_STRUCTURE"
        return {
            "available_time": pd.Timestamp(available_time).isoformat(),
            "bias": bias,
            "reason": reason,
            "last_swing_high": last_high,
            "previous_swing_high": previous_high,
            "last_swing_low": last_low,
            "previous_swing_low": previous_low,
        }

    def _bootstrap_htf_stream(self, df: pd.DataFrame, source_minutes: int) -> dict:
        expected = int(self.htf_timeframe_minutes / source_minutes)
        htf = self._build_complete_15m(df, source_minutes)
        snapshots = self._build_15m_structure_snapshots(htf) if not htf.empty else []
        highs: list[float] = []
        lows: list[float] = []
        tail_limit = self.htf_swing_left + self.htf_swing_right + 1
        tail = htf.tail(tail_limit)[["Date", "Open", "High", "Low", "Close"]].to_dict("records") if not htf.empty else []
        if not htf.empty:
            # Reconstruct the last two confirmed pivots independently using the
            # exact pivot inequality and confirmation index from the batch path.
            hh = htf["High"].to_numpy(dtype=float)
            ll = htf["Low"].to_numpy(dtype=float)
            left, right = self.htf_swing_left, self.htf_swing_right
            for j in range(left, len(htf) - right):
                ph = hh[j]
                pl = ll[j]
                if ph > np.max(hh[j-left:j]) and ph >= np.max(hh[j+1:j+right+1]):
                    highs.append(float(ph))
                if pl < np.min(ll[j-left:j]) and pl <= np.min(ll[j+1:j+right+1]):
                    lows.append(float(pl))
            highs = highs[-2:]
            lows = lows[-2:]
            current = snapshots[-1] if snapshots else None
        else:
            current = None
        last_date = pd.Timestamp(df.iloc[-1]["Date"])
        bucket = last_date.floor("15min")
        bucket_rows = df.loc[pd.to_datetime(df["Date"]).dt.floor("15min").eq(bucket)]
        count = int(len(bucket_rows))
        current_bucket = {
            "key": bucket.isoformat(),
            "count": count,
            "open": float(bucket_rows.iloc[0]["Open"]),
            "high": float(bucket_rows["High"].max()),
            "low": float(bucket_rows["Low"].min()),
            "close": float(bucket_rows.iloc[-1]["Close"]),
            "finalized": bool(count == expected and not htf.empty and pd.Timestamp(htf.iloc[-1]["Date"]) == bucket),
        }
        return {
            "expected_count": expected,
            "htf_count": int(len(htf)),
            "tail": [dict(x, Date=pd.Timestamp(x["Date"]).isoformat()) for x in tail],
            "confirmed_highs": highs,
            "confirmed_lows": lows,
            "snapshot": current,
            "bucket": current_bucket,
        }

    def _advance_htf_stream(self, row: pd.Series) -> None:
        state = self._v96_htf
        t = pd.Timestamp(row["Date"])
        bucket = t.floor("15min")
        current = state["bucket"]
        current_key = pd.Timestamp(current["key"])
        if bucket < current_key:
            raise RuntimeError("V35_HTF_TIME_REWIND")
        if bucket != current_key:
            current = {
                "key": bucket.isoformat(), "count": 0,
                "open": float(row["Open"]), "high": float(row["High"]),
                "low": float(row["Low"]), "close": float(row["Close"]),
                "finalized": False,
            }
            state["bucket"] = current
        else:
            if current["finalized"]:
                raise RuntimeError("V35_HTF_LATE_EXTRA_CANDLE_AFTER_COMPLETE_BUCKET")
            current["high"] = max(float(current["high"]), float(row["High"]))
            current["low"] = min(float(current["low"]), float(row["Low"]))
            current["close"] = float(row["Close"])
        current["count"] += 1
        if current["count"] > state["expected_count"]:
            raise RuntimeError("V35_HTF_BUCKET_COUNT_EXCEEDED")
        if current["count"] != state["expected_count"]:
            return
        current["finalized"] = True
        htf_bar = {
            "Date": bucket,
            "Open": float(current["open"]),
            "High": float(current["high"]),
            "Low": float(current["low"]),
            "Close": float(current["close"]),
        }
        tail = state["tail"]
        tail.append({k: (v.isoformat() if k == "Date" else v) for k, v in htf_bar.items()})
        keep = self.htf_swing_left + self.htf_swing_right + 1
        if len(tail) > keep:
            del tail[:-keep]
        state["htf_count"] += 1
        if len(tail) == keep:
            pivot_i = len(tail) - self.htf_swing_right - 1
            pivot = tail[pivot_i]
            prev = tail[pivot_i-self.htf_swing_left:pivot_i]
            nxt = tail[pivot_i+1:pivot_i+1+self.htf_swing_right]
            if float(pivot["High"]) > max(float(x["High"]) for x in prev) and float(pivot["High"]) >= max(float(x["High"]) for x in nxt):
                state["confirmed_highs"].append(float(pivot["High"]))
                state["confirmed_highs"] = state["confirmed_highs"][-2:]
            if float(pivot["Low"]) < min(float(x["Low"]) for x in prev) and float(pivot["Low"]) <= min(float(x["Low"]) for x in nxt):
                state["confirmed_lows"].append(float(pivot["Low"]))
                state["confirmed_lows"] = state["confirmed_lows"][-2:]
        state["snapshot"] = self._bias_snapshot(
            state["confirmed_highs"], state["confirmed_lows"], bucket + pd.Timedelta(minutes=15)
        )

    def _attach_15m_context(self, df: pd.DataFrame, source_minutes: int) -> pd.DataFrame:
        if not self._v96_stream_ready:
            return super()._attach_15m_context(df, source_minutes)
        if len(df) != self._v96_stream_len + 1:
            raise RuntimeError("V35_STREAM_HTF_PREFIX_MISMATCH")
        if not self.htf_context_enabled:
            df.loc[df.index[-1], "htf_15m_bias"] = "NEUTRAL"
            df.loc[df.index[-1], "htf_15m_structure_reason"] = "HTF_CONTEXT_DISABLED"
            for key in ("last_swing_high", "previous_swing_high", "last_swing_low", "previous_swing_low"):
                df.loc[df.index[-1], "htf_15m_" + key] = pd.NA
            return df
        self._advance_htf_stream(df.iloc[-1])
        snap = self._v96_htf.get("snapshot")
        decision = pd.Timestamp(df.iloc[-1]["Date"]) + pd.Timedelta(minutes=source_minutes)
        if snap is None or pd.Timestamp(snap["available_time"]) > decision:
            values = {
                "bias": "NEUTRAL", "reason": "INSUFFICIENT_CONFIRMED_SWINGS",
                "last_swing_high": None, "previous_swing_high": None,
                "last_swing_low": None, "previous_swing_low": None,
            }
        else:
            values = snap
        idx = df.index[-1]
        df.loc[idx, "htf_15m_bias"] = values["bias"]
        df.loc[idx, "htf_15m_structure_reason"] = values["reason"]
        for key in ("last_swing_high", "previous_swing_high", "last_swing_low", "previous_swing_low"):
            v = values.get(key)
            df.loc[idx, "htf_15m_" + key] = pd.NA if v is None else float(v)
        return df


class V96V35ParentComponent:
    """V3.5 retained-state component with real one-bar updates and JSON state."""
    VERSION = "V96_V35_PARENT_COMPONENT_V1"
    LIVE_INCREMENTAL_VERSION = 1

    def __init__(self, history: pd.DataFrame | None = None, **params):
        self.params = dict(params)
        self.engine: _V35StreamingEngine | None = None
        self.last_candle: dict[str, Any] | None = None
        self.last_output: dict[str, Any] | None = None
        self.processed_bars = 0
        self._initialized = False
        if history is not None:
            self.initialize(history, {"params": self.params})

    @staticmethod
    def _bar_dict(row: Mapping[str, Any]) -> dict[str, Any]:
        t = pd.Timestamp(row["Date"])
        values = {k: (t.isoformat() if k == "Date" else float(row.get(k, 0.0)))
                  for k in ("Date", "Open", "High", "Low", "Close", "Volume")}
        if not np.isfinite([values[k] for k in ("Open", "High", "Low", "Close", "Volume")]).all():
            raise ValueError("V35_INVALID_OHLCV")
        if values["High"] < max(values["Open"], values["Close"]) or values["Low"] > min(values["Open"], values["Close"]) or values["High"] < values["Low"]:
            raise ValueError("V35_INVALID_OHLC_ENVELOPE")
        return values

    def initialize(self, history: pd.DataFrame, context: Mapping[str, Any] | None = None):
        if self._initialized:
            raise RuntimeError("V35_ALREADY_INITIALIZED")
        if not isinstance(history, pd.DataFrame) or history.empty:
            raise ValueError("V35_HISTORY_REQUIRED")
        frame = history.copy().reset_index(drop=True)
        required = ["Date", "Open", "High", "Low", "Close"]
        missing = [x for x in required if x not in frame]
        if missing:
            raise ValueError("V35_HISTORY_MISSING_COLUMNS:" + ",".join(missing))
        frame["Date"] = pd.to_datetime(frame["Date"])
        if frame.Date.isna().any() or frame.Date.duplicated().any() or not frame.Date.is_monotonic_increasing:
            raise ValueError("V35_HISTORY_TIMESTAMPS_INVALID")
        if frame.Date.diff().dropna().lt(pd.Timedelta(minutes=5)).any():
            raise ValueError("V35_HISTORY_SUB5MIN_CANDLE")
        for k in ("Open", "High", "Low", "Close"):
            frame[k] = pd.to_numeric(frame[k], errors="raise").astype(float)
        if "Volume" not in frame:
            frame["Volume"] = 0.0
        frame["Volume"] = pd.to_numeric(frame["Volume"], errors="raise").astype(float)
        if not np.isfinite(frame[["Open", "High", "Low", "Close", "Volume"]].to_numpy(float)).all():
            raise ValueError("V35_HISTORY_NONFINITE_OHLCV")
        params = dict((context or {}).get("params") or self.params)
        self.engine = _V35StreamingEngine(frame, **params)
        generated = self.engine.generate()
        if not isinstance(generated, pd.DataFrame) or len(generated) != len(frame):
            raise RuntimeError("V35_WARMUP_GENERATE_INVALID")
        state = self.engine._live_v35_state
        if not isinstance(state, dict) or not isinstance(state.get("df"), pd.DataFrame):
            raise RuntimeError("V35_WARMUP_STATE_NOT_CREATED")
        source_minutes = int(self.engine._detected_source_timeframe_minutes)
        if self.engine.htf_context_enabled and source_minutes != 5:
            raise ValueError("V35_NATIVE_PARENT_COMPONENT_REQUIRES_M5")
        df = state["df"]
        tr = np.maximum.reduce([
            df["High"].to_numpy(float) - df["Low"].to_numpy(float),
            np.abs(df["High"].to_numpy(float) - np.r_[np.nan, df["Close"].to_numpy(float)[:-1]]),
            np.abs(df["Low"].to_numpy(float) - np.r_[np.nan, df["Close"].to_numpy(float)[:-1]]),
        ])
        tr[0] = float(df.iloc[0]["High"] - df.iloc[0]["Low"])
        self.engine._v96_tr_tail = deque(tr[-self.engine.atr_period:].tolist(), maxlen=self.engine.atr_period)
        self.engine._v96_stream_len = len(df)
        self.engine._v96_htf = self.engine._bootstrap_htf_stream(df, source_minutes)
        self.engine._v96_stream_ready = True
        self.engine.df = df
        self.processed_bars = len(df)
        self.last_candle = self._bar_dict(df.iloc[-1].to_dict())
        self.last_output = self._row_output(df.iloc[-1])
        self._initialized = True
        return generated

    @staticmethod
    def _row_output(row: pd.Series) -> dict[str, Any]:
        out = {}
        for key in ("Date", "Open", "High", "Low", "Close", "Volume", "Position", "strategy_stop_loss", "strategy_target", "signal_reason"):
            if key not in row.index:
                continue
            value = row[key]
            if pd.isna(value):
                out[key] = None
            elif key == "Date":
                out[key] = pd.Timestamp(value).isoformat()
            elif isinstance(value, (np.integer, np.floating)):
                out[key] = value.item()
            else:
                out[key] = value
        return out

    def on_closed_bar(self, bar: Mapping[str, Any]):
        if not self._initialized or self.engine is None:
            raise RuntimeError("V35_NOT_INITIALIZED")
        current = self._bar_dict(bar)
        t = pd.Timestamp(current["Date"])
        last_t = pd.Timestamp(self.last_candle["Date"])
        if t == last_t:
            if current == self.last_candle:
                return {**(self.last_output or {}), "status": "DUPLICATE_IGNORED"}
            raise ValueError("V35_CONFLICTING_DUPLICATE_CANDLE")
        if t < last_t:
            raise ValueError("V35_OUT_OF_ORDER_CANDLE")
        delta = t - last_t
        if delta < pd.Timedelta(minutes=5) or delta % pd.Timedelta(minutes=5) != pd.Timedelta(0):
            raise ValueError("V35_INVALID_M5_INTERVAL")
        result = self.engine.advance_live_v35(current)
        self.engine._v96_stream_len += 1
        self.engine.df = self.engine._live_v35_state["df"]
        self.processed_bars += 1
        self.last_candle = current
        self.last_output = self._row_output(result.iloc[-1])
        return {**self.last_output, "status": "PROCESSED", "bars_processed": 1}

    @staticmethod
    def _json_safe(value: Any) -> Any:
        if value is None or value is pd.NA:
            return None
        if isinstance(value, pd.Timestamp):
            return value.isoformat()
        if isinstance(value, np.generic):
            value = value.item()
        if isinstance(value, float) and not np.isfinite(value):
            return None
        if isinstance(value, dict):
            return {str(k): V96V35ParentComponent._json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, deque)):
            return [V96V35ParentComponent._json_safe(v) for v in value]
        if isinstance(value, (str, int, float, bool)):
            return value
        raise TypeError("V35_SNAPSHOT_UNSUPPORTED_TYPE:" + type(value).__name__)

    @staticmethod
    def _zone_dump(zone: SRZone | None):
        return None if zone is None else V96V35ParentComponent._json_safe(zone.__dict__)

    @staticmethod
    def _setup_dump(setup: ActiveSetup | None):
        if setup is None:
            return None
        data = dict(setup.__dict__)
        data["zone"] = V96V35ParentComponent._zone_dump(setup.zone)
        return V96V35ParentComponent._json_safe(data)

    def snapshot(self) -> dict[str, Any]:
        if not self._initialized or self.engine is None:
            raise RuntimeError("V35_NOT_INITIALIZED")
        engine = self.engine
        state = engine._live_v35_state
        df_json = state["df"].to_json(orient="split", date_format="iso", date_unit="ns", double_precision=15)
        compressed = base64.b64encode(zlib.compress(df_json.encode("utf-8"), level=6)).decode("ascii")
        sig = inspect.signature(_V35Base.__init__)
        config_keys = [k for k in sig.parameters if k not in ("self", "df", "kwargs")]
        params = {k: getattr(engine, k) for k in config_keys if hasattr(engine, k)}
        return {
            "version": self.VERSION,
            "params": self._json_safe(params),
            "df_zlib_b64": compressed,
            "engine_state": {
                "zones": [self._zone_dump(z) for z in state["zones"]],
                "active_short": self._setup_dump(state["active_short"]),
                "active_long": self._setup_dump(state["active_long"]),
                "resistance_sequence": int(state["resistance_sequence"]),
                "support_sequence": int(state["support_sequence"]),
                "setup_sequence": int(state["setup_sequence"]),
                "counts": self._json_safe(engine._counts),
                "diagnostic_rows": self._json_safe(engine._diagnostic_rows),
                "rejection_reasons": self._json_safe(engine._rejection_reasons),
                "entries_by_day": self._json_safe(engine._entries_by_day),
                "entries_by_month": self._json_safe(engine._entries_by_month),
                "last_entry_index": engine._last_entry_index,
                "open_trade": self._json_safe(engine._open_trade),
                "same_day_loss_streak": int(engine._same_day_loss_streak),
                "loss_streak_day": engine._loss_streak_day,
                "cooldown_remaining": int(engine._cooldown_remaining),
                "detected_source_timeframe_minutes": int(engine._detected_source_timeframe_minutes),
                "htf_bar_count": int(engine._htf_bar_count),
                "stream_len": int(engine._v96_stream_len),
                "tr_tail": list(engine._v96_tr_tail),
                "htf_stream": self._json_safe(engine._v96_htf),
            },
            "processed_bars": int(self.processed_bars),
            "last_candle": self.last_candle,
            "last_output": self.last_output,
        }

    def restore(self, snapshot: Mapping[str, Any], context: Mapping[str, Any] | None = None):
        if snapshot.get("version") != self.VERSION:
            raise ValueError("V35_SNAPSHOT_VERSION_MISMATCH")
        payload = zlib.decompress(base64.b64decode(snapshot["df_zlib_b64"], validate=True)).decode("utf-8")
        df = pd.read_json(StringIO(payload), orient="split")
        df["Date"] = pd.to_datetime(df["Date"])
        params = dict(snapshot["params"])
        engine = _V35StreamingEngine(df[[c for c in df.columns if c in ("Date", "Open", "High", "Low", "Close", "Volume")]], **params)
        st = snapshot["engine_state"]
        zones = [SRZone(**z) for z in st["zones"]]
        zone_by_id = {z.zone_id: z for z in zones}
        def setup_load(data):
            if data is None:
                return None
            zdata = data["zone"]
            zone = zone_by_id.get(zdata["zone_id"]) or SRZone(**zdata)
            kw = dict(data)
            kw["zone"] = zone
            return ActiveSetup(**kw)
        engine._live_v35_state = {
            "df": df,
            "zones": zones,
            "active_zones": [z for z in zones if not z.broken and not z.consumed and z.lifecycle != "EXPIRED" and (len(df) - 1 - z.available_index) <= engine.max_zone_age],
            "active_short": setup_load(st["active_short"]),
            "active_long": setup_load(st["active_long"]),
            "resistance_sequence": int(st["resistance_sequence"]),
            "support_sequence": int(st["support_sequence"]),
            "setup_sequence": int(st["setup_sequence"]),
        }
        engine._counts = dict(st["counts"])
        engine._diagnostic_rows = list(st["diagnostic_rows"])
        engine._rejection_reasons = dict(st["rejection_reasons"])
        engine._entries_by_day = dict(st["entries_by_day"])
        engine._entries_by_month = dict(st["entries_by_month"])
        engine._last_entry_index = st["last_entry_index"]
        engine._open_trade = st["open_trade"]
        engine._same_day_loss_streak = int(st["same_day_loss_streak"])
        engine._loss_streak_day = st["loss_streak_day"]
        engine._cooldown_remaining = int(st["cooldown_remaining"])
        engine._detected_source_timeframe_minutes = int(st["detected_source_timeframe_minutes"])
        engine._htf_bar_count = int(st["htf_bar_count"])
        engine._v96_stream_len = int(st["stream_len"])
        engine._v96_tr_tail = deque([float(x) for x in st["tr_tail"]], maxlen=max(1, engine.atr_period))
        engine._v96_htf = dict(st["htf_stream"])
        engine._v96_stream_ready = True
        engine.df = df.copy()
        self.engine = engine
        self.params = params
        self.processed_bars = int(snapshot["processed_bars"])
        self.last_candle = dict(snapshot["last_candle"])
        self.last_output = dict(snapshot["last_output"])
        self._initialized = True
        return self


__all__ = ["V96V35ParentComponent"]

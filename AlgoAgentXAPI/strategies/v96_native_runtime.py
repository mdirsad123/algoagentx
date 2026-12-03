"""AlgoAgentX XAUUSD M5 V9.6 runtime: full-history (Mode A) + incremental (Mode B).

Mode A - FULL_HISTORY (``generate()``):
    frozen V9.32 parent over the complete supplied history (V3.5 ledger from
    the retained V3.5 engine injected through the source's existing seam),
    V9.42 INSIDE_BREAK add-only overlay, optional V9.5 BOS_RETEST historical
    allowlist, then the causal N8/RM1 filter replayed bar by bar.

Mode B - INCREMENTAL (``initialize()`` + ``on_closed_bar()``):
    the same rules one closed M5 candle at a time with bounded retained state:
      * V9.32 parent  -> V932WindowedExactParent (retained exact V3.5 stream +
                         frozen-source evaluation on a bounded candle window,
                         validated row-by-row against full history),
      * V9.42         -> V942InsideEntryIncrementalState (bit-exact kernels),
      * V9.5 BOS      -> V95BOSRetestIncrementalState + allowlist gate (opt-in),
      * N8/RM1        -> V96N8RM1CausalState (identical state machine to Mode A).
    Snapshot/restore serialise only bounded state (no candle history beyond
    the parent window); restart does not require an 80K warmup.

Neither mode blocks the other: Mode A is always available as the reference and
fallback.  Broker execution approval is NOT granted by this module: the runner
still requires the DB-bound extended-parity approval report and operator flags
(``retained_strategy_state.is_opted_in``).  ``LIVE_APPROVED`` stays False.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any, Mapping

import numpy as np
import pandas as pd

from strategies.v942_inside_entry_incremental_state import V942InsideEntryIncrementalState
from strategies.v95_bos_retest_incremental_state import (
    V95BOSRetestIncrementalState,
    V95HistoricalAllowlistGate,
)
from strategies.v96_n8_rm1_causal_state import V96N8RM1CausalState
from strategies.v96_windowed_parent import V932WindowedExactParent
from strategies import v96_batch_reference as batch_reference

log = logging.getLogger(__name__)

M5 = pd.Timedelta(minutes=5)
_OUT_KEYS = ("Position", "strategy_stop_loss", "strategy_target", "signal_reason")


class V96NativeIncrementalStrategy:
    """XAUUSD M5 V9.6 with independent full-history and incremental execution."""

    LIVE_INCREMENTAL_VERSION = 1
    LIVE_INCREMENTAL_NATIVE = True
    # Code-level eligibility for the native bridge (loader). This is NOT broker
    # approval: retained_strategy_state.is_opted_in() still requires the
    # DB-bound, operator-committed extended parity report and enable flags.
    NATIVE_INCREMENTAL_RELEASE_ELIGIBLE = True
    LIVE_INCREMENTAL_GAP_TOLERANT = True
    LIVE_INCREMENTAL_STATE_SCHEMA_VERSION = 4
    RESEARCH_ONLY = False
    LIVE_APPROVED = False
    VERSION = "XAUUSD_M5_V9_6_NATIVE_WINDOWED_EXACT_V4"
    REQUIRED_HISTORY_BARS = 80_000
    PARENT_ENGINE_MODE = "V932_RETAINED_V35_BOUNDED_WINDOW_EXACT"
    BOS_POLICY_DISABLED = "V95_BOS_RETEST_DISABLED_V932_BASELINE_UNCHANGED"
    BOS_POLICY_ALLOWLIST = "V95_BOS_RETEST_HISTORICAL_ALLOWLIST_ONLY"
    BOS_POLICY = BOS_POLICY_DISABLED
    BOS_ENABLED_DEFAULT = False
    N8_POLICY = "CAUSAL_NEXT_OPEN_STOP_FIRST"
    SNAPSHOT_MODE = "BOUNDED_RETAINED_STATE"
    # Remaining documented limitations (not release blockers of the engine).
    KNOWN_LIMITATIONS = (
        "v912_next_bar_contiguity_assumed_at_right_edge",
        "numerical_ties_at_fitted_thresholds_follow_window_float_path",
        "bos_future_inference_model_unavailable_allowlist_is_historical_only",
    )
    RELEASE_BLOCKERS: tuple[str, ...] = ()
    PARENT_CLASS = V932WindowedExactParent

    def __init__(self, df: pd.DataFrame, **kwargs):
        self.df = self._validate_history_frame(df)
        self.params = dict(kwargs)
        self.v96_filter_enabled = bool(self.params.pop("v96_filter_enabled", True))
        if not self.v96_filter_enabled:
            raise ValueError("V96_N8_RM1_FILTER_CANNOT_BE_DISABLED_IN_THIS_RUNTIME")
        self.warmup_m5_bars = int(self.params.pop("v95_warmup_m5_bars", self.REQUIRED_HISTORY_BARS))
        self.target_rr = float(self.params.pop("v95_target_rr", 2.0))
        self.window_bars = int(self.params.pop("v96_parent_window_bars", V932WindowedExactParent.DEFAULT_WINDOW_BARS))
        raw_bos_enabled = self.params.pop("v95_bos_enabled", self.BOS_ENABLED_DEFAULT)
        if isinstance(raw_bos_enabled, str):
            normalized = raw_bos_enabled.strip().lower()
            if normalized not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
                raise ValueError("V96_INVALID_V95_BOS_ENABLED_FLAG")
            self.bos_enabled = normalized in {"true", "1", "yes", "on"}
        elif isinstance(raw_bos_enabled, (bool, int, np.integer)) and raw_bos_enabled in (0, 1, False, True):
            self.bos_enabled = bool(raw_bos_enabled)
        else:
            raise ValueError("V96_INVALID_V95_BOS_ENABLED_FLAG")
        self.bos_policy = self.BOS_POLICY_ALLOWLIST if self.bos_enabled else self.BOS_POLICY_DISABLED
        if self.warmup_m5_bars != self.REQUIRED_HISTORY_BARS or not np.isclose(self.target_rr, 2.0):
            raise ValueError("V96_NATIVE_REQUIRES_80000_M5_BARS_AND_TARGET_RR_2")
        self._parent: V932WindowedExactParent | None = None
        self._generated: pd.DataFrame | None = None
        self._generated_history_sha256: str | None = None
        self._v942: V942InsideEntryIncrementalState | None = None
        self._v95: V95BOSRetestIncrementalState | None = None
        self._bos_gate: V95HistoricalAllowlistGate | None = None
        self._n8: V96N8RM1CausalState | None = None
        self._initialized = False
        self._last_bar: dict[str, Any] | None = None
        self._last_output: dict[str, Any] | None = None
        self._bars_processed = 0
        self._diagnostics: dict[str, Any] = {}

    # ------------------------------------------------------------------ utils
    @staticmethod
    def _validate_history_frame(df: pd.DataFrame) -> pd.DataFrame:
        if not isinstance(df, pd.DataFrame) or df.empty:
            raise ValueError("V96_NATIVE_HISTORY_EMPTY")
        required = ("Date", "Open", "High", "Low", "Close")
        missing = [key for key in required if key not in df.columns]
        if missing:
            raise ValueError("V96_NATIVE_HISTORY_MISSING_COLUMNS:" + ",".join(missing))
        frame = df.copy().reset_index(drop=True)
        frame["Date"] = pd.to_datetime(frame["Date"], errors="raise")
        if frame["Date"].dt.tz is not None:
            frame["Date"] = frame["Date"].dt.tz_convert("UTC").dt.tz_localize(None)
        if frame["Date"].isna().any() or frame["Date"].duplicated().any() or not frame["Date"].is_monotonic_increasing:
            raise ValueError("V96_NATIVE_HISTORY_TIMESTAMP_ORDER_INVALID")
        for key in ("Open", "High", "Low", "Close"):
            frame[key] = pd.to_numeric(frame[key], errors="raise").astype(float)
        if "Volume" not in frame:
            frame["Volume"] = 0.0
        frame["Volume"] = pd.to_numeric(frame["Volume"], errors="raise").astype(float)
        values = frame[["Open", "High", "Low", "Close", "Volume"]].to_numpy(dtype=float)
        if not np.isfinite(values).all() or (values[:, 4] < 0).any():
            raise ValueError("V96_NATIVE_HISTORY_NONFINITE_OR_NEGATIVE_VOLUME")
        if (values[:, 1] < np.maximum.reduce((values[:, 0], values[:, 2], values[:, 3]))).any():
            raise ValueError("V96_NATIVE_HISTORY_HIGH_ENVELOPE_INVALID")
        if (values[:, 2] > np.minimum.reduce((values[:, 0], values[:, 1], values[:, 3]))).any():
            raise ValueError("V96_NATIVE_HISTORY_LOW_ENVELOPE_INVALID")
        return frame[["Date", "Open", "High", "Low", "Close", "Volume"]]

    @staticmethod
    def _frame_sha(frame: pd.DataFrame) -> str:
        h = hashlib.sha256()
        h.update(frame["Date"].to_numpy(dtype="datetime64[ns]").view("i8").tobytes())
        h.update(np.ascontiguousarray(frame[["Open", "High", "Low", "Close", "Volume"]].to_numpy(dtype="<f8")).tobytes())
        return h.hexdigest()

    @staticmethod
    def _bar(bar: Mapping[str, Any]) -> dict[str, Any]:
        ts = pd.Timestamp(bar.get("Date", bar.get("candle_time")))
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        out = {"Date": ts}
        for key in ("Open", "High", "Low", "Close", "Volume"):
            raw = bar.get(key, bar.get(key.lower(), 0.0 if key == "Volume" else None))
            if raw is None:
                raise ValueError(f"V96_NATIVE_BAR_MISSING_{key.upper()}")
            out[key] = float(raw)
        vals = [out[k] for k in ("Open", "High", "Low", "Close", "Volume")]
        if not all(np.isfinite(vals)) or out["Volume"] < 0:
            raise ValueError("V96_NATIVE_BAR_NONFINITE")
        if out["High"] < max(out["Open"], out["Low"], out["Close"]) or out["Low"] > min(out["Open"], out["High"], out["Close"]):
            raise ValueError("V96_NATIVE_BAR_OHLC_ENVELOPE_INVALID")
        return out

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
            return {str(k): V96NativeIncrementalStrategy._json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [V96NativeIncrementalStrategy._json_safe(v) for v in value]
        if isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    def _params_sha(self) -> str:
        identity = {"params": self.params, "bos": self.bos_enabled, "window": self.window_bars,
                    "warmup": self.warmup_m5_bars, "rr": self.target_rr}
        return hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()

    # ------------------------------------------------------------- Mode A
    def _bos_merge(self, baseline: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, Any]]:
        diag = {"v95_bos_enabled": bool(self.bos_enabled), "v95_bos_detector_ran": bool(self.bos_enabled),
                "v95_bos_policy": self.bos_policy, "v95_raw_bos_candidates": 0,
                "v95_allowlist_events": 0, "v95_bos_applied": 0}
        if not self.bos_enabled:
            return baseline, diag
        base_pos = pd.to_numeric(baseline["Position"], errors="coerce").fillna(0).to_numpy(dtype=int)
        additions = batch_reference.v95_build_smc_additions(
            self.df, base_pos, warmup_m5_bars=self.warmup_m5_bars,
            target_rr=self.target_rr, enabled_families=("BOS_RETEST",))
        events = batch_reference._v95_load_embedded_events()
        merged, bos_diag = batch_reference._v95_merge_allowlisted_events(
            self.df, baseline, additions, events, warmup_m5_bars=self.warmup_m5_bars)
        diag.update({
            "v95_raw_bos_candidates": int(pd.to_numeric(additions["Position"], errors="coerce").fillna(0).ne(0).sum()),
            "v95_allowlist_events": int(len(events)),
            "v95_bos_applied": int(bos_diag.get("bos_events_applied", 0)),
        })
        return merged.copy().reset_index(drop=True), diag

    def generate(self) -> pd.DataFrame:
        """Mode A: full-history evaluation; also primes Mode B state."""
        if self._initialized:
            raise RuntimeError("V96_NATIVE_GENERATE_AFTER_INITIALIZE")
        if self._generated is not None:
            return self._generated.copy()
        if len(self.df) < self.REQUIRED_HISTORY_BARS:
            raise ValueError(f"V96_NATIVE_REQUIRES_{self.REQUIRED_HISTORY_BARS}_BARS_GOT_{len(self.df)}")
        started = time.perf_counter()
        self._parent = V932WindowedExactParent(window_bars=self.window_bars, **self.params)
        parent = self._parent.warmup(self.df)
        parent_seconds = time.perf_counter() - started
        if len(parent) != len(self.df) or not {"Position", "strategy_stop_loss", "strategy_target"} <= set(parent):
            raise RuntimeError("V96_NATIVE_PARENT_WARMUP_INVALID")
        overlay_started = time.perf_counter()
        mask, stops, targets = batch_reference.v942_additional_closed_candle_mask(self.df, parent)
        mask = np.asarray(mask, dtype=bool)
        baseline = parent.copy().reset_index(drop=True)
        if mask.any():
            baseline.loc[mask, "Position"] = 1
            baseline.loc[mask, "strategy_stop_loss"] = np.asarray(stops, dtype=float)[mask]
            baseline.loc[mask, "strategy_target"] = np.asarray(targets, dtype=float)[mask]
            baseline.loc[mask, "signal_reason"] = batch_reference.V942_LABEL
        merged, bos_diag = self._bos_merge(baseline)
        self._v942 = V942InsideEntryIncrementalState(self.REQUIRED_HISTORY_BARS).initialize(self.df)
        self._v95 = self._bos_gate = None
        if self.bos_enabled:
            self._v95 = V95BOSRetestIncrementalState(self.warmup_m5_bars, self.target_rr).initialize(self.df)
            self._bos_gate = V95HistoricalAllowlistGate(batch_reference._v95_load_embedded_events())
            for reason, ts in zip(merged["signal_reason"].astype(str), merged["Date"]):
                if "BOS_RETEST" in reason and "V9.5" in reason:
                    self._bos_gate.seen.add(V95BOSRetestIncrementalState._timestamp(ts))
        self._n8 = V96N8RM1CausalState(minimum_history_bars=self.REQUIRED_HISTORY_BARS)
        self._n8._reset()
        positions, stops_out, targets_out, reasons = [], [], [], []
        for bar, sig in zip(self.df.to_dict("records"), merged[["Position", *_OUT_KEYS[1:]]].to_dict("records")):
            res = self._n8.on_closed_bar(bar, sig)
            positions.append(int(res.get("Position", 0) or 0))
            stops_out.append(res.get("strategy_stop_loss", float("nan")))
            targets_out.append(res.get("strategy_target", float("nan")))
            reasons.append(res.get("signal_reason", "") or "")
        result = merged.copy().reset_index(drop=True)
        result["Position"] = positions
        result["strategy_stop_loss"] = pd.to_numeric(pd.Series(stops_out), errors="coerce").astype(float)
        result["strategy_target"] = pd.to_numeric(pd.Series(targets_out), errors="coerce").astype(float)
        result["signal_reason"] = reasons
        for key in ("Open", "High", "Low", "Close", "Volume"):
            result[key] = self.df[key].to_numpy()
        overlay_seconds = time.perf_counter() - overlay_started
        self._generated = result
        self._generated_history_sha256 = self._frame_sha(self.df)
        last = self.df.iloc[-1]
        self._last_bar = self._bar(last.to_dict())
        self._last_output = self._row_out(result.iloc[-1].to_dict())
        self._diagnostics.update({
            "version": self.VERSION, "history_bars": int(len(self.df)),
            "last_timestamp": str(last["Date"]), "v942_additional_signals": int(mask.sum()), **bos_diag,
            "parent_warmup_seconds": round(parent_seconds, 3),
            "v35_warmup_seconds": round(self._parent.last_seconds.get("v35_warmup", 0.0), 3),
            "overlay_warmup_seconds": round(overlay_seconds, 3),
            "total_warmup_seconds": round(time.perf_counter() - started, 3),
        })
        log.info("V96_NATIVE_WARMUP_COMPLETE bars=%s last=%s parent_mode=%s window=%s v942=%s bos=%s parent_sec=%.3f overlay_sec=%.3f total_sec=%.3f",
                 len(self.df), last["Date"], self.PARENT_ENGINE_MODE, self.window_bars,
                 int(mask.sum()), bos_diag.get("v95_bos_applied"), parent_seconds, overlay_seconds,
                 self._diagnostics["total_warmup_seconds"])
        return result.copy()

    @staticmethod
    def _row_out(row: Mapping[str, Any]) -> dict[str, Any]:
        pos = int(row.get("Position", 0) or 0)
        sl = row.get("strategy_stop_loss", float("nan"))
        tp = row.get("strategy_target", float("nan"))
        return {
            "Date": pd.Timestamp(row["Date"]),
            "Position": pos,
            "strategy_stop_loss": float(sl) if pos and sl is not None and pd.notna(sl) else float("nan"),
            "strategy_target": float(tp) if pos and tp is not None and pd.notna(tp) else float("nan"),
            "signal_reason": str(row.get("signal_reason") or "") if pos else "",
        }

    # ------------------------------------------------------------- Mode B
    def initialize(self, history: pd.DataFrame, context: Mapping[str, Any] | None = None):
        frame = self._validate_history_frame(history)
        if self._generated is None:
            self.df = frame
            self.generate()
        if self._frame_sha(frame) != self._generated_history_sha256:
            raise ValueError("V96_NATIVE_INITIALIZE_HISTORY_CHANGED_AFTER_GENERATE")
        if self._parent is None or not self._parent.ready or self._v942 is None or self._n8 is None:
            raise RuntimeError("V96_NATIVE_STATE_MISSING")
        if self.bos_enabled != (self._v95 is not None and self._bos_gate is not None):
            raise RuntimeError("V96_NATIVE_BOS_STATE_INCONSISTENT")
        self._initialized = True
        # Bounded memory: retained state lives in the components; drop history.
        self.df = self.df.iloc[-1:].reset_index(drop=True)
        self._generated = None
        return True

    def on_closed_bar(self, bar: Mapping[str, Any]) -> dict[str, Any]:
        if not self._initialized:
            raise RuntimeError("V96_NATIVE_NOT_INITIALIZED")
        candle = self._bar(bar)
        last_ts = self._last_bar["Date"]
        if candle["Date"] == last_ts:
            if all(candle[k] == self._last_bar[k] for k in ("Open", "High", "Low", "Close", "Volume")):
                return {**dict(self._last_output or {}), "status": "DUPLICATE_IGNORED"}
            raise ValueError("V96_NATIVE_CONFLICTING_DUPLICATE_CANDLE")
        if candle["Date"] < last_ts:
            raise ValueError("V96_NATIVE_OUT_OF_ORDER_CANDLE")
        elapsed = candle["Date"] - last_ts
        if elapsed % M5 != pd.Timedelta(0):
            raise ValueError("V96_NATIVE_INVALID_M5_INTERVAL")
        started = time.perf_counter()
        parent = self._parent.on_closed_bar(candle)
        parent_seconds = time.perf_counter() - started
        base_position = int(parent["Position"])
        merged = {k: parent[k] for k in _OUT_KEYS}
        v942 = self._v942.on_closed_bar(candle, parent_position=base_position)
        if bool(v942.get("candidate_added")):
            merged.update({"Position": 1, "strategy_stop_loss": v942["strategy_stop_loss"],
                           "strategy_target": v942["strategy_target"], "signal_reason": v942["signal_reason"]})
        if self.bos_enabled:
            v942_position = int(merged["Position"])
            bos = self._v95.on_closed_bar(candle, baseline_position=v942_position)
            ts = V95BOSRetestIncrementalState._timestamp(candle["Date"])
            event = self._bos_gate.events.get(ts)
            if bool(bos.get("candidate_added")) and event is not None:
                accepted = self._bos_gate.evaluate(signal_time=ts, entry_time=event["entry_datetime"],
                                                   raw_candidate=bos, baseline_position=v942_position)
                if accepted is not None:
                    merged.update({k: accepted[k] for k in _OUT_KEYS})
        final = self._n8.on_closed_bar(candle, merged)
        out = self._row_out({"Date": candle["Date"], **{k: final.get(k) for k in _OUT_KEYS}})
        row = {**candle, **out, "status": "PROCESSED"}
        self._last_bar = candle
        self._last_output = out
        self._bars_processed += 1
        self.df = pd.DataFrame([candle])
        total = time.perf_counter() - started
        self._diagnostics.update({
            "last_incremental_candle": str(candle["Date"]),
            "last_parent_seconds": round(parent_seconds, 4),
            "last_incremental_wall_seconds": round(total, 4),
            "session_gap_bars": int(elapsed / M5) - 1,
            "bars_processed": self._bars_processed,
        })
        log.info("V96_NATIVE_BAR_DONE candle=%s position=%s parent_sec=%.3f total_sec=%.3f gap_bars=%s",
                 candle["Date"], out["Position"], parent_seconds, total, int(elapsed / M5) - 1)
        return row

    # ------------------------------------------------------- snapshot / restore
    def snapshot(self) -> dict[str, Any]:
        if not self._initialized:
            raise RuntimeError("V96_NATIVE_SNAPSHOT_BEFORE_INITIALIZE")
        snap = {
            "schema": self.VERSION,
            "snapshot_mode": self.SNAPSHOT_MODE,
            "source_policy": self.bos_policy,
            "bos_enabled": bool(self.bos_enabled),
            "n8_policy": self.N8_POLICY,
            "params_sha256": self._params_sha(),
            "bars_processed": int(self._bars_processed),
            "last_bar": {"Date": self._last_bar["Date"].isoformat(),
                         **{k: float(self._last_bar[k]).hex() for k in ("Open", "High", "Low", "Close", "Volume")}},
            "last_output": self._json_safe(self._last_output),
            "parent": self._parent.snapshot(),
            "v942": self._v942.snapshot(),
            "n8": self._json_safe(self._n8.snapshot()),
        }
        if self.bos_enabled:
            snap["v95"] = self._json_safe(self._v95.snapshot())
            snap["bos_gate"] = self._bos_gate.snapshot()
        return snap

    def restore(self, snapshot: Mapping[str, Any], context: Mapping[str, Any] | None = None):
        if snapshot.get("schema") != self.VERSION:
            raise ValueError("V96_NATIVE_SNAPSHOT_VERSION_MISMATCH")
        if snapshot.get("snapshot_mode") != self.SNAPSHOT_MODE:
            raise ValueError("V96_NATIVE_SNAPSHOT_MODE_MISMATCH")
        if (snapshot.get("source_policy") != self.bos_policy or bool(snapshot.get("bos_enabled")) != self.bos_enabled
                or snapshot.get("n8_policy") != self.N8_POLICY):
            raise ValueError("V96_NATIVE_SNAPSHOT_POLICY_MISMATCH")
        if snapshot.get("params_sha256") != self._params_sha():
            raise ValueError("V96_NATIVE_SNAPSHOT_PARAMS_MISMATCH")
        parent = V932WindowedExactParent(window_bars=self.window_bars, **self.params).restore(snapshot["parent"])
        v942 = V942InsideEntryIncrementalState(self.REQUIRED_HISTORY_BARS).restore(snapshot["v942"])
        n8 = V96N8RM1CausalState(minimum_history_bars=self.REQUIRED_HISTORY_BARS).restore(snapshot["n8"])
        v95 = gate = None
        if self.bos_enabled:
            v95 = V95BOSRetestIncrementalState(self.warmup_m5_bars, self.target_rr).restore(snapshot["v95"])
            gate = V95HistoricalAllowlistGate(batch_reference._v95_load_embedded_events()).restore(snapshot["bos_gate"])
        lb = snapshot["last_bar"]
        last_bar = {"Date": pd.Timestamp(lb["Date"]),
                    **{k: float.fromhex(lb[k]) for k in ("Open", "High", "Low", "Close", "Volume")}}
        if pd.Timestamp(parent.candles[-1][0]) != last_bar["Date"]:
            raise ValueError("V96_NATIVE_SNAPSHOT_COMPONENT_CURSOR_MISMATCH")
        lo = snapshot.get("last_output") or {}
        self._parent, self._v942, self._n8, self._v95, self._bos_gate = parent, v942, n8, v95, gate
        self._last_bar = last_bar
        self._last_output = {
            "Date": pd.Timestamp(lo.get("Date", last_bar["Date"])),
            "Position": int(lo.get("Position", 0) or 0),
            "strategy_stop_loss": float("nan") if lo.get("strategy_stop_loss") is None else float(lo["strategy_stop_loss"]),
            "strategy_target": float("nan") if lo.get("strategy_target") is None else float(lo["strategy_target"]),
            "signal_reason": str(lo.get("signal_reason") or ""),
        }
        self._bars_processed = int(snapshot.get("bars_processed", 0))
        self.df = pd.DataFrame([last_bar])
        self._generated = None
        self._initialized = True
        return True

    # ------------------------------------------------------------ diagnostics
    def diagnostics(self) -> dict[str, Any]:
        return {
            **self._diagnostics,
            "version": self.VERSION,
            "research_only": False,
            "live_approved": False,
            "live_incremental_native": True,
            "native_incremental_release_eligible": True,
            "release_blockers": list(self.RELEASE_BLOCKERS),
            "known_limitations": list(self.KNOWN_LIMITATIONS),
            "parent_engine_mode": self.PARENT_ENGINE_MODE,
            "parent_window_bars": self.window_bars,
            "parent_retained_state": (self._parent.retained_state_sizes()
                                      if self._parent is not None and hasattr(self._parent, "retained_state_sizes") else {}),
            "parent_full_history_replay_detected": False,
            "snapshot_restore_mode": self.SNAPSHOT_MODE,
            "n8_execution_policy": self.N8_POLICY,
            "v95_bos_enabled": bool(self.bos_enabled),
            "v95_bos_policy": self.bos_policy,
            "future_bos_inference_available": False,
            "n8": self._n8.diagnostics() if self._n8 is not None else None,
            "last_timestamp": str(self._last_bar["Date"]) if self._last_bar else None,
        }

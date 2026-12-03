from __future__ import annotations

import numpy as np
import pandas as pd

from strategies import v96_batch_reference
from strategies import v96_native_runtime


def _small_candles(n: int = 3) -> pd.DataFrame:
    dates = pd.date_range("2026-01-01", periods=n, freq="5min")
    close = np.full(n, 2000.0)
    return pd.DataFrame({
        "Date": dates,
        "Open": close,
        "High": close + 1.0,
        "Low": close - 1.0,
        "Close": close,
        "Volume": np.ones(n),
    })


def test_batch_strategy_defaults_to_bos_off_and_keeps_baseline(monkeypatch):
    candles = _small_candles()
    baseline = pd.DataFrame({
        "Position": [0, 1, 0],
        "strategy_stop_loss": [np.nan, 1998.0, np.nan],
        "strategy_target": [np.nan, 2004.0, np.nan],
        "signal_reason": ["", "V942_INSIDE", ""],
    })

    def forbidden(*args, **kwargs):
        raise AssertionError("BOS allowlist/builder must not run when BOS is disabled")

    monkeypatch.setattr(v96_batch_reference, "v95_build_smc_additions", forbidden)
    monkeypatch.setattr(v96_batch_reference, "_v95_load_embedded_events", forbidden)
    monkeypatch.setattr(v96_batch_reference, "_v95_merge_allowlisted_events", forbidden)
    monkeypatch.setattr(
        v96_batch_reference,
        "_v96_apply_n8_rm1_filter",
        lambda frame, signals, enabled=True: (signals.copy(), {"filter_test": "ran"}),
    )

    strategy = v96_batch_reference.Strategy(candles)
    result = strategy.generate_from_baseline(baseline)

    pd.testing.assert_frame_equal(result.reset_index(drop=True), baseline.reset_index(drop=True))
    diagnostics = strategy.diagnostics()
    assert diagnostics["v95_bos_enabled"] is False
    assert diagnostics["v95_bos_detector_ran"] is False
    assert diagnostics["v95_bos_applied"] == 0
    assert diagnostics["v95_bos_policy"] == "DISABLED_V932_BASELINE_UNCHANGED"


def test_string_false_is_parsed_as_disabled_and_invalid_flag_fails():
    candles = _small_candles()
    disabled = v96_native_runtime.V96NativeIncrementalStrategy(candles, v95_bos_enabled="false")
    assert disabled.bos_enabled is False
    try:
        v96_native_runtime.V96NativeIncrementalStrategy(candles, v95_bos_enabled="maybe")
    except ValueError as exc:
        assert str(exc) == "V96_INVALID_V95_BOS_ENABLED_FLAG"
    else:
        raise AssertionError("invalid BOS flag must fail closed")


def test_native_runtime_defaults_bos_off_and_skips_historical_allowlist(monkeypatch):
    # Real constructor defaults; only the parent and V9.42 mask are stubbed.
    # No BOS function may be touched anywhere in Mode A.
    candles = _small_candles()
    strategy = v96_native_runtime.V96NativeIncrementalStrategy(candles)
    assert strategy.bos_enabled is False
    assert strategy.bos_policy == strategy.BOS_POLICY_DISABLED

    def forbidden(*args, **kwargs):
        raise AssertionError("BOS path was called while v95_bos_enabled=False")

    monkeypatch.setattr(v96_native_runtime.batch_reference, "v95_build_smc_additions", forbidden)
    monkeypatch.setattr(v96_native_runtime.batch_reference, "_v95_load_embedded_events", forbidden)
    monkeypatch.setattr(v96_native_runtime.batch_reference, "_v95_merge_allowlisted_events", forbidden)
    monkeypatch.setattr(v96_native_runtime, "V95BOSRetestIncrementalState", forbidden)
    monkeypatch.setattr(v96_native_runtime, "V95HistoricalAllowlistGate", forbidden)

    class FakeParent:
        def __init__(self, window_bars=None, **kwargs):
            self.last_seconds = {}

        def warmup(self, frame):
            return pd.DataFrame({
                "Date": frame["Date"],
                "Position": np.zeros(len(frame), dtype=int),
                "strategy_stop_loss": np.full(len(frame), np.nan),
                "strategy_target": np.full(len(frame), np.nan),
                "signal_reason": [""] * len(frame),
            })

    class FakeInside:
        def __init__(self, *args, **kwargs):
            pass

        def initialize(self, frame):
            return self

    monkeypatch.setattr(v96_native_runtime, "V932WindowedExactParent", FakeParent)
    monkeypatch.setattr(v96_native_runtime, "V942InsideEntryIncrementalState", FakeInside)
    monkeypatch.setattr(
        v96_native_runtime.batch_reference,
        "v942_additional_closed_candle_mask",
        lambda frame, parent: (
            np.zeros(len(frame), dtype=bool),
            np.full(len(frame), np.nan),
            np.full(len(frame), np.nan),
        ),
    )
    # Keep the test light: lift only the 80K length guard for this routing test.
    strategy.REQUIRED_HISTORY_BARS = len(candles)
    merged = strategy.generate()
    assert len(merged) == len(candles)
    assert int(pd.to_numeric(merged["Position"]).fillna(0).ne(0).sum()) == 0
    assert strategy._v95 is None and strategy._bos_gate is None
    assert strategy._diagnostics["v95_bos_enabled"] is False
    assert strategy._diagnostics["v95_bos_detector_ran"] is False
    assert strategy._diagnostics["v95_allowlist_events"] == 0
    assert strategy._diagnostics["v95_bos_applied"] == 0


def test_native_live_bar_skips_bos_state_when_disabled():
    class Parent:
        def on_closed_bar(self, candle):
            return {"Position": 0, "strategy_stop_loss": np.nan,
                    "strategy_target": np.nan, "signal_reason": ""}

    class Inside:
        def on_closed_bar(self, candle, parent_position=0):
            return {"candidate_added": False}

    class N8:
        def on_closed_bar(self, candle, signal):
            return signal

    first = _small_candles(1).iloc[0].to_dict()
    strategy = object.__new__(v96_native_runtime.V96NativeIncrementalStrategy)
    strategy._initialized = True
    strategy.bos_enabled = False
    strategy.df = _small_candles(1)
    strategy._last_bar = v96_native_runtime.V96NativeIncrementalStrategy._bar(first)
    strategy._last_output = {"Position": 0}
    strategy._bars_processed = 0
    strategy._parent = Parent()
    strategy._v942 = Inside()
    strategy._v95 = None
    strategy._bos_gate = None
    strategy._n8 = N8()
    strategy._diagnostics = {}

    nxt = _small_candles(2).iloc[1].to_dict()
    result = strategy.on_closed_bar(nxt)
    assert result["Position"] == 0
    assert result["status"] == "PROCESSED"
    assert strategy._v95 is None
    assert strategy._bos_gate is None
    # Bounded memory: the strategy object holds only the latest candle.
    assert len(strategy.df) == 1
    assert strategy._last_bar["Date"] == pd.Timestamp(nxt["Date"])
    assert strategy._bars_processed == 1

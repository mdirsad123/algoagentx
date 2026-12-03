"""Lifecycle orchestration of the V9.6 native runtime (Mode A -> Mode B).

Only the V9.32 parent is replaced by a deterministic stand-in with the real
parent's interface; V9.42, N8/RM1, candle validation, duplicate/gap policy and
snapshot/restore are the production code.  Exactness of the real parent is
covered by tests/test_v96_windowed_exact_parent.py and the dataset tools in
scripts/v96_research/.
"""
from __future__ import annotations

import json
from collections import deque

import numpy as np
import pandas as pd
import pytest

from strategies import v96_native_runtime as runtime


class _StubWindowedParent:
    DEFAULT_WINDOW_BARS = 6_000

    def __init__(self, window_bars=None, **kwargs):
        self.window_bars = int(window_bars or self.DEFAULT_WINDOW_BARS)
        self.candles: deque = deque(maxlen=self.window_bars)
        self.ready = False
        self.last_seconds = {"v35_warmup": 0.0}
        self.calls = 0

    @staticmethod
    def _flat(frame):
        out = frame.copy().reset_index(drop=True)
        out["Position"] = 0
        out["strategy_stop_loss"] = np.nan
        out["strategy_target"] = np.nan
        out["signal_reason"] = ""
        return out

    def warmup(self, history):
        self.candles.extend(history[["Date", "Open", "High", "Low", "Close", "Volume"]]
                            .itertuples(index=False, name=None))
        self.ready = True
        return self._flat(history)

    def on_closed_bar(self, candle):
        self.calls += 1
        self.candles.append((candle["Date"], candle["Open"], candle["High"], candle["Low"],
                             candle["Close"], candle["Volume"]))
        return {"Position": 0, "strategy_stop_loss": float("nan"),
                "strategy_target": float("nan"), "signal_reason": None}

    def snapshot(self):
        tail = list(self.candles)[-3:]
        return {"rows": [[pd.Timestamp(r[0]).isoformat(), *[float(x).hex() for x in r[1:]]] for r in tail]}

    def restore(self, snap):
        self.candles = deque(((pd.Timestamp(r[0]), *[float.fromhex(x) for x in r[1:]]) for r in snap["rows"]),
                             maxlen=self.window_bars)
        self.ready = True
        return self

    def retained_state_sizes(self):
        return {"parent_window_rows": len(self.candles)}


def _history(n=80_000):
    dates = pd.date_range("2022-01-03 00:00:00", periods=n, freq="5min")
    close = 1800.0 + np.arange(n, dtype=float) * 0.00001
    open_ = close - 0.02
    return pd.DataFrame({
        "Date": dates, "Open": open_, "High": close + 0.03, "Low": open_ - 0.03,
        "Close": close, "Volume": np.full(n, 100.0),
    })


def _bar(prev, minutes=5, **px):
    base = {"Open": 1800.90, "High": 1800.95, "Low": 1800.85, "Close": 1800.92, "Volume": 120.0}
    base.update(px)
    return {"Date": pd.Timestamp(prev) + pd.Timedelta(minutes=minutes), **base}


@pytest.fixture(scope="module")
def warmed():
    mp = pytest.MonkeyPatch()
    mp.setattr(runtime, "V932WindowedExactParent", _StubWindowedParent)
    history = _history()
    strategy = runtime.V96NativeIncrementalStrategy(history)
    generated = strategy.generate()
    assert strategy.initialize(history, {"interface_version": 1, "generated": generated}) is True
    yield mp, history, generated, strategy
    mp.undo()


def test_mode_a_generate_then_mode_b_initialize_bounds_memory(warmed):
    _, history, generated, strategy = warmed
    assert len(generated) == 80_000
    assert list(generated["Date"]) == list(history["Date"])
    assert strategy._v942.last_ts == pd.Timestamp(history.iloc[-1]["Date"])
    assert strategy._n8.last_ts is not None
    assert strategy._v95 is None and strategy._bos_gate is None  # BOS add-on off by default
    # Mode B keeps no candle history in the strategy object itself.
    assert len(strategy.df) == 1
    assert strategy._generated is None
    diag = strategy.diagnostics()
    assert diag["research_only"] is False
    assert diag["live_approved"] is False
    assert diag["live_incremental_native"] is True
    assert diag["parent_full_history_replay_detected"] is False
    assert diag["snapshot_restore_mode"] == "BOUNDED_RETAINED_STATE"
    assert diag["n8_execution_policy"] == "CAUSAL_NEXT_OPEN_STOP_FIRST"
    assert diag["future_bos_inference_available"] is False


def test_initialize_rejects_history_changed_after_generate():
    mp = pytest.MonkeyPatch()
    mp.setattr(runtime, "V932WindowedExactParent", _StubWindowedParent)
    try:
        history = _history()
        strategy = runtime.V96NativeIncrementalStrategy(history)
        generated = strategy.generate()
        changed = history.copy()
        changed.loc[len(changed) - 1, "Close"] += 0.01
        with pytest.raises(ValueError, match="HISTORY_CHANGED"):
            strategy.initialize(changed, {"interface_version": 1, "generated": generated})
    finally:
        mp.undo()


def test_mode_b_duplicate_gap_order_and_snapshot_restart(warmed):
    _, history, _, strategy = warmed
    last = history.iloc[-1]["Date"]

    b1 = _bar(last)
    row = strategy.on_closed_bar(b1)
    assert row["status"] == "PROCESSED" and row["Date"] == b1["Date"] and row["Position"] == 0

    snap_before = json.dumps(strategy.snapshot(), sort_keys=True, allow_nan=False)
    dup = strategy.on_closed_bar(dict(b1))
    assert dup["status"] == "DUPLICATE_IGNORED"
    with pytest.raises(ValueError, match="CONFLICTING_DUPLICATE"):
        strategy.on_closed_bar(dict(b1, Close=1800.93))
    with pytest.raises(ValueError, match="OUT_OF_ORDER"):
        strategy.on_closed_bar(_bar(last, minutes=0))
    with pytest.raises(ValueError, match="INVALID_M5_INTERVAL"):
        strategy.on_closed_bar(_bar(b1["Date"], minutes=7))
    with pytest.raises(ValueError, match="ENVELOPE"):
        strategy.on_closed_bar(_bar(b1["Date"], High=1700.0))
    # Rejected candles must not mutate any retained state.
    assert json.dumps(strategy.snapshot(), sort_keys=True, allow_nan=False) == snap_before

    # A market-session gap (runner-verified: no stored candle skipped) is processed.
    b2 = _bar(b1["Date"], minutes=65)
    assert strategy.on_closed_bar(b2)["status"] == "PROCESSED"
    assert strategy.diagnostics()["session_gap_bars"] == 12

    snap = strategy.snapshot()
    encoded = json.dumps(snap, sort_keys=True, allow_nan=False)
    assert json.dumps(strategy.snapshot(), sort_keys=True, allow_nan=False) == encoded  # deterministic
    assert len(encoded) < 2_000_000  # bounded: no 80K candle history inside
    assert snap["last_bar"]["Date"] == b2["Date"].isoformat()

    # Restart: the checkpoint store constructs from a one-row frame.
    restored = runtime.V96NativeIncrementalStrategy(pd.DataFrame([b2]))
    assert restored.restore(json.loads(encoded)) is True
    assert json.dumps(restored.snapshot(), sort_keys=True, allow_nan=False) == encoded  # round trip
    assert restored.on_closed_bar(dict(b2))["status"] == "DUPLICATE_IGNORED"

    nxt = [_bar(b2["Date"], minutes=5 * k, Close=1800.92 + 0.01 * k, High=1800.99 + 0.01 * k) for k in (1, 2, 3)]
    a = [strategy.on_closed_bar(dict(b)) for b in nxt]
    b = [restored.on_closed_bar(dict(x)) for x in nxt]
    for x, y in zip(a, b):
        assert x["Date"] == y["Date"] and x["Position"] == y["Position"]
        assert x["signal_reason"] == y["signal_reason"]
    assert json.dumps(strategy.snapshot(), sort_keys=True) == json.dumps(restored.snapshot(), sort_keys=True)


def test_restore_rejects_foreign_or_mismatched_snapshots(warmed):
    _, _, _, strategy = warmed
    snap = json.loads(json.dumps(strategy.snapshot(), allow_nan=False))
    one = pd.DataFrame([{"Date": pd.Timestamp("2024-01-01"), "Open": 1.0, "High": 1.0,
                         "Low": 1.0, "Close": 1.0, "Volume": 0.0}])
    for mutate, match in (
        (lambda s: s.update(schema="OTHER"), "VERSION_MISMATCH"),
        (lambda s: s.update(snapshot_mode="FULL_HISTORY"), "MODE_MISMATCH"),
        (lambda s: s.update(n8_policy="LEGACY"), "POLICY_MISMATCH"),
        (lambda s: s.update(params_sha256="0" * 64), "PARAMS_MISMATCH"),
    ):
        bad = json.loads(json.dumps(snap))
        mutate(bad)
        with pytest.raises(ValueError, match=match):
            runtime.V96NativeIncrementalStrategy(one).restore(bad)
    # Same snapshot under a different BOS policy must not load.
    with pytest.raises(ValueError, match="POLICY_MISMATCH"):
        runtime.V96NativeIncrementalStrategy(one, v95_bos_enabled=True).restore(snap)


def test_lifecycle_guards():
    one = pd.DataFrame([{"Date": pd.Timestamp("2024-01-01"), "Open": 1.0, "High": 1.0,
                         "Low": 1.0, "Close": 1.0, "Volume": 0.0}])
    fresh = runtime.V96NativeIncrementalStrategy(one)
    with pytest.raises(RuntimeError, match="NOT_INITIALIZED"):
        fresh.on_closed_bar({"Date": "2024-01-01 00:05", "Open": 1, "High": 1, "Low": 1, "Close": 1})
    with pytest.raises(RuntimeError, match="SNAPSHOT_BEFORE_INITIALIZE"):
        fresh.snapshot()
    with pytest.raises(ValueError, match="REQUIRES_80000"):
        fresh.generate()
    with pytest.raises(ValueError, match="CANNOT_BE_DISABLED"):
        runtime.V96NativeIncrementalStrategy(one, v96_filter_enabled=False)
    with pytest.raises(ValueError, match="REQUIRES_80000_M5_BARS_AND_TARGET_RR_2"):
        runtime.V96NativeIncrementalStrategy(one, v95_target_rr=3.0)
    with pytest.raises(ValueError, match="WINDOW_BELOW_VALIDATED_MINIMUM"):
        from strategies.v96_windowed_parent import V932WindowedExactParent
        V932WindowedExactParent(window_bars=5_999)

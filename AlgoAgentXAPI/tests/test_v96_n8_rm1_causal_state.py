from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import pytest

from strategies.v96_n8_rm1_causal_state import V96N8RM1CausalState


def bar(ts, *, op=100.0, hi=101.0, lo=99.0, cl=100.0):
    return {"Date": pd.Timestamp(ts), "Open": op, "High": hi, "Low": lo,
            "Close": cl, "Volume": 100.0}


def sig(side=0, stop=float("nan"), target=float("nan"), reason="TEST"):
    return {"Position": side, "strategy_stop_loss": stop,
            "strategy_target": target, "signal_reason": reason}


def _stream(bars, signals, *, split=None):
    state = V96N8RM1CausalState(minimum_history_bars=2)
    results = []
    if split is None:
        for b, s in zip(bars, signals):
            results.append(state.on_closed_bar(b, s))
        return state, results
    for b, s in zip(bars[:split], signals[:split]):
        results.append(state.on_closed_bar(b, s))
    snap = state.snapshot()
    state = V96N8RM1CausalState(minimum_history_bars=2).restore(snap)
    for b, s in zip(bars[split:], signals[split:]):
        results.append(state.on_closed_bar(b, s))
    return state, results


def test_causal_filter_does_not_free_slot_retroactively_on_exit_bar():
    start = pd.Timestamp("2026-01-05 08:00:00", tz="UTC")
    bars = [
        bar(start, op=100, hi=101, lo=99, cl=100),
        bar(start + pd.Timedelta(minutes=5), op=100, hi=101, lo=99, cl=100),
        # Old trade hits both SL/TP during this candle. The pending signal from
        # the preceding close must NOT be entered at this candle's open.
        bar(start + pd.Timedelta(minutes=10), op=100, hi=103, lo=97, cl=100),
        bar(start + pd.Timedelta(minutes=15), op=100, hi=101, lo=99, cl=100),
    ]
    signals = [
        sig(1, 99, 102, "FIRST"),
        sig(1, 99, 102, "MUST_BE_BLOCKED"),
        sig(1, 99, 102, "AFTER_EXIT_CLOSE"),
        sig(),
    ]
    state, out = _stream(bars, signals)
    assert out[0]["pending_for_next_open"] is True
    assert out[1]["entered_shadow_trade"] is True
    assert out[1]["pending_for_next_open"] is False  # signal cannot queue while shadow is open
    assert out[2]["closed_trade"]["exit_reason"] == "SL"  # STOP_FIRST
    assert out[2]["pending_for_next_open"] is True
    assert state.shadow_entries == 2
    assert state.shadow_completions == 1
    assert list(state.history) == [-1.0]


def test_causal_state_snapshot_restore_matches_continuous_stream():
    start = pd.Timestamp("2026-01-05 08:00:00", tz="UTC")
    bars, signals = [], []
    for i in range(240):
        ts = start + pd.Timedelta(minutes=5 * i)
        # Natural weekend-sized gap is accepted as a session gap.
        if i == 120:
            ts += pd.Timedelta(days=2)
            start += pd.Timedelta(days=2)
        bars.append(bar(ts, op=100, hi=103, lo=97, cl=100))
        side = 1 if i % 9 == 0 else (-1 if i % 9 == 4 else 0)
        stop = 99 if side == 1 else 101 if side == -1 else float("nan")
        target = 102 if side == 1 else 98 if side == -1 else float("nan")
        signals.append(sig(side, stop, target, f"S{i}"))
    continuous, out1 = _stream(bars, signals)
    restored, out2 = _stream(bars, signals, split=137)
    import json
    assert json.dumps(out1, sort_keys=True, default=str) == json.dumps(out2, sort_keys=True, default=str)
    assert json.dumps(restored.snapshot(), sort_keys=True, default=str) == json.dumps(continuous.snapshot(), sort_keys=True, default=str)


def test_duplicate_is_idempotent_but_conflicting_duplicate_rejected():
    ts = pd.Timestamp("2026-01-05 08:00:00", tz="UTC")
    state = V96N8RM1CausalState(minimum_history_bars=2)
    b, s = bar(ts), sig(1, 99, 102)
    first = state.on_closed_bar(b, s)
    dup = state.on_closed_bar(b, s)
    assert first["status"] == "PROCESSED"
    assert dup["status"] == "DUPLICATE"
    with pytest.raises(ValueError, match="CONFLICTING_DUPLICATE"):
        state.on_closed_bar(b, sig(-1, 101, 98))


def test_causal_state_rejects_subfive_and_out_of_order_updates():
    t0 = pd.Timestamp("2026-01-05 08:00:00", tz="UTC")
    state = V96N8RM1CausalState(minimum_history_bars=2)
    state.on_closed_bar(bar(t0), sig())
    with pytest.raises(ValueError, match="SUB5MIN"):
        state.on_closed_bar(bar(t0 + pd.Timedelta(minutes=2)), sig())
    with pytest.raises(ValueError, match="OUT_OF_ORDER"):
        state.on_closed_bar(bar(t0 - pd.Timedelta(minutes=5)), sig())


def test_snapshot_is_strict_json_even_when_pending_target_is_invalid():
    import json
    ts = pd.Timestamp("2026-01-05 08:00:00", tz="UTC")
    state = V96N8RM1CausalState(minimum_history_bars=2)
    state.on_closed_bar(bar(ts), sig(1, 99, float("nan")))
    snapshot = state.snapshot()
    encoded = json.dumps(snapshot, allow_nan=False, sort_keys=True)
    restored = V96N8RM1CausalState(minimum_history_bars=2).restore(json.loads(encoded))
    assert restored.pending is not None
    assert pd.isna(restored.pending.target)

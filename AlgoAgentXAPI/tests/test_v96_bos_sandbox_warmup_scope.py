from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "strategies" / "v96_batch_reference.py"
SPEC = importlib.util.spec_from_file_location("v96_batch_reference_warmup_test", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


def _frames(n: int):
    dates = pd.date_range("2024-01-01", periods=n, freq="5min")
    close = np.full(n, 2000.0)
    candles = pd.DataFrame({
        "Date": dates,
        "Open": close,
        "High": close + 1.0,
        "Low": close - 1.0,
        "Close": close,
        "Volume": np.ones(n),
    })
    baseline = pd.DataFrame({
        "Position": np.zeros(n, dtype=np.int8),
        "strategy_stop_loss": np.full(n, np.nan),
        "strategy_target": np.full(n, np.nan),
        "signal_reason": np.full(n, "", dtype=object),
    })
    bos = baseline.copy()
    return candles, baseline, bos


def _event(signal_time, entry_time, *, direction="LONG", stop=1999.0, target=2002.0):
    return pd.DataFrame([{
        "signal_time": signal_time,
        "entry_datetime": entry_time,
        "direction": direction,
        "stop_loss": stop,
        "target": target,
        "pred_r": 0.5,
        "fold": "TEST",
        "signal_family": "BOS_RETEST",
    }])


def test_pre_warmup_allowlist_event_is_context_not_a_signal_mismatch():
    n = 80_020
    candles, baseline, bos = _frames(n)
    # This event is inside the first 80K bars; the BOS builder intentionally
    # suppresses candidate emissions until after its 80K warmup.
    event = _event(candles.Date.iloc[100], candles.Date.iloc[101])
    merged, diagnostics = MODULE._v95_merge_allowlisted_events(candles, baseline, bos, event)
    assert int(merged.Position.sum()) == 0
    assert diagnostics["allowlisted_oos_bos_events_in_warmup_context_skipped"] == 1
    assert diagnostics["allowlisted_oos_bos_events_checked_after_warmup"] == 0
    assert diagnostics["bos_events_applied"] == 0


def test_post_warmup_allowlist_event_still_requires_exact_position_sl_tp():
    n = 80_020
    candles, baseline, bos = _frames(n)
    row = 80_005
    stop, target = 1999.0, 2002.0
    bos.loc[row, "Position"] = 1
    bos.loc[row, "strategy_stop_loss"] = stop
    bos.loc[row, "strategy_target"] = target
    bos.loc[row, "signal_reason"] = "BOS_BUILDER"
    event = _event(candles.Date.iloc[row], candles.Date.iloc[row + 1], stop=stop, target=target)
    merged, diagnostics = MODULE._v95_merge_allowlisted_events(candles, baseline, bos, event)
    assert int(merged.Position.iloc[row]) == 1
    assert diagnostics["allowlisted_oos_bos_events_checked_after_warmup"] == 1
    assert diagnostics["bos_events_applied"] == 1


def test_post_warmup_allowlist_mismatch_still_fails_closed():
    n = 80_020
    candles, baseline, bos = _frames(n)
    row = 80_005
    event = _event(candles.Date.iloc[row], candles.Date.iloc[row + 1], stop=1999.0, target=2002.0)
    with pytest.raises(ValueError, match="V9.5 BOS allowlist parity check FAILED"):
        MODULE._v95_merge_allowlisted_events(candles, baseline, bos, event)

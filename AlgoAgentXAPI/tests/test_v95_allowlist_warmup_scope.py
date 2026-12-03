from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from strategies.v96_batch_reference import _v95_merge_allowlisted_events
from strategies.v95_bos_retest_incremental_state import V95HistoricalAllowlistGate


def _frames(n: int = 60):
    dates = pd.date_range("2026-01-01 00:00:00", periods=n, freq="5min")
    candles = pd.DataFrame({
        "Date": dates,
        "Open": np.full(n, 100.0),
        "High": np.full(n, 101.0),
        "Low": np.full(n, 99.0),
        "Close": np.full(n, 100.5),
        "Volume": np.ones(n),
    })
    baseline = pd.DataFrame({
        "Position": np.zeros(n, dtype=int),
        "strategy_stop_loss": np.full(n, np.nan),
        "strategy_target": np.full(n, np.nan),
        "signal_reason": np.full(n, "", dtype=object),
    })
    additions = baseline.copy()
    return candles, baseline, additions


def _event(signal_time: pd.Timestamp, entry_time: pd.Timestamp, *, direction="LONG"):
    return {
        "signal_time": signal_time,
        "entry_datetime": entry_time,
        "direction": direction,
        "stop_loss": 99.0,
        "target": 103.5,
        "pred_r": 0.22,
        "fold": "2026",
        "signal_family": "BOS_RETEST",
    }


def test_allowlist_events_inside_rolling_warmup_are_not_expected_signals():
    candles, baseline, additions = _frames()
    # Row 10 reproduces the reported class of mismatch: a valid global
    # allowlist event, but before this rolling window's 40-bar warmup edge.
    # Row 45 is eligible and must still be matched exactly.
    additions.loc[45, "Position"] = 1
    additions.loc[45, "strategy_stop_loss"] = 99.0
    additions.loc[45, "strategy_target"] = 103.5
    events = pd.DataFrame([
        _event(candles.loc[10, "Date"], candles.loc[11, "Date"]),
        _event(candles.loc[45, "Date"], candles.loc[46, "Date"]),
    ])

    merged, report = _v95_merge_allowlisted_events(
        candles, baseline, additions, events, warmup_m5_bars=40,
    )

    assert report["allowlisted_oos_bos_events_in_warmup_ignored"] == 1
    assert report["allowlisted_oos_bos_events_post_warmup_checked"] == 1
    assert report["bos_events_applied"] == 1
    assert int(merged.loc[10, "Position"]) == 0
    assert int(merged.loc[45, "Position"]) == 1


def test_post_warmup_allowlist_mismatch_still_fails_closed():
    candles, baseline, additions = _frames()
    events = pd.DataFrame([_event(candles.loc[45, "Date"], candles.loc[46, "Date"])])

    with pytest.raises(ValueError, match="BOS allowlist parity check FAILED"):
        _v95_merge_allowlisted_events(
            candles, baseline, additions, events, warmup_m5_bars=40,
        )


def test_allowlist_finalization_excludes_only_events_before_warmup_boundary():
    candles, _, _ = _frames()
    events = pd.DataFrame([
        _event(candles.loc[10, "Date"], candles.loc[11, "Date"]),
        _event(candles.loc[45, "Date"], candles.loc[46, "Date"]),
    ])
    gate = V95HistoricalAllowlistGate(events)
    # Simulate that the eligible post-warmup candidate was validated.
    gate.seen.add(pd.Timestamp(candles.loc[45, "Date"]))

    report = gate.finalize(
        candles.loc[0, "Date"], candles.loc[59, "Date"],
        eligible_start=candles.loc[40, "Date"],
    )

    assert report["events_in_range"] == 2
    assert report["events_excluded_before_warmup"] == 1
    assert report["events_post_warmup"] == 1
    assert report["events_validated"] == 1

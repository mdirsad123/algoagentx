from __future__ import annotations

import pandas as pd
import pytest

from strategies.v95_bos_retest_incremental_state import V95HistoricalAllowlistGate


def _events():
    return pd.DataFrame([
        {
            "signal_time": pd.Timestamp("2024-01-02 10:00:00"),
            "entry_datetime": pd.Timestamp("2024-01-02 10:05:00"),
            "direction": "LONG",
            "stop_loss": 1998.0,
            "target": 2004.0,
            "pred_r": 0.22,
            "fold": "2024",
            "signal_family": "BOS_RETEST",
        }
    ])


def _candidate():
    return {
        "Position": 1,
        "strategy_stop_loss": 1998.0,
        "strategy_target": 2004.0,
    }


def test_allowlist_gate_only_emits_exact_frozen_event():
    gate = V95HistoricalAllowlistGate(_events())
    assert gate.evaluate(
        signal_time="2024-01-02 10:00:00",
        entry_time="2024-01-02 10:05:00",
        raw_candidate=_candidate(),
        baseline_position=0,
    ) is not None
    assert gate.evaluate(
        signal_time="2024-01-02 10:10:00",
        entry_time="2024-01-02 10:15:00",
        raw_candidate={"Position": -1},
        baseline_position=0,
    ) is None
    assert gate.finalize("2024-01-02 00:00:00", "2024-01-03 00:00:00")["events_validated"] == 1


def test_allowlist_gate_rejects_mismatched_next_open_and_baseline_collision():
    gate = V95HistoricalAllowlistGate(_events())
    with pytest.raises(ValueError, match="NEXT_CANDLE_MISMATCH"):
        gate.evaluate(
            signal_time="2024-01-02 10:00:00",
            entry_time="2024-01-02 10:10:00",
            raw_candidate=_candidate(),
            baseline_position=0,
        )
    with pytest.raises(ValueError, match="BASELINE_COLLISION"):
        gate.evaluate(
            signal_time="2024-01-02 10:00:00",
            entry_time="2024-01-02 10:05:00",
            raw_candidate=_candidate(),
            baseline_position=1,
        )


def test_allowlist_gate_snapshot_restore_keeps_validation_cursor():
    events = _events()
    gate = V95HistoricalAllowlistGate(events)
    gate.evaluate(
        signal_time="2024-01-02 10:00:00",
        entry_time="2024-01-02 10:05:00",
        raw_candidate=_candidate(),
        baseline_position=0,
    )
    restored = V95HistoricalAllowlistGate(events).restore(gate.snapshot())
    assert restored.finalize("2024-01-02 00:00:00", "2024-01-03 00:00:00")["events_validated"] == 1

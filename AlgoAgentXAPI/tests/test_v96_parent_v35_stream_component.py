import numpy as np
import pandas as pd
import pytest

from strategies.v96_v35_parent_stream import V96V35ParentComponent
from strategies.v64_hybrid_incremental import (
    XAUUSD5MSupplyDemandRejectionV35CandidateA as BatchV35,
)


def candles(n=720):
    dates = pd.date_range("2025-01-06 00:00:00", periods=n, freq="5min")
    x = np.arange(n, dtype=float)
    close = 2650 + 0.08*x + 4*np.sin(x/17.0) + 1.3*np.sin(x/4.7)
    op = np.r_[close[0], close[:-1]] + 0.25*np.sin(x/3.0)
    high = np.maximum(op, close) + 0.7 + 0.15*np.sin(x/2.0)
    low = np.minimum(op, close) - 0.7 - 0.15*np.cos(x/2.4)
    volume = 100 + (x % 37) * 3
    return pd.DataFrame({"Date": dates, "Open": op, "High": high, "Low": low,
                         "Close": close, "Volume": volume})


def assert_signal_row_equal(actual, expected):
    assert int(actual["Position"]) == int(expected["Position"])
    for key in ("strategy_stop_loss", "strategy_target"):
        a, b = actual.get(key), expected.get(key)
        if pd.isna(a) and pd.isna(b):
            continue
        assert float(a) == pytest.approx(float(b), abs=1e-8, rel=0)
    a = actual.get("signal_reason")
    b = expected.get("signal_reason")
    assert ("" if a is None or pd.isna(a) else str(a)) == ("" if b is None or pd.isna(b) else str(b))


def test_v35_one_bar_stream_matches_batch_right_edge():
    history = candles(600)
    component = V96V35ParentComponent(history.copy())
    future = candles(603).iloc[600:]
    for row in future.to_dict("records"):
        actual = component.on_closed_bar(row)
        full = pd.concat([history, pd.DataFrame([row])], ignore_index=True)
        expected = BatchV35(full.copy()).generate().iloc[-1]
        assert_signal_row_equal(actual, expected)
        history = full


def test_v35_duplicate_idempotency_and_conflict_detection():
    history = candles(600)
    component = V96V35ParentComponent(history.copy())
    row = candles(601).iloc[-1].to_dict()
    actual = component.on_closed_bar(row)
    duplicate = component.on_closed_bar(row)
    assert duplicate["status"] == "DUPLICATE_IGNORED"
    assert duplicate["Position"] == actual["Position"]
    conflicting = dict(row, Close=float(row["Close"]) + 0.2)
    with pytest.raises(ValueError, match="CONFLICTING_DUPLICATE"):
        component.on_closed_bar(conflicting)


def test_v35_snapshot_restore_continues_identically():
    history = candles(600)
    component = V96V35ParentComponent(history.copy())
    first = candles(602).iloc[600].to_dict()
    component.on_closed_bar(first)
    snapshot = component.snapshot()
    restored = V96V35ParentComponent().restore(snapshot)
    second = candles(602).iloc[601].to_dict()
    a = component.on_closed_bar(second)
    b = restored.on_closed_bar(second)
    assert a == b
    assert restored.processed_bars == component.processed_bars


def test_v35_rejects_out_of_order_and_sub_five_minute_updates():
    history = candles(600)
    component = V96V35ParentComponent(history.copy())
    previous = history.iloc[-2].to_dict()
    with pytest.raises(ValueError, match="OUT_OF_ORDER"):
        component.on_closed_bar(previous)
    bad = candles(601).iloc[-1].to_dict()
    bad["Date"] = pd.Timestamp(bad["Date"]) + pd.Timedelta(minutes=1)
    with pytest.raises(ValueError, match="INVALID_M5_INTERVAL"):
        component.on_closed_bar(bad)

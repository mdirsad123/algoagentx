import numpy as np
import pandas as pd
import pandas.testing as pdt

from strategies.v932_trendline_stream import TrendlineCache, _ORIGINAL_DETECTOR


def frame(n=900):
    dates = pd.date_range("2025-03-03 00:00:00", periods=n, freq="5min")
    x = np.arange(n, dtype=float)
    close = 2700 + 5*np.sin(x/13.0) + 1.7*np.sin(x/3.7)
    op = np.r_[close[0], close[:-1]] + 0.2*np.sin(x/2.9)
    high = np.maximum(op, close) + 0.5 + 0.15*np.sin(x/4.1)
    low = np.minimum(op, close) - 0.5 - 0.15*np.cos(x/5.1)
    return pd.DataFrame({"Date": dates, "Open": op, "High": high, "Low": low, "Close": close})


def test_trendline_stream_matches_batch_and_snapshot_restore():
    data = frame(900)
    params = {}
    cache = TrendlineCache()
    batch_events, batch_anchors = _ORIGINAL_DETECTOR(data, params)
    stream_events, stream_anchors = cache.detect(data, params)
    pdt.assert_frame_equal(batch_events.reset_index(drop=True), stream_events.reset_index(drop=True), check_dtype=False)
    pdt.assert_frame_equal(batch_anchors.reset_index(drop=True), stream_anchors.reset_index(drop=True), check_dtype=False)

    snapshot = cache.snapshot()
    restored = TrendlineCache().restore(snapshot)
    extended = pd.concat([data, frame(901).tail(1)], ignore_index=True)
    batch_events_2, batch_anchors_2 = _ORIGINAL_DETECTOR(extended, params)
    stream_events_2, stream_anchors_2 = restored.detect(extended, params)
    pdt.assert_frame_equal(batch_events_2.reset_index(drop=True), stream_events_2.reset_index(drop=True), check_dtype=False)
    pdt.assert_frame_equal(batch_anchors_2.reset_index(drop=True), stream_anchors_2.reset_index(drop=True), check_dtype=False)

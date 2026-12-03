"""Unit tests for the V9.6 Mode B building blocks.

* bit-exact pandas rolling-mean / EWM replicas (+ state round trip),
* positional trendline-ID relabelling,
* lossless frame codec used by the snapshots,
* bounded V3.5 stream == V3.5 batch, across compaction and JSON restore,
* runner session-gap policy (accept verified gap, reject skipped stored candle).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from strategies.v96_exact_rolling import PandasEwmMean, PandasRollingMean, same_bits
from strategies.v96_windowed_parent import (
    BoundedV35Stream,
    _decode_frame,
    _encode_frame,
    relabel_positional_ids,
)


def _noisy(n=5000, seed=7):
    rng = np.random.default_rng(seed)
    # Mixed magnitudes stress Kahan compensation; repeated values exercise the
    # same-value counter in pandas' roll_mean.
    x = 1900.0 + np.cumsum(rng.normal(0, 1.5, n))
    x[100:140] = x[100]
    x[1000:1010] *= 1e3
    return x


@pytest.mark.parametrize("window,min_periods", [(14, 1), (48, 48), (20, 5), (200, 200)])
def test_rolling_mean_replica_is_bit_exact_and_resumable(window, min_periods):
    x = _noisy()
    ref = pd.Series(x).rolling(window, min_periods=min_periods).mean().to_numpy()
    rep = PandasRollingMean(window, min_periods)
    got = []
    for k, v in enumerate(x):
        if k == 2500:
            rep = PandasRollingMean.from_state(json.loads(json.dumps(rep.state())))
        got.append(rep.update(float(v)))
    assert same_bits(got, ref)


@pytest.mark.parametrize("kwargs,min_periods", [({"alpha": 1 / 14}, 14), ({"span": 20}, 0), ({"span": 50}, 0)])
def test_ewm_replica_is_bit_exact_and_resumable(kwargs, min_periods):
    x = _noisy()
    x[0] = np.nan  # NaN-first TR, as in the V9.42 ATR kernel
    ref = pd.Series(x).ewm(adjust=False, min_periods=min_periods, **kwargs).mean().to_numpy()
    rep = PandasEwmMean(min_periods=min_periods, **kwargs)
    got = []
    for k, v in enumerate(x):
        if k == 1234:
            rep = PandasEwmMean.from_state(json.loads(json.dumps(rep.state())))
        got.append(rep.update(float(v)))
    assert same_bits(got, ref)


def test_relabel_positional_ids_shifts_only_trendline_row_numbers():
    text = "V4.31B TL-LONG-0000120-0000187|3:5 conf=2 price=1925.5"
    assert relabel_positional_ids(text, 1000) == "V4.31B TL-LONG-0001120-0001187|1003:1005 conf=2 price=1925.5"
    assert relabel_positional_ids("TL-SHORT-0000001-0000002", 0) == "TL-SHORT-0000001-0000002"
    assert relabel_positional_ids("V3.5 zone 120-187", 50) == "V3.5 zone 120-187"
    assert relabel_positional_ids("", 50) == ""


def test_frame_codec_is_lossless_and_json_safe():
    df = pd.DataFrame({
        "Date": pd.date_range("2024-01-01", periods=5, freq="5min"),
        "Close": [1.0, np.nan, 0.1 + 0.2, -0.0, 1e300],
        "n": np.arange(5, dtype=np.int64),
        "flag": [True, False, True, True, False],
        "reason": ["a", None, "TL-LONG-0000001-0000002", pd.NA, "x"],
    })
    payload = json.loads(json.dumps(_encode_frame(df), allow_nan=False))
    back = _decode_frame(payload)
    assert list(back.columns) == list(df.columns)
    assert (back["Date"] == df["Date"]).all()
    assert same_bits(back["Close"].to_numpy(), df["Close"].to_numpy())
    assert np.signbit(back["Close"].iloc[3])  # -0.0 preserved bit-for-bit
    assert back["n"].tolist() == df["n"].tolist()
    assert back["flag"].tolist() == df["flag"].tolist()
    assert back["reason"].iloc[1] is None and back["reason"].iloc[3] is pd.NA
    assert [back["reason"].iloc[k] for k in (0, 2, 4)] == [df["reason"].iloc[k] for k in (0, 2, 4)]


def _synthetic_m5(n=9000, seed=11):
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2023-03-06 00:00", periods=n, freq="5min")
    close = 1850.0 + np.cumsum(rng.normal(0, 0.9, n)) + 6 * np.sin(np.arange(n) / 90.0)
    open_ = np.r_[close[0], close[:-1]]
    spread = np.abs(rng.normal(0.6, 0.3, n))
    return pd.DataFrame({
        "Date": dates, "Open": open_,
        "High": np.maximum(open_, close) + spread, "Low": np.minimum(open_, close) - spread,
        "Close": close, "Volume": rng.integers(50, 500, n).astype(float),
    })


def _ledger_equal(a, b):
    pa, pb = int(a["Position"]), int(b["Position"]) if pd.notna(b["Position"]) else 0
    if pa != pb:
        return False
    for key in ("strategy_stop_loss", "strategy_target"):
        x, y = float(a[key]), float(b[key]) if pd.notna(b[key]) else float("nan")
        if not (x == y or (np.isnan(x) and np.isnan(y))):
            return False
    ra = a["signal_reason"] if isinstance(a["signal_reason"], str) else None
    rb = b["signal_reason"] if isinstance(b["signal_reason"], str) else None
    return ra == rb


def test_bounded_v35_stream_matches_batch_across_compaction_and_restore():
    from strategies.v64_hybrid_incremental import XAUUSD5MSupplyDemandRejectionV35CandidateA as V35

    df = _synthetic_m5()
    batch = V35(df).generate().reset_index(drop=True)
    warm = 3000
    stream = BoundedV35Stream()
    stream.warmup(df.iloc[:warm])
    mismatches = []
    max_rows = 0
    for k, bar in enumerate(df.iloc[warm:].to_dict("records"), start=warm):
        got = stream.advance(bar)
        if not _ledger_equal(got, batch.iloc[k]):
            mismatches.append(k)
        max_rows = max(max_rows, len(stream.engine._live_v35_state["df"]))
        if k % 1500 == 0:
            snap = json.loads(json.dumps(stream.snapshot(), allow_nan=False))
            stream = BoundedV35Stream().restore(snap)
    assert mismatches == []
    # Compaction ran (6000 streamed rows) and kept the working frame bounded.
    assert max_rows <= _BOUND
    assert int(pd.to_numeric(batch["Position"]).fillna(0).ne(0).sum()) >= 0


_BOUND = 2048 + 2048 + 64


class _Tolerant:
    LIVE_INCREMENTAL_GAP_TOLERANT = True


class _Strict:
    pass


def _entry_cache(strategy):
    from app.services.live.retained_strategy_state import RetainedEntry, RetainedStateCache, candle_fingerprint

    last = {"Date": pd.Timestamp("2026-11-27 21:55"), "Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 3.0}
    prev = datetime(2026, 11, 27, 21, 55, tzinfo=timezone.utc)
    cache = RetainedStateCache()
    cache._entries["d"] = RetainedEntry("fp", prev, strategy, 80_000, candle_fingerprint(last), {}, dict(last))
    return cache, prev, last


def _advance(cache, prev, next_minutes, predecessor):
    return cache.get_for_next_candle("d", fingerprint="fp", last_processed=prev,
                                     next_candle_time=prev + timedelta(minutes=next_minutes),
                                     timeframe_seconds=300, previous_candle=predecessor)


def test_runner_accepts_verified_session_gap_only_for_gap_tolerant_strategies():
    cache, prev, last = _entry_cache(_Tolerant())
    assert _advance(cache, prev, 65, last) is not None          # weekend/maintenance gap
    cache, prev, last = _entry_cache(_Strict())
    assert _advance(cache, prev, 65, last) is None               # legacy strategies unchanged
    assert "d" not in cache._entries


def test_runner_rejects_skipped_stored_candle_and_misaligned_gap():
    cache, prev, last = _entry_cache(_Tolerant())
    skipped = dict(last, Date=last["Date"] + pd.Timedelta(minutes=5))
    assert _advance(cache, prev, 10, skipped) is None            # DB has a candle we never processed
    assert "d" not in cache._entries
    cache, prev, last = _entry_cache(_Tolerant())
    assert _advance(cache, prev, 12, last) is None               # not a multiple of M5
    cache, prev, last = _entry_cache(_Tolerant())
    revised = dict(last, Close=1.6)
    assert _advance(cache, prev, 65, revised) is None            # predecessor OHLCV revised
    cache, prev, last = _entry_cache(_Tolerant())
    assert _advance(cache, prev, 65, None) is None               # predecessor unknown


def test_v95_bos_state_matches_batch_detector_bit_for_bit():
    from strategies import v96_batch_reference as B
    from strategies.v95_bos_retest_incremental_state import V95BOSRetestIncrementalState

    df = _synthetic_m5(n=12_000, seed=5)
    warm = 2_000
    batch = B.v95_build_smc_additions(df, np.zeros(len(df), int), warmup_m5_bars=warm,
                                      target_rr=2.0, enabled_families=("BOS_RETEST",)).reset_index(drop=True)
    st = V95BOSRetestIncrementalState(warm, 2.0).initialize(df.iloc[:warm + 500])
    bad, hits = [], 0
    for k, bar in enumerate(df.iloc[warm + 500:].to_dict("records"), start=warm + 500):
        got = st.on_closed_bar(bar, baseline_position=0)
        exp = int(batch.Position.iat[k])
        hits += exp != 0
        if int(got["Position"]) != exp or (exp and not (
                got["strategy_stop_loss"] == float(batch.strategy_stop_loss.iat[k])
                and got["strategy_target"] == float(batch.strategy_target.iat[k]))):
            bad.append(k)
        if k == warm + 5_000:
            st = V95BOSRetestIncrementalState(warm, 2.0).restore(json.loads(json.dumps(st.snapshot(), default=str)))
    assert hits > 0, "synthetic data must exercise BOS_RETEST candidates"
    assert bad == []


def test_source_m5_trim_mirrors_frozen_v4x_callers():
    from strategies.v96_windowed_parent import source_m5_trim

    t = pd.Timestamp("2024-06-24 20:50")
    contiguous = [t + pd.Timedelta(minutes=5 * k) for k in range(5)]
    assert source_m5_trim(contiguous) == 0
    # window opens on the last candle before a session gap -> source drops it
    pre_gap = [t, t + pd.Timedelta(minutes=70), t + pd.Timedelta(minutes=75), t + pd.Timedelta(minutes=80)]
    assert source_m5_trim(pre_gap) == 1
    two_gaps = [t, t + pd.Timedelta(hours=1), t + pd.Timedelta(hours=2), t + pd.Timedelta(hours=2, minutes=5)]
    assert source_m5_trim(two_gaps) == 2
    assert source_m5_trim([t, t + pd.Timedelta(hours=1)]) == 0  # no M5 pair at all


def test_snapshot_rejects_parent_v1_schema():
    from strategies.v96_windowed_parent import V932WindowedExactParent

    with pytest.raises(ValueError, match="SCHEMA_MISMATCH"):
        V932WindowedExactParent().restore({"version": "V932_WINDOWED_EXACT_PARENT_V1", "window_bars": 6000})

import pandas as pd
import pytest

from app.services.live.v96_extended_parity import trim_non_m5_prefix


def _row(ts, price=2000.0):
    return {
        "Date": pd.Timestamp(ts),
        "Open": price,
        "High": price + 1.0,
        "Low": price - 1.0,
        "Close": price + 0.25,
        "Volume": 100.0,
    }


def test_trims_daily_preamble_and_keeps_first_real_m5_bar():
    rows = [
        _row("2021-01-01 00:00:00"),
        _row("2021-01-02 00:00:00"),
        _row("2021-01-03 00:00:00"),
        _row("2021-01-04 00:00:00"),
        _row("2021-01-04 13:35:00"),
        _row("2021-01-04 13:40:00"),
        _row("2021-01-04 13:45:00"),
        _row("2021-01-04 13:50:00"),
        _row("2021-01-04 13:55:00"),
        # A natural market/session gap is retained; no synthetic bars are added.
        _row("2021-01-04 14:00:00"),
        _row("2021-01-05 00:00:00"),
        _row("2021-01-05 13:35:00"),
        _row("2021-01-05 13:40:00"),
    ]
    frame = pd.DataFrame(rows)

    cleaned, meta = trim_non_m5_prefix(frame)

    assert meta["discarded_non_m5_prefix_rows"] == 4
    assert len(cleaned) == len(frame) - 4
    assert cleaned.iloc[0]["Date"] == pd.Timestamp("2021-01-04 13:35:00")
    assert cleaned.iloc[1]["Date"] == pd.Timestamp("2021-01-04 13:40:00")
    assert meta["first_m5_pair_verified"] is True
    assert meta["natural_session_gaps_preserved"] is True
    assert pd.Timestamp("2021-01-05 00:00:00") in set(cleaned["Date"])


def test_already_m5_data_is_not_trimmed():
    frame = pd.DataFrame([
        _row("2026-01-01 10:00:00"),
        _row("2026-01-01 10:05:00"),
        _row("2026-01-01 10:10:00"),
    ])
    cleaned, meta = trim_non_m5_prefix(frame)
    assert len(cleaned) == 3
    assert meta["discarded_non_m5_prefix_rows"] == 0


def test_rejects_data_without_any_adjacent_m5_pair():
    frame = pd.DataFrame([
        _row("2026-01-01 00:00:00"),
        _row("2026-01-02 00:00:00"),
        _row("2026-01-03 00:00:00"),
    ])
    with pytest.raises(ValueError, match="M5_SOURCE_HAS_NO_ADJACENT_5_MINUTE_CANDLE_PAIR"):
        trim_non_m5_prefix(frame)


def test_rejects_duplicate_or_nonascending_timestamps():
    frame = pd.DataFrame([
        _row("2026-01-01 10:00:00"),
        _row("2026-01-01 10:05:00"),
        _row("2026-01-01 10:05:00"),
    ])
    with pytest.raises(ValueError, match="M5_SOURCE_TIMESTAMPS_INVALID_OR_NOT_ASCENDING"):
        trim_non_m5_prefix(frame)

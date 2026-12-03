"""Shared XAUUSD M5 dataset loader for V9.6 research/parity/benchmark tools.

Reads the supplied CSV once, trims the leading non-M5 daily preamble with the
production helper, and caches a pickle next to the CSV for fast reloads.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_CSV = os.environ.get(
    "V96_XAUUSD_CSV",
    str(Path.home() / "Downloads" / "market_data_5m_xauusd_2021_28nov2026.csv"),
)


def load_m5(csv_path: str | None = None) -> pd.DataFrame:
    from app.services.live.v96_extended_parity import trim_non_m5_prefix

    path = Path(csv_path or DEFAULT_CSV)
    cache = path.with_suffix(".v96_m5.pkl")
    if cache.exists() and cache.stat().st_mtime >= path.stat().st_mtime:
        return pd.read_pickle(cache)
    raw = pd.read_csv(path)
    frame = pd.DataFrame({
        "Date": pd.to_datetime(raw["timestamp"]),
        "Open": raw["open"].astype(float),
        "High": raw["high"].astype(float),
        "Low": raw["low"].astype(float),
        "Close": raw["close"].astype(float),
        "Volume": raw["volume"].astype(float),
    })
    trimmed = trim_non_m5_prefix(frame)
    if isinstance(trimmed, tuple):
        trimmed = trimmed[0]
    trimmed = trimmed.reset_index(drop=True)
    trimmed.to_pickle(cache)
    return trimmed

"""Shared helpers for the NAS100 V4.24 native-incremental research harness.

Data: the supplied ``market_data_5m_nas100_2021_28nov2026.csv`` (UTC M5).
Source: the exact DB-linked V4.24 source (``--source``), executed unmodified.
"""
from __future__ import annotations

import hashlib
import os
import time

import numpy as np
import pandas as pd

DATA = os.environ.get("NAS100_CSV", "/data/market_data_5m_nas100_2021_28nov2026.csv")
SOURCE = os.environ.get("NAS100_V424_SOURCE", "/data/NAS100_M5_V4_24_COMBINED_FILTER_RESEARCH_ONLY.py")
OUT = os.environ.get("NAS100_OUT", "/out")
KEYS = ("Position", "strategy_stop_loss", "strategy_target", "signal_reason")


def load_candles(path: str = DATA) -> pd.DataFrame:
    raw = pd.read_csv(path)
    df = pd.DataFrame({
        "Date": pd.to_datetime(raw["timestamp"], utc=True),
        "Open": raw["open"].astype(float),
        "High": raw["high"].astype(float),
        "Low": raw["low"].astype(float),
        "Close": raw["close"].astype(float),
        "Volume": raw["volume"].astype(float),
    })
    df = df.sort_values("Date").drop_duplicates("Date", keep="last").reset_index(drop=True)
    return df


def data_sha256(df: pd.DataFrame) -> str:
    h = hashlib.sha256()
    h.update(df["Date"].astype("int64").to_numpy().tobytes())
    for c in ("Open", "High", "Low", "Close", "Volume"):
        h.update(np.ascontiguousarray(df[c].to_numpy(float)).tobytes())
    return h.hexdigest()


def read_source(path: str = SOURCE) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def exec_source(source: str) -> dict:
    ns = {"__name__": "nas100_v424_reference"}
    exec(compile(source, "<NAS100 V4.24 frozen>", "exec"), ns)
    return ns


def ledger(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame[list(KEYS)].copy()
    out["Position"] = out["Position"].fillna(0).astype(int)
    out["signal_reason"] = out["signal_reason"].fillna("").astype(str)
    return out


def same_value(a, b) -> bool:
    a_na = a is None or (isinstance(a, float) and np.isnan(a))
    b_na = b is None or (isinstance(b, float) and np.isnan(b))
    if a_na or b_na:
        return a_na and b_na
    return a == b


class Timer:
    def __enter__(self):
        self.t = time.perf_counter()
        return self

    def __exit__(self, *exc):
        self.s = time.perf_counter() - self.t

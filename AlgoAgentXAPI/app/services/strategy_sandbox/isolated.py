"""Backtest adapter for user-authored strategies.

The standard engine instantiates ``strategy_class(df, **params)`` and calls
``generate()``. For user-authored code that class is this adapter: ``generate()``
ships the engine's exact candle frame to the sandbox child (raw float64/int64
buffers), runs the user's class there with the same loader, and merges back only the
engine-consumed signal columns. Engine semantics (next-candle entry, SL/TP, sizing)
are unchanged; user code never runs in the backtest worker process.
"""
from __future__ import annotations

import base64
from typing import Any

import numpy as np
import pandas as pd

from .executor import SandboxUnavailableError, backtest_limits, run_sandbox


class SandboxedStrategyError(RuntimeError):
    pass


def _b64(array: np.ndarray, dtype: str) -> str:
    return base64.b64encode(np.ascontiguousarray(array, dtype=dtype).tobytes()).decode("ascii")


def encode_frame(df: pd.DataFrame) -> dict[str, Any]:
    dates = pd.to_datetime(df["Date"])
    tz = str(dates.dt.tz) if dates.dt.tz is not None else None
    columns: dict[str, str] = {}
    order: list[str] = []
    for name in df.columns:
        if name == "Date":
            continue
        series = df[name]
        if pd.api.types.is_bool_dtype(series) or pd.api.types.is_numeric_dtype(series):
            columns[str(name)] = _b64(pd.to_numeric(series, errors="coerce").to_numpy(dtype="float64"), "<f8")
            order.append(str(name))
    return {
        "length": int(len(df)),
        "tz": tz,
        "date_ns": _b64(dates.astype("int64").to_numpy(), "<i8"),
        "columns": columns,
        "column_order": order,
    }


def generate_signals_isolated(source_code: str, df: pd.DataFrame, params: dict[str, Any]) -> pd.DataFrame:
    request = {"mode": "signals", "source_code": source_code, "strategy_params": params, "frame": encode_frame(df)}
    try:
        result = run_sandbox(request, backtest_limits())
    except SandboxUnavailableError as exc:
        raise SandboxedStrategyError(str(exc)) from exc
    if not result.get("ok"):
        raise SandboxedStrategyError(f"Strategy failed in the isolated sandbox: {result.get('error') or 'unknown error'}")
    length = int(result.get("length", -1))
    if length != len(df):
        raise SandboxedStrategyError("Sandbox returned signals for a different number of candles.")

    out = df.copy()
    out["Position"] = np.frombuffer(base64.b64decode(result["position"]), dtype="<i1").astype(int)
    for column in ("strategy_stop_loss", "strategy_target"):
        if result.get(column):
            values = np.frombuffer(base64.b64decode(result[column]), dtype="<f8")
            if len(values) == len(df):
                out[column] = values
    reasons = result.get("signal_reason")
    if isinstance(reasons, list) and len(reasons) == len(df):
        out["signal_reason"] = pd.Series([None if r is None else str(r) for r in reasons], index=out.index, dtype=object)
    return out


def make_sandboxed_strategy_class(source_code: str, strategy_name: str) -> type:
    class SandboxedUserStrategy:
        SANDBOXED = True

        def __init__(self, df, **params):
            self.df = df
            self.params = dict(params)

        def generate(self):
            return generate_signals_isolated(source_code, self.df, self.params)

    SandboxedUserStrategy.__name__ = "SandboxedUserStrategy"
    SandboxedUserStrategy.__qualname__ = f"SandboxedUserStrategy[{strategy_name}]"
    return SandboxedUserStrategy

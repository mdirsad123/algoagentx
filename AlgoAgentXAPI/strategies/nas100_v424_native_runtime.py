"""NAS100 M5 V4.24 native incremental runtime (bounded-window exact evaluation).

Mode A - FULL_HISTORY: the exact DB-linked V4.24 source and its unchanged
``generate()``.  Always the reference and the fallback.

Mode B - INCREMENTAL: ``initialize`` / ``on_closed_bar`` / ``snapshot`` /
``restore`` on top of the universal native contract.  Every closed candle is
appended to a bounded candle window; the *unmodified V4.24 rules* are then
evaluated on that window and the decision row is emitted.  No candle history
beyond the window is retained, and restart needs no 80K warmup.

Inherited V4.22 (and earlier) right-edge parity defect - root cause
--------------------------------------------------------------------
The accepted historical signals are the rows of a full-history ``generate()``.
Live FULL_HISTORY evaluates only the last rolling 80,000 candles, and the
decision candle is always the frame's final row.  Two source mechanisms then
make the live right edge differ from every accepted historical row:

1. Warmup gates are positional: ``np.arange(n) >= 80000`` (63 literal sites and
   34 ``LIVE_HISTORY_BARS`` loads, V1.4 -> V4.24).  The last row of an 80K
   frame is index 79,999, so V1.4-V4.8 additions/filters and every V4.12-V4.24
   overlay is disabled for every live candle.
2. ``< n-1`` guards (V1.5/V1.7/V1.8, V2.0-V3.1, V3.7, V4.2, V4.3-V4.8) exclude
   the frame's final row even when the frame is longer than 80K.

Neither is a trading rule: (1) is a warmup count expressed as a frame-relative
position and (2) excludes the last row of a historical replay.  This engine:

* anchors the warmup gate to the *absolute* closed-candle count (row ``j`` of a
  window starting at absolute candle ``s`` passes iff ``s + j >= 80000``) by a
  mechanical AST rewrite of the gate expression only - every threshold, filter,
  family, stop and target expression is byte-for-byte the frozen source;
* appends one synthetic pad candle (``t + 5 min``, flat at the decision close,
  zero volume) so the decision candle is not the frame's final row.  Parity
  against references that contain the *real* next candle proves the pad never
  reaches the decision row (no look-ahead, no future data).

The original ``generate()`` is never altered and remains the FULL_HISTORY
fallback.  This module does not grant broker approval: native selection still
requires the DB-bound extended parity report (``retained_strategy_state``).
"""
from __future__ import annotations

import ast
import base64
import copy
import hashlib
import json
import math
import time
import warnings
import zlib
from typing import Any, Mapping

import numpy as np
import pandas as pd

# sha256(source.strip()) of the exact DB-linked V4.24 strategy source.
SOURCE_SHA256 = "e90e05b0722d834ba8708af6fdcbea58b806a319f77a37b971d8c2a376e0d5b1"
VERSION = "NAS100_M5_V4_24_NATIVE_WINDOWED_EXACT_V1"
REPORT_SCHEMA = "NAS100_V424_EXTENDED_INCREMENTAL_PARITY_V1"
WARMUP_BARS = 80_000
DEFAULT_WINDOW_BARS = 6_000
M5 = pd.Timedelta(minutes=5)
CANDLE_COLUMNS = ("Open", "High", "Low", "Close", "Volume")
OUTPUT_COLUMNS = ("Position", "strategy_stop_loss", "strategy_target", "signal_reason")
GATE_NAME = "_NAS100_V424_ABSOLUTE_WARMUP_GATE"
# Audited rewrite inventory for the pinned source (scripts/nas100_v424_research/audit_gates.py).
# 63 literal 80000 sites = 59 expressions + 4 ``warmup=80000`` defaults.
EXPECTED_GATE_SITES = {"constant": 59, "attribute": 34, "default": 4}


def source_digest(source: str) -> str:
    return hashlib.sha256(str(source or "").strip().encode("utf-8")).hexdigest()


def matches_pinned_source(source: str) -> bool:
    return bool(source) and source_digest(source) == SOURCE_SHA256


class _AbsoluteWarmupGate(ast.NodeTransformer):
    """Rewrite only the 80K warmup gate into an absolute-candle-count gate."""

    def __init__(self):
        self.sites = {"constant": 0, "attribute": 0, "default": 0}

    @staticmethod
    def _gate(node: ast.AST) -> ast.AST:
        return ast.copy_location(
            ast.Subscript(value=ast.Name(id=GATE_NAME, ctx=ast.Load()),
                          slice=ast.Constant(0), ctx=ast.Load()), node)

    @staticmethod
    def _is_warmup(node: ast.AST) -> bool:
        return isinstance(node, ast.Constant) and type(node.value) is int and node.value == WARMUP_BARS

    def visit_FunctionDef(self, node: ast.FunctionDef):
        # ``warmup=80000`` defaults are evaluated once at definition time; turn
        # them into a None sentinel resolved at call time.
        positional = node.args.posonlyargs + node.args.args
        prologue = []
        for arg, default in zip(positional[len(positional) - len(node.args.defaults):], list(node.args.defaults)):
            if self._is_warmup(default):
                index = node.args.defaults.index(default)
                node.args.defaults[index] = ast.copy_location(ast.Constant(None), default)
                prologue.append(ast.parse(f"if {arg.arg} is None:\n    {arg.arg} = {GATE_NAME}[0]").body[0])
                self.sites["default"] += 1
        self.generic_visit(node)
        if prologue:
            body = list(node.body)
            insert_at = 1 if (body and isinstance(body[0], ast.Expr)
                              and isinstance(getattr(body[0], "value", None), ast.Constant)
                              and isinstance(body[0].value.value, str)) else 0
            node.body = body[:insert_at] + prologue + body[insert_at:]
        return node

    def visit_Constant(self, node: ast.Constant):
        if self._is_warmup(node):
            self.sites["constant"] += 1
            return self._gate(node)
        return node

    def visit_Attribute(self, node: ast.Attribute):
        self.generic_visit(node)
        if node.attr == "LIVE_HISTORY_BARS" and isinstance(node.ctx, ast.Load):
            self.sites["attribute"] += 1
            return self._gate(node)
        return node


def _windowed_code(source: str):
    tree = ast.parse(str(source).strip(), mode="exec")
    rewriter = _AbsoluteWarmupGate()
    tree = ast.fix_missing_locations(rewriter.visit(tree))
    if rewriter.sites != EXPECTED_GATE_SITES:
        raise ValueError(f"NAS100 V4.24 gate inventory changed: {rewriter.sites}")
    return compile(tree, "<NAS100 V4.24 absolute-gate window>", "exec"), dict(rewriter.sites)


_CODE_CACHE: dict[str, tuple[Any, dict]] = {}


class WindowEvaluator:
    """Exec the absolute-gate variant once; evaluate the frozen rules on a window."""

    def __init__(self, source: str):
        if not matches_pinned_source(source):
            raise ValueError("NAS100 V4.24 native runtime requires the exact pinned DB source")
        digest = source_digest(source)
        if digest not in _CODE_CACHE:
            _CODE_CACHE[digest] = _windowed_code(source)
        code, self.gate_sites = _CODE_CACHE[digest]
        # Same sandbox as the dynamic loader (restricted builtins/imports).
        from app.services.dynamic_strategy_loader import ALLOWED_BUILTINS, _safe_import
        builtins = dict(ALLOWED_BUILTINS)
        builtins["__import__"] = _safe_import
        self._gate = [WARMUP_BARS]
        self._ns: dict[str, Any] = {"__builtins__": builtins, "__name__": "dynamic_strategy",
                                    "pd": pd, "pandas": pd, "np": np, "numpy": np, "math": math,
                                    GATE_NAME: self._gate}
        exec(code, self._ns, self._ns)
        self._strategy = self._ns["Strategy"]
        self._memo: dict | None = None
        for name in MEMO_FUNCTIONS:
            self._ns[name] = self._memoized(name, self._ns[name])

    def _memoized(self, name: str, function):
        """Per-evaluation cache of a pure candle-only feature bank.

        Audited (scripts/nas100_v424_research/audit_purity.py): these functions
        take one frame, never read signal columns and never mutate their input.
        Layers V1.4-V4.24 recompute them on identical candles; the cache returns
        a deep copy so caller-side mutation cannot leak between layers.  Outside
        ``evaluate()`` (e.g. any other caller) the original function runs.
        """
        def wrapper(frame):
            memo = self._memo
            if memo is None:
                return function(frame)
            key = (name, _candle_digest(frame))
            if key not in memo:
                memo[key] = function(frame)
            return copy.deepcopy(memo[key])
        wrapper.__name__ = name
        return wrapper

    def evaluate(self, frame: pd.DataFrame, absolute_start: int, params: Mapping[str, Any],
                 tracker: "EWMTracker | None" = None) -> pd.DataFrame:
        # Row j passes the warmup gate iff absolute_start + j >= 80000.
        self._gate[0] = WARMUP_BARS - int(absolute_start)
        self._memo = {}
        token = _EWM_TRACKER.set(tracker)
        strftime_token = _STRFTIME_MEMO.set({})
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                out = self._strategy(frame, **dict(params)).generate()
            if tracker is not None:
                tracker.finish()
            return out
        finally:
            _STRFTIME_MEMO.reset(strftime_token)
            _EWM_TRACKER.reset(token)
            self._gate[0] = WARMUP_BARS
            self._memo = None


# ---------------------------------------------------------------------------
# Exact EWM state continuation
# ---------------------------------------------------------------------------
# All 84 EWM sites in the source are ``Series.ewm(span|alpha, adjust=False)
# .mean()``.  Their value depends on the series start, so a bounded window
# alone would differ from full history (H4 EMA50 converges only after ~40K M5
# candles).  During a window evaluation each EWM call (identified by its
# deterministic call order) is continued from its exact retained state: the
# carried truth inputs replace the window-start artifacts and pandas' own
# recursion is seeded with the exact prior state, so the arithmetic is the
# library's, bit for bit.  Outside an evaluation scope the patch is inert.
from contextvars import ContextVar  # noqa: E402
from pandas.core.window.ewm import ExponentialMovingWindow  # noqa: E402

_EWM_TRACKER: ContextVar = ContextVar("nas100_v424_ewm_tracker", default=None)
_ORIGINAL_EWM_MEAN = getattr(ExponentialMovingWindow.mean, "_nas100_v424_original", ExponentialMovingWindow.mean)
HEAD = 64          # carried truth inputs/outputs per EWM call
ARTIFACT = 4       # window-start elements whose inputs may be start artifacts
MIN_ALIGN = 16     # compared elements required to align a head buffer


def _tracked_ewm_mean(self, *args, **kwargs):
    result = _ORIGINAL_EWM_MEAN(self, *args, **kwargs)
    tracker = _EWM_TRACKER.get()
    return result if tracker is None else tracker.on_mean(self, result)


_tracked_ewm_mean._nas100_v424_original = _ORIGINAL_EWM_MEAN
if ExponentialMovingWindow.mean is not _tracked_ewm_mean:
    ExponentialMovingWindow.mean = _tracked_ewm_mean


# Date formatting is a pure function of (instants, tz, format) and is repeated
# ~40 times per evaluation on identical candles; cache it within an evaluation.
from pandas.core.arrays.datetimes import DatetimeArray  # noqa: E402

_STRFTIME_MEMO: ContextVar = ContextVar("nas100_v424_strftime_memo", default=None)
_ORIGINAL_STRFTIME = getattr(DatetimeArray.strftime, "_nas100_v424_original", DatetimeArray.strftime)


def _memo_strftime(self, date_format):
    memo = _STRFTIME_MEMO.get()
    if memo is None:
        return _ORIGINAL_STRFTIME(self, date_format)
    key = (hashlib.blake2b(np.ascontiguousarray(self.asi8).tobytes(), digest_size=16).hexdigest(),
           len(self), str(self.tz), str(self.dtype), str(date_format))
    if key not in memo:
        memo[key] = _ORIGINAL_STRFTIME(self, date_format)
    return memo[key].copy()


_memo_strftime._nas100_v424_original = _ORIGINAL_STRFTIME
if DatetimeArray.strftime is not _memo_strftime:
    DatetimeArray.strftime = _memo_strftime


def _bits_equal(a: np.ndarray, b: np.ndarray) -> bool:
    return a.shape == b.shape and np.array_equal(a, b, equal_nan=True)


def _ewm_seeded(x: np.ndarray, alpha_com: float, ignore_na: bool, state: float, gap: int) -> np.ndarray:
    """pandas adjust=False EWM of ``x`` continuing exact state (last weighted value, trailing NaN count)."""
    prefix = np.r_[np.float64(state), np.full(int(gap), np.nan)]
    seeded = pd.Series(np.r_[prefix, x])
    y = _ORIGINAL_EWM_MEAN(seeded.ewm(com=alpha_com, adjust=False, ignore_na=ignore_na))
    return y.to_numpy(float)[len(prefix):]


def _state_before(x: np.ndarray, y: np.ndarray, end: int, state: float, gap: int) -> tuple[float, int]:
    """Exact (weighted, trailing-NaN-count) state before element ``end``."""
    j = end - 1
    nan_run = 0
    while j >= 0 and np.isnan(x[j]):
        nan_run += 1
        j -= 1
    if j >= 0:
        return float(y[j]), nan_run
    return state, gap + nan_run


class EWMHead:
    __slots__ = ("com", "ignore_na", "m5", "state", "gap", "hx", "hy")

    def __init__(self, com, ignore_na, m5, state, gap, hx, hy):
        self.com, self.ignore_na, self.m5 = float(com), bool(ignore_na), bool(m5)
        self.state, self.gap = float(state), int(gap)
        self.hx, self.hy = np.asarray(hx, float), np.asarray(hy, float)

    def to_json(self):
        return [self.com.hex(), self.ignore_na, self.m5, self.state.hex(), self.gap,
                _pack_floats(self.hx), _pack_floats(self.hy)]

    @classmethod
    def from_json(cls, data):
        com, ignore_na, m5, state, gap, hx, hy = data
        return cls(float.fromhex(com), ignore_na, m5, float.fromhex(state), gap, _unpack_floats(hx), _unpack_floats(hy))


def _pack_floats(a: np.ndarray) -> str:
    return base64.b64encode(np.ascontiguousarray(a, dtype="<f8").tobytes()).decode("ascii")


def _unpack_floats(s: str) -> np.ndarray:
    return np.frombuffer(base64.b64decode(s.encode("ascii")), dtype="<f8").copy()


class EWMTracker:
    """Per-evaluation EWM interceptor.

    mode ``record``: full-history (80K warmup) pass; outputs untouched, traces kept.
    mode ``bootstrap``: first window pass; heads derived from the record traces and
    every corrected window EWM is verified bit-for-bit against the full pass.
    mode ``step``: steady state; heads aligned to the new window and advanced.
    """

    def __init__(self, mode: str, *, frame_rows: int, heads: list | None = None,
                 record: list | None = None, m5_shift: int = 1, keep_tail: int | None = None):
        self.mode, self.frame_rows, self.m5_shift = mode, int(frame_rows), int(m5_shift)
        self.keep_tail = keep_tail
        self.heads_in = heads or []
        self.record_in = record or []
        self.heads_out: list[EWMHead] = []
        self.record_out: list[tuple] = []
        self.k = 0

    def on_mean(self, ewm: ExponentialMovingWindow, result):
        if not isinstance(result, pd.Series):
            raise ValueError("NAS100 V4.24 EWM tracker supports Series only")
        if ewm.adjust or ewm.times is not None or (ewm.min_periods or 0) > 1:
            raise ValueError("NAS100 V4.24 EWM tracker requires adjust=False without times/min_periods")
        k, self.k = self.k, self.k + 1
        x = np.asarray(ewm.obj.to_numpy(dtype=float), dtype=float)
        y = result.to_numpy(dtype=float)
        com, ignore_na, m5 = float(ewm._com), bool(ewm.ignore_na), len(x) == self.frame_rows
        if self.mode == "record":
            trimmed = bool(m5 and self.keep_tail and len(x) > self.keep_tail)
            if trimmed:
                x, y = x[-self.keep_tail:].copy(), y[-self.keep_tail:].copy()
            self.record_out.append((com, ignore_na, m5, x, y, trimmed))
            return result
        if self.mode == "bootstrap":
            corrected, head = self._bootstrap(k, x, com, ignore_na, m5)
        else:
            corrected, head = self._step(k, x, com, ignore_na, m5)
        self.heads_out.append(head)
        return pd.Series(corrected, index=result.index, name=result.name)

    def _make_head(self, com, ignore_na, m5, x_fix, y, state, gap):
        n = min(HEAD, len(x_fix))
        return EWMHead(com, ignore_na, m5, state, gap, x_fix[:n].copy(), y[:n].copy())

    def _bootstrap(self, k, x, com, ignore_na, m5):
        if k >= len(self.record_in):
            raise ValueError("EWM call sequence longer than the warmup record")
        rcom, rignore, rm5, fx, fy, trimmed = self.record_in[k]
        if (rcom, rignore, rm5) != (com, ignore_na, m5):
            raise ValueError(f"EWM call {k} differs from the warmup record")
        d = len(fx) - len(x)  # both frames end on the same candle + pad
        if d < 0:
            raise ValueError("EWM window longer than warmup")
        if trimmed and (d < 1 or np.all(np.isnan(fx[:d]))):
            raise ValueError(f"EWM call {k} warmup state lies before the retained record tail")
        state, gap = _state_before(fx, fy, d, np.nan, 0)
        x_fix = x.copy()
        n = min(HEAD, len(x))
        if not np.array_equal(x[ARTIFACT:n], fx[d + ARTIFACT:d + n], equal_nan=True):
            raise ValueError(f"EWM call {k} inputs differ beyond the start-artifact zone")
        x_fix[:n] = fx[d:d + n]
        corrected = _ewm_seeded(x_fix, com, ignore_na, state, gap)
        if not _bits_equal(corrected, fy[d:]):
            raise ValueError(f"EWM call {k} window continuation differs from full warmup history")
        return corrected, self._make_head(com, ignore_na, m5, x_fix, corrected, state, gap)

    def _align(self, head: EWMHead, x: np.ndarray, m5: bool) -> list[int]:
        if head.m5 and m5:
            return [self.m5_shift]
        found = []
        n_head = len(head.hx)
        for d in range(0, n_head - ARTIFACT - MIN_ALIGN + 1):
            hi = min(n_head - d, len(x))
            if hi - ARTIFACT >= MIN_ALIGN and np.array_equal(x[ARTIFACT:hi], head.hx[ARTIFACT + d:hi + d], equal_nan=True):
                found.append(d)
        return found

    def _step(self, k, x, com, ignore_na, m5):
        if k >= len(self.heads_in):
            raise ValueError("EWM call sequence longer than the retained state")
        head = self.heads_in[k]
        if (head.com, head.ignore_na, head.m5) != (com, ignore_na, m5):
            raise ValueError(f"EWM call {k} differs from retained state")
        outcomes = []
        for d in self._align(head, x, m5):
            if d > len(head.hx):
                continue
            state, gap = _state_before(head.hx, head.hy, d, head.state, head.gap)
            x_fix = x.copy()
            carry = min(len(head.hx) - d, len(x))
            if not np.array_equal(x[ARTIFACT:carry], head.hx[d + ARTIFACT:d + carry], equal_nan=True):
                continue
            x_fix[:carry] = head.hx[d:d + carry]
            outcomes.append((x_fix, state, gap))
        if not outcomes:
            raise ValueError(f"EWM call {k} could not be aligned to retained state")
        first = outcomes[0]
        for other in outcomes[1:]:
            if not (np.array_equal(other[0], first[0], equal_nan=True)
                    and np.float64(other[1]).tobytes() == np.float64(first[1]).tobytes() and other[2] == first[2]):
                raise ValueError(f"EWM call {k} alignment is ambiguous")
        x_fix, state, gap = first
        corrected = _ewm_seeded(x_fix, com, ignore_na, state, gap)
        return corrected, self._make_head(com, ignore_na, m5, x_fix, corrected, state, gap)

    def finish(self):
        if self.mode == "step" and self.k != len(self.heads_in):
            raise ValueError("EWM call sequence shorter than the retained state")
        if self.mode == "bootstrap" and self.k != len(self.record_in):
            raise ValueError("EWM call sequence shorter than the warmup record")


MEMO_FUNCTIONS = ("_v14bank_make_bank", "_v15bank_make_bank", "_v17bank_make_bank",
                  "_v24_minimal_bank", "_v27_bank", "gen_features")


def _candle_digest(frame: pd.DataFrame) -> tuple:
    h = hashlib.blake2b(digest_size=16)
    h.update(pd.to_datetime(frame["Date"], utc=True).to_numpy(dtype="datetime64[ns]").view("i8").tobytes())
    for col in CANDLE_COLUMNS:
        h.update(np.ascontiguousarray(frame[col].to_numpy(dtype=float)).tobytes())
    h.update(np.ascontiguousarray(frame.index.to_numpy()).astype("i8", copy=False).tobytes()
             if frame.index.dtype.kind in "iu" else repr(list(frame.index)).encode())
    return (len(frame), tuple(frame.columns.intersection(CANDLE_COLUMNS + ("Date",))), h.hexdigest())


def _utc(value) -> pd.Timestamp:
    t = pd.Timestamp(value)
    if pd.isna(t):
        raise ValueError("Missing candle time")
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def canonical_bar(bar: Mapping[str, Any]) -> tuple[int, tuple[float, ...]]:
    t = _utc(bar.get("Date", bar.get("timestamp", bar.get("candle_time"))))
    if t.value % (300 * 10**9):
        raise ValueError("NAS100 V4.24 requires M5-aligned candles")
    values = tuple(float(bar[k] if k in bar else bar[k.lower()]) for k in CANDLE_COLUMNS)
    if not all(math.isfinite(x) for x in values):
        raise ValueError("Nonfinite OHLCV")
    o, h, l, c, _ = values  # noqa: E741
    if h < max(o, c, l) or l > min(o, c):
        raise ValueError("Invalid OHLC")
    return int(t.value), values


def output_record(row: Mapping[str, Any]) -> dict[str, Any]:
    pos = row.get("Position")
    pos = 0 if pos is None or (isinstance(pos, float) and math.isnan(pos)) else int(pos)
    out = {"Position": pos}
    for key in ("strategy_stop_loss", "strategy_target"):
        value = row.get(key)
        out[key] = None if value is None or pd.isna(value) else float(value)
    reason = row.get("signal_reason")
    out["signal_reason"] = "" if reason is None or (not isinstance(reason, str) and pd.isna(reason)) else str(reason)
    return out


def _pack(times: np.ndarray, values: np.ndarray) -> str:
    raw = np.ascontiguousarray(times, dtype="<i8").tobytes() + np.ascontiguousarray(values, dtype="<f8").tobytes()
    return base64.b64encode(zlib.compress(raw, 6)).decode("ascii")


def _unpack(blob: str, count: int) -> tuple[np.ndarray, np.ndarray]:
    raw = zlib.decompress(base64.b64decode(blob.encode("ascii")))
    if len(raw) != count * 8 * (1 + len(CANDLE_COLUMNS)):
        raise ValueError("Checkpoint window size mismatch")
    times = np.frombuffer(raw[:count * 8], dtype="<i8").copy()
    values = np.frombuffer(raw[count * 8:], dtype="<f8").copy().reshape(count, len(CANDLE_COLUMNS))
    return times, values


class NAS100V424NativeState:
    """Bounded retained state: candle window, absolute candle count, exact EWM heads."""

    def __init__(self, window_bars: int):
        if int(window_bars) < 4_000:
            raise ValueError("Window too short for V4.24 weekly/rolling lookbacks")
        self.window_bars = int(window_bars)
        self.times = np.empty(0, dtype=np.int64)
        self.values = np.empty((0, len(CANDLE_COLUMNS)), dtype=float)
        self.count = 0  # absolute closed candles seen since warmup start
        self.heads: list[EWMHead] = []
        self.last_output: dict[str, Any] | None = None

    @property
    def absolute_start(self) -> int:
        return self.count - len(self.times)

    def appended(self, t_ns: int, values: tuple[float, ...]) -> "NAS100V424NativeState":
        nxt = NAS100V424NativeState(self.window_bars)
        nxt.times = np.append(self.times, np.int64(t_ns))[-self.window_bars:]
        nxt.values = np.vstack([self.values, np.asarray(values, float)])[-self.window_bars:]
        nxt.count = self.count + 1
        nxt.heads = self.heads
        return nxt

    def frame(self) -> pd.DataFrame:
        """Window + one synthetic pad candle (t+5min, flat at the decision close, zero volume)."""
        close = self.values[-1, 3]
        times = np.append(self.times, self.times[-1] + M5.value)
        values = np.vstack([self.values, [close, close, close, close, 0.0]])
        df = pd.DataFrame(values, columns=list(CANDLE_COLUMNS))
        df.insert(0, "Date", pd.to_datetime(times, utc=True))
        return df

    def to_json(self) -> dict[str, Any]:
        return {"window_bars": self.window_bars, "count": int(self.count), "bars": int(len(self.times)),
                "first_ns": int(self.times[0]), "last_ns": int(self.times[-1]),
                "window": _pack(self.times, self.values),
                "ewm_heads": base64.b64encode(zlib.compress(json.dumps(
                    [h.to_json() for h in self.heads], separators=(",", ":")).encode(), 6)).decode("ascii"),
                "ewm_head_count": len(self.heads), "last_output": self.last_output}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "NAS100V424NativeState":
        state = cls(int(data["window_bars"]))
        bars = int(data["bars"])
        state.times, state.values = _unpack(str(data["window"]), bars)
        state.count = int(data["count"])
        state.heads = [EWMHead.from_json(h) for h in json.loads(zlib.decompress(
            base64.b64decode(str(data["ewm_heads"]).encode("ascii"))))]
        state.last_output = dict(data["last_output"]) if data.get("last_output") is not None else None
        if bars != state.window_bars or state.count < bars:
            raise ValueError("Checkpoint window length mismatch")
        if len(state.heads) != int(data["ewm_head_count"]) or not state.heads:
            raise ValueError("Checkpoint EWM state mismatch")
        if int(state.times[0]) != int(data["first_ns"]) or int(state.times[-1]) != int(data["last_ns"]):
            raise ValueError("Checkpoint window boundary mismatch")
        if np.any(np.diff(state.times) <= 0) or np.any(state.times % (300 * 10**9)):
            raise ValueError("Checkpoint candles not sorted, unique and M5-aligned")
        if not np.all(np.isfinite(state.values)):
            raise ValueError("Checkpoint contains nonfinite OHLCV")
        return state


def _checksum(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def same_output(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    for key in OUTPUT_COLUMNS:
        x, y = a.get(key), b.get(key)
        if key in ("strategy_stop_loss", "strategy_target"):
            if (x is None) != (y is None) or (x is not None and float(x) != float(y)):
                return False
        elif x != y:
            return False
    return True


def _frame_from(times: np.ndarray, values: np.ndarray, *, pad: bool) -> pd.DataFrame:
    if pad:
        close = values[-1, 3]
        times = np.append(times, times[-1] + M5.value)
        values = np.vstack([values, [close, close, close, close, 0.0]])
    df = pd.DataFrame(values, columns=list(CANDLE_COLUMNS))
    df.insert(0, "Date", pd.to_datetime(times, utc=True))
    return df


def _decision_row(out: pd.DataFrame, frame_rows: int, decision_ns: int) -> dict[str, Any]:
    if len(out) != frame_rows:
        raise ValueError("V4.24 evaluation dropped candles")
    row = out.iloc[-2]  # decision candle; the final row is the synthetic pad
    if pd.Timestamp(row["Date"]).value != int(decision_ns):
        raise ValueError("V4.24 evaluation row/candle misalignment")
    return output_record(row)


def build_native_class(base: type, source: str) -> type:
    """Native lifecycle around the *unchanged* DB V4.24 class (generate() inherited)."""
    if not matches_pinned_source(source):
        raise ValueError("NAS100 V4.24 native runtime requires the exact pinned DB source")
    from app.services.live.universal_incremental import make_incremental_strategy_class
    pinned_source = str(source).strip()

    class NAS100V424NativeIncremental(base):
        VERSION = globals()["VERSION"]
        LIVE_INCREMENTAL_STATE_SCHEMA_VERSION = 1
        LIVE_INCREMENTAL_CAPITAL_INDEPENDENT = True
        # Real broker sessions (daily break, weekends) are part of history; the
        # runner accepts a gap only when no stored candle was skipped.
        LIVE_INCREMENTAL_GAP_TOLERANT = True
        NATIVE_INCREMENTAL_RELEASE_ELIGIBLE = True
        NATIVE_REPORT_SCHEMA = REPORT_SCHEMA
        REQUIRED_HISTORY_BARS = WARMUP_BARS
        WINDOW_BARS = DEFAULT_WINDOW_BARS
        ENGINE_MODE = "FROZEN_V424_ABSOLUTE_GATE_WINDOW_EXACT_EWM_STATE_SYNTHETIC_PAD"

        def __init__(self, df, **kwargs):
            super().__init__(df, **kwargs)
            self._native_params = {k: v for k, v in kwargs.items() if not str(k).startswith("v424_")}
            self._window_bars = int(kwargs.get("v424_window_bars", self.WINDOW_BARS))
            self._native: NAS100V424NativeState | None = None
            self._evaluator: WindowEvaluator | None = None
            self.native_timings: dict[str, float] = {}

        def _eval(self) -> WindowEvaluator:
            if self._evaluator is None:
                self._evaluator = WindowEvaluator(pinned_source)
            return self._evaluator

        def _emit(self, state: NAS100V424NativeState, record: dict[str, Any]) -> dict[str, Any]:
            bar = dict(zip(CANDLE_COLUMNS, map(float, state.values[-1])))
            return {"Date": pd.Timestamp(int(state.times[-1]), tz="UTC"), **bar, **record}

        def _params_identity(self):
            return json.loads(json.dumps({**self._native_params, "_window_bars": self._window_bars},
                                         sort_keys=True, default=str))

        # --------------------------------------------------------- lifecycle
        def initialize(self, history, context):
            self._native = None
            if len(history) != WARMUP_BARS:
                raise ValueError(f"NAS100 V4.24 native warmup requires exactly {WARMUP_BARS} closed M5 candles")
            records = history.to_dict("records")
            times = np.empty(len(records), dtype=np.int64)
            values = np.empty((len(records), len(CANDLE_COLUMNS)), dtype=float)
            for i, record in enumerate(records):
                times[i], values[i] = canonical_bar(record)
            if np.any(np.diff(times) <= 0):
                raise ValueError("Warmup candles must be sorted and unique")
            W = self._window_bars
            if W >= WARMUP_BARS:
                raise ValueError("Window must be shorter than the 80K warmup")
            started = time.perf_counter()
            # 1) Record pass over the complete 80K warmup (+pad): exact EWM traces.
            full = _frame_from(times, values, pad=True)
            recorder = EWMTracker("record", frame_rows=len(full), keep_tail=W + 1 + 4096)
            full_out = self._eval().evaluate(full, 0, self._native_params, recorder)
            full_decision = _decision_row(full_out, len(full), times[-1])
            del full, full_out
            # 2) Bootstrap the bounded window; every corrected EWM is verified
            #    bit-for-bit against the full warmup pass.
            state = NAS100V424NativeState(W)
            state.times, state.values, state.count = times[-W:].copy(), values[-W:].copy(), len(records)
            frame = state.frame()
            boot = EWMTracker("bootstrap", frame_rows=len(frame), record=recorder.record_out)
            del recorder
            decision = _decision_row(self._eval().evaluate(frame, state.absolute_start, self._native_params, boot),
                                     len(frame), times[-1])
            if not same_output(decision, full_decision):
                raise ValueError(f"NAS100 V4.24 window bootstrap mismatch: {decision} != {full_decision}")
            generated = (context or {}).get("generated")
            if generated is not None:
                # The cold 80K generate() ends on absolute candle 79,999 where every
                # gated overlay is legitimately inactive (warmup); same candle, same rules.
                expected = output_record(generated.iloc[-1])
                if pd.Timestamp(generated.iloc[-1]["Date"]).value != int(times[-1]) or not same_output(decision, expected):
                    raise ValueError(f"NAS100 V4.24 warmup parity mismatch: {decision} != {expected}")
            state.heads = boot.heads_out
            state.last_output = decision
            self._native = state
            self.native_timings["initialize_seconds"] = time.perf_counter() - started
            return True

        def on_closed_bar(self, bar):
            state = self._native
            if state is None:
                raise ValueError("NAS100 V4.24 native state requires initialize/restore")
            t_ns, values = canonical_bar(bar)
            last_ns = int(state.times[-1])
            if t_ns == last_ns:
                if tuple(map(float, state.values[-1])) == values and state.last_output is not None:
                    return self._emit(state, dict(state.last_output))  # idempotent duplicate
                self._native = None
                raise ValueError("Revised OHLCV for an already processed candle; cold re-initialization required")
            if t_ns < last_ns:
                self._native = None
                raise ValueError("Out-of-order candle; cold re-initialization required")
            # Forward gaps (daily break / weekend) are real history: the window
            # holds exactly the stored candles the full-history replay holds.
            started = time.perf_counter()
            try:
                nxt = state.appended(t_ns, values)
                frame = nxt.frame()
                tracker = EWMTracker("step", frame_rows=len(frame), heads=state.heads, m5_shift=1)
                decision = _decision_row(self._eval().evaluate(frame, nxt.absolute_start, self._native_params, tracker),
                                         len(frame), t_ns)
                nxt.heads = tracker.heads_out
            except Exception:
                self._native = None  # never reuse a possibly inconsistent state
                raise
            nxt.last_output = decision
            self._native = nxt
            self.native_timings["last_bar_seconds"] = time.perf_counter() - started
            return self._emit(nxt, dict(decision))

        def snapshot(self):
            if self._native is None:
                raise ValueError("Cannot snapshot uninitialized NAS100 V4.24 state")
            payload = {"schema": self.LIVE_INCREMENTAL_STATE_SCHEMA_VERSION, "version": self.VERSION,
                       "source_sha256": SOURCE_SHA256, "params": self._params_identity(),
                       "state": self._native.to_json()}
            payload["checksum"] = _checksum(payload)
            return payload

        def restore(self, snapshot, context):
            self._native = None
            payload = {k: v for k, v in dict(snapshot).items() if k != "checksum"}
            if snapshot.get("checksum") != _checksum(payload):
                raise ValueError("NAS100 V4.24 checkpoint checksum mismatch")
            if (payload.get("schema") != self.LIVE_INCREMENTAL_STATE_SCHEMA_VERSION
                    or payload.get("version") != self.VERSION
                    or payload.get("source_sha256") != SOURCE_SHA256):
                raise ValueError("Incompatible NAS100 V4.24 checkpoint")
            if payload.get("params") != self._params_identity():
                raise ValueError("NAS100 V4.24 checkpoint parameters differ")
            state = NAS100V424NativeState.from_json(payload["state"])
            if state.count < WARMUP_BARS or state.last_output is None or state.window_bars != self._window_bars:
                raise ValueError("Incomplete NAS100 V4.24 checkpoint")
            self._native = state
            return True

    NAS100V424NativeIncremental.__name__ = base.__name__ + "_V424Native"
    NAS100V424NativeIncremental.__qualname__ = NAS100V424NativeIncremental.__name__
    return make_incremental_strategy_class(NAS100V424NativeIncremental)

"""GBPUSD M5 V11.1 native incremental runtime (bounded-window exact evaluation).

Mode A - FULL_HISTORY: the exact DB-linked V11.1 guide-compat source and its
unchanged ``generate()`` on the latest 160,000 candles.  Always the reference
and the fallback.

Mode B - INCREMENTAL: ``initialize`` / ``on_closed_bar`` / ``snapshot`` /
``restore`` on top of the universal native contract.  Every closed candle is
appended to a bounded candle window and the *unmodified V11.1 rules* are
evaluated on that window; the decision is the window's final row (V11.1 has no
``< n-1`` right-edge guards, so no synthetic pad candle is used - a zero-volume
pad would also be rejected by the V3.3/V3.9 real-volume checks).

What makes a bounded window reproduce the long-history result exactly
--------------------------------------------------------------------
1. Warmup gates are positional (``np.arange(n) >= 80000`` at 17 sites, the
   ``n < 80000`` guard of the V10.1 feature bank, and the wrapper's
   ``MIN_HISTORY_ROWS`` / ``LIVE_HISTORY_BARS`` attributes).  A mechanical AST
   rewrite turns each gate threshold ``K`` into ``K - offset`` where ``offset``
   is the number of candles that precede the window in the warmup-anchored
   history, i.e. the gate is applied to the *absolute* candle count.  No
   threshold, filter, family, stop or target expression is altered.
2. All 369 EWM calls are ``Series.ewm(span|alpha, adjust=False).mean()``.  The
   daily EMA20/EMA50 never converge within 160K candles, so each EWM call is
   continued from its exact retained state (the NAS100 V4.24 EWM tracker:
   pandas' own recursion seeded with the exact prior state, bit for bit).
3. The V4.70+ session VWAP differences *global* running sums
   (``np.cumsum(vol*typ)``); each running sum is seeded with the exact prior
   running total (strictly sequential accumulation, bit for bit).
4. Four candle-only feature banks recomputed by up to 11 layers are memoized
   within one evaluation (content-keyed, input-mutation checked, deep copies).

Reference semantics: the engine output for candle ``r`` equals the ORIGINAL
``generate()`` run over the same stored candles from the warmup start through
``r`` (the frame live FULL_HISTORY would see if it never dropped old candles).
The extended parity tool proves this per candle with zero mismatches.

The original ``generate()`` is never altered and remains the FULL_HISTORY
fallback.  This module does not grant broker approval: native selection still
requires the DB-bound extended parity report (``execution_policy``).
"""
from __future__ import annotations

import ast
import base64
import copy
import hashlib
import json
import math
import time
import types
import warnings
import zlib
from contextvars import ContextVar
from typing import Any, Mapping

import numpy as np
import pandas as pd

from strategies import nas100_v424_native_runtime as _ewm  # exact EWM continuation + strftime memo

# sha256(source.strip()) of the exact DB-linked V11.1 guide-compat source.
SOURCE_SHA256 = "1244e4714ad6971fda98d00e81125d811691afe44deb74fd408524279200d37e"
VERSION = "GBPUSD_M5_V11_1_NATIVE_WINDOWED_EXACT_V1"
REPORT_SCHEMA = "GBPUSD_V111_EXTENDED_INCREMENTAL_PARITY_V1"
WARMUP_BARS = 160_000          # = the wrapper's LIVE_HISTORY_BARS / REQUIRED_HISTORY_BARS
# Measured window-start effect (warmup-anchored full pass vs window, every row,
# four eras 2023-2026): <= 1,863 bars (previous-week levels, cooldown chains).
# 20,000 bars keeps a >= 10x margin at ~2-3 s per candle.
DEFAULT_WINDOW_BARS = 20_000
MIN_WINDOW_BARS = 12_000
CANDLE_COLUMNS = ("Open", "High", "Low", "Close", "Volume")
OUTPUT_COLUMNS = ("Position", "strategy_stop_loss", "strategy_target", "signal_reason")
OFFSET_NAME = "_GBPUSD_V111_ABSOLUTE_OFFSET"
GATE_CONSTANTS = (80_000,)
GATE_ATTRIBUTES = ("LIVE_HISTORY_BARS", "MIN_HISTORY_ROWS", "REQUIRED_HISTORY_BARS")
# Audited rewrite inventory for the pinned source.
# 18 expressions = 17 ``np.arange(..) >= 80000`` gates + the V10.1 ``n < 80000`` guard;
# 2 attribute loads = V5.98 ``self.LIVE_HISTORY_BARS`` + wrapper ``self.MIN_HISTORY_ROWS``;
# 53 class-level ``LIVE_HISTORY_BARS = 80000`` / ``MIN_HISTORY_ROWS = 80000`` declarations kept.
EXPECTED_GATE_SITES = {"constant": 18, "attribute": 2, "class_constant_kept": 53}
PRIVATE_KWARGS = ("v111_window_bars",)


def source_digest(source: str) -> str:
    return hashlib.sha256(str(source or "").strip().encode("utf-8")).hexdigest()


def matches_pinned_source(source: str) -> bool:
    return bool(source) and source_digest(source) == SOURCE_SHA256


class _AbsoluteWarmupGate(ast.NodeTransformer):
    """Rewrite only warmup-gate thresholds ``K`` into ``K - offset``."""

    def __init__(self):
        self.sites = {"constant": 0, "attribute": 0, "class_constant_kept": 0}
        self._class_depth = 0
        self._function_depth = 0

    @staticmethod
    def _minus_offset(node: ast.AST) -> ast.AST:
        offset = ast.Subscript(value=ast.Name(id=OFFSET_NAME, ctx=ast.Load()),
                               slice=ast.Constant(0), ctx=ast.Load())
        return ast.copy_location(ast.BinOp(left=node, op=ast.Sub(), right=offset), node)

    def visit_ClassDef(self, node: ast.ClassDef):
        self._class_depth += 1
        saved, self._function_depth = self._function_depth, 0
        for i, stmt in enumerate(node.body):
            # Class-level ``LIVE_HISTORY_BARS = 80000`` constants are declarations;
            # their *loads* are rewritten instead (visit_Attribute).
            if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant) \
                    and type(stmt.value.value) is int and stmt.value.value in GATE_CONSTANTS:
                self.sites["class_constant_kept"] += 1
                continue
            node.body[i] = self.visit(stmt)
        self._function_depth = saved
        self._class_depth -= 1
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef):
        for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
            if isinstance(default, ast.Constant) and type(default.value) is int and default.value in GATE_CONSTANTS:
                raise ValueError("Unsupported warmup default argument in pinned V11.1 source")
        self._function_depth += 1
        self.generic_visit(node)
        self._function_depth -= 1
        return node

    def visit_Constant(self, node: ast.Constant):
        if type(node.value) is int and node.value in GATE_CONSTANTS:
            self.sites["constant"] += 1
            return self._minus_offset(node)
        return node

    def visit_Attribute(self, node: ast.Attribute):
        self.generic_visit(node)
        if node.attr in GATE_ATTRIBUTES and isinstance(node.ctx, ast.Load):
            self.sites["attribute"] += 1
            return self._minus_offset(node)
        return node


def _windowed_code(source: str):
    tree = ast.parse(str(source).strip(), mode="exec")
    rewriter = _AbsoluteWarmupGate()
    tree = ast.fix_missing_locations(rewriter.visit(tree))
    if rewriter.sites != EXPECTED_GATE_SITES:
        raise ValueError(f"GBPUSD V11.1 gate inventory changed: {rewriter.sites}")
    return compile(tree, "<GBPUSD V11.1 absolute-gate window>", "exec"), dict(rewriter.sites)


_CODE_CACHE: dict[str, tuple[Any, dict]] = {}

# Candle-only feature banks taking exactly one DataFrame (see WindowEvaluator._memoized).
MEMO_FUNCTIONS = ("prepare_features", "prepare_v230_features", "v101_feature_bank", "v105_feature_bank")


def frame_digest(frame: pd.DataFrame) -> tuple:
    rows = pd.util.hash_pandas_object(frame, index=True).to_numpy()
    h = hashlib.blake2b(np.ascontiguousarray(rows).tobytes(), digest_size=16)
    h.update(repr([(str(c), str(t)) for c, t in frame.dtypes.items()]).encode())
    return len(frame), h.hexdigest()


# ---------------------------------------------------------------------------
# Exact running-sum (np.cumsum) continuation
# ---------------------------------------------------------------------------
# V4.70+ computes a session VWAP as the difference of *global* running sums
# (``np.cumsum(vol*typ)``) and the base features keep a global gap counter.  A
# float running sum's rounding depends on where the frame starts, so the
# window's sums are seeded with the exact prior running total of the
# warmup-anchored history.  ``np.add.accumulate`` is strictly sequential, so a
# seeded sum is bit-identical; bootstrap verifies it against the full pass.
# Only the strategy namespace's ``np`` is routed here (a module proxy).
_CUMSUM_TRACKER: ContextVar = ContextVar("gbpusd_v111_cumsum_tracker", default=None)
_ORIGINAL_CUMSUM = np.cumsum
CS_ARTIFACT = 4  # window-start elements whose inputs may be start artifacts


def _tracked_cumsum(a, axis=None, dtype=None, out=None):
    tracker = _CUMSUM_TRACKER.get()
    if tracker is None:
        return _ORIGINAL_CUMSUM(a, axis=axis, dtype=dtype, out=out)
    if axis is not None or dtype is not None or out is not None:
        raise ValueError("GBPUSD V11.1 cumsum tracker supports 1-D default cumsum only")
    return tracker.on_cumsum(a)


def _numpy_proxy() -> types.ModuleType:
    proxy = types.ModuleType("numpy")
    proxy.__dict__.update(np.__dict__)
    proxy.cumsum = _tracked_cumsum
    return proxy


def _seeded_cumsum(x: np.ndarray, state, dtype: np.dtype) -> np.ndarray:
    return _ORIGINAL_CUMSUM(np.concatenate([np.asarray([state], dtype=dtype), x.astype(dtype)]))[1:]


class CumsumHead:
    __slots__ = ("dtype", "state", "hx")

    def __init__(self, dtype, state, hx):
        self.dtype, self.hx = np.dtype(dtype), np.asarray(hx)
        self.state = np.asarray([state], dtype=self.dtype)[0]

    def to_json(self):
        state = float(self.state).hex() if self.dtype.kind == "f" else int(self.state)
        raw = np.ascontiguousarray(self.hx, dtype="<f8" if self.hx.dtype.kind == "f" else "<i8").tobytes()
        return [self.dtype.str, state, self.hx.dtype.str, base64.b64encode(raw).decode("ascii")]

    @classmethod
    def from_json(cls, data):
        dtype, state, hx_dtype, raw = data
        dtype, hx_dtype = np.dtype(dtype), np.dtype(hx_dtype)
        state = float.fromhex(state) if dtype.kind == "f" else int(state)
        hx = np.frombuffer(base64.b64decode(raw.encode("ascii")),
                           dtype="<f8" if hx_dtype.kind == "f" else "<i8").astype(hx_dtype)
        return cls(dtype, state, hx)


class EWMTracker(_ewm.EWMTracker):
    """NAS100 V4.24 exact EWM continuation (also ``min_periods`` > 1) + exact cumsum continuation.

    EWM continuation seeds pandas' recursion with a state that already holds far
    more than ``min_periods`` observations (the 160K warmup), so the warm-up
    NaN mask can never apply inside a window; bootstrap verifies every
    corrected EWM and running sum bit-for-bit against the full warmup pass.
    """

    def __init__(self, mode: str, *, frame_rows: int, heads: list | None = None, record: list | None = None,
                 m5_shift: int = 1, keep_tail: int | None = None,
                 cs_heads: list | None = None, cs_record: list | None = None):
        super().__init__(mode, frame_rows=frame_rows, heads=heads, record=record,
                         m5_shift=m5_shift, keep_tail=keep_tail)
        self.cs_heads_in = cs_heads or []
        self.cs_record_in = cs_record or []
        self.cs_heads_out: list[CumsumHead] = []
        self.cs_record_out: list[tuple] = []
        self.ck = 0

    def on_cumsum(self, a):
        x = np.asarray(a)
        if x.ndim != 1 or len(x) != self.frame_rows:
            raise ValueError("GBPUSD V11.1 cumsum tracker supports M5-length 1-D inputs only")
        k, self.ck = self.ck, self.ck + 1
        y = _ORIGINAL_CUMSUM(x)
        if self.mode == "record":
            keep = len(x) if not self.keep_tail else min(len(x), self.keep_tail)
            self.cs_record_out.append((y.dtype.str, len(x), x[-keep:].copy(), y[-keep:].copy()))
            return y
        if self.mode == "bootstrap":
            if k >= len(self.cs_record_in):
                raise ValueError("cumsum call sequence longer than the warmup record")
            dtype, full_len, fx, fy = self.cs_record_in[k]
            if np.dtype(dtype) != y.dtype:
                raise ValueError(f"cumsum call {k} differs from the warmup record")
            d = full_len - len(x)            # both frames end on the same candle
            base = full_len - len(fx)        # absolute index of the record tail's first element
            if d < 1 or d - 1 < base:
                raise ValueError(f"cumsum call {k} warmup state lies before the retained record tail")
            state = fy[d - 1 - base]
            truth = fx[d - base:]
            if not np.array_equal(x[CS_ARTIFACT:], truth[CS_ARTIFACT:]):
                raise ValueError(f"cumsum call {k} inputs differ beyond the start-artifact zone")
            x_fix = x.copy()
            x_fix[:CS_ARTIFACT] = truth[:CS_ARTIFACT]
            corrected = _seeded_cumsum(x_fix, state, y.dtype)
            if not np.array_equal(corrected, fy[d - base:]):
                raise ValueError(f"cumsum call {k} window continuation differs from full warmup history")
        else:
            if k >= len(self.cs_heads_in):
                raise ValueError("cumsum call sequence longer than the retained state")
            head = self.cs_heads_in[k]
            if head.dtype != y.dtype or self.m5_shift != 1:
                raise ValueError(f"cumsum call {k} differs from retained state")
            # Window advanced by exactly one candle: drop the retained first input.
            state = _seeded_cumsum(head.hx[:1], head.state, y.dtype)[0]
            carry = min(len(head.hx) - 1, len(x))
            if not np.array_equal(x[CS_ARTIFACT:carry], head.hx[1 + CS_ARTIFACT:1 + carry]):
                raise ValueError(f"cumsum call {k} could not be aligned to retained state")
            x_fix = x.copy()
            x_fix[:carry] = head.hx[1:1 + carry]
            corrected = _seeded_cumsum(x_fix, state, y.dtype)
        self.cs_heads_out.append(CumsumHead(y.dtype, state, x_fix[:_ewm.HEAD].copy()))
        return corrected

    def finish(self):
        super().finish()
        if self.mode == "step" and self.ck != len(self.cs_heads_in):
            raise ValueError("cumsum call sequence shorter than the retained state")
        if self.mode == "bootstrap" and self.ck != len(self.cs_record_in):
            raise ValueError("cumsum call sequence shorter than the warmup record")

    def on_mean(self, ewm, result):
        if not isinstance(result, pd.Series):
            raise ValueError("GBPUSD V11.1 EWM tracker supports Series only")
        if ewm.adjust or ewm.times is not None:
            raise ValueError("GBPUSD V11.1 EWM tracker requires adjust=False without times")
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


class WindowEvaluator:
    """Exec the absolute-gate variant once; evaluate the frozen rules on a window."""

    def __init__(self, source: str):
        if not matches_pinned_source(source):
            raise ValueError("GBPUSD V11.1 native runtime requires the exact pinned DB source")
        digest = source_digest(source)
        if digest not in _CODE_CACHE:
            _CODE_CACHE[digest] = _windowed_code(source)
        code, self.gate_sites = _CODE_CACHE[digest]
        # Same sandbox as the dynamic loader (restricted builtins/imports).
        from app.services.dynamic_strategy_loader import ALLOWED_BUILTINS, _safe_import
        builtins = dict(ALLOWED_BUILTINS)
        builtins["__import__"] = _safe_import
        self._offset = [0]
        self._ns: dict[str, Any] = {"__builtins__": builtins, "__name__": "dynamic_strategy",
                                    "pd": pd, "pandas": pd, "np": np, "numpy": np, "math": math,
                                    OFFSET_NAME: self._offset}
        exec(code, self._ns, self._ns)
        # Module-level ``import numpy as np`` rebinds the real module; route only
        # this namespace's np.cumsum through the (inert outside evaluate) tracker.
        proxy = _numpy_proxy()
        for key in ("np", "numpy"):
            if self._ns.get(key) is np:
                self._ns[key] = proxy
        self._strategy = self._ns["Strategy"]
        self._memo: dict | None = None
        for name in MEMO_FUNCTIONS:
            self._ns[name] = self._memoized(name, self._ns[name])

    def _memoized(self, name: str, function):
        """Per-evaluation cache of a candle-only feature bank (one DataFrame argument).

        V11.1 layers recompute these on identical candles (up to 11 times per
        evaluation).  The key is the full frame content; the first call is
        checked not to mutate its input (else ValueError -> cold fallback), and
        every caller receives a deep copy so caller-side mutation cannot leak.
        Outside ``evaluate()`` the original function runs.
        """
        def wrapper(*args, **kwargs):
            memo = self._memo
            if memo is None or kwargs or len(args) != 1 or not isinstance(args[0], pd.DataFrame):
                return function(*args, **kwargs)
            frame = args[0]
            key = (name, frame_digest(frame))
            if key not in memo:
                memo[key] = function(frame)
                if frame_digest(frame) != key[1]:
                    raise ValueError(f"V11.1 feature bank {name} mutated its input; memo unsafe")
            return copy.deepcopy(memo[key])
        wrapper.__name__ = name
        return wrapper

    def evaluate(self, frame: pd.DataFrame, absolute_start: int, params: Mapping[str, Any],
                 tracker: EWMTracker | None = None) -> pd.DataFrame:
        # Row j passes a gate ``>= K`` iff absolute_start + j >= K.
        self._offset[0] = int(absolute_start)
        self._memo = {}
        token = _ewm._EWM_TRACKER.set(tracker)
        cumsum_token = _CUMSUM_TRACKER.set(tracker)
        strftime_token = _ewm._STRFTIME_MEMO.set({})
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                out = self._strategy(frame, **dict(params)).generate()
            if tracker is not None:
                tracker.finish()
            return out
        finally:
            _ewm._STRFTIME_MEMO.reset(strftime_token)
            _CUMSUM_TRACKER.reset(cumsum_token)
            _ewm._EWM_TRACKER.reset(token)
            self._offset[0] = 0
            self._memo = None


def _utc(value) -> pd.Timestamp:
    t = pd.Timestamp(value)
    if pd.isna(t):
        raise ValueError("Missing candle time")
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def canonical_bar(bar: Mapping[str, Any]) -> tuple[int, tuple[float, ...]]:
    t = _utc(bar.get("Date", bar.get("timestamp", bar.get("candle_time"))))
    if t.value % (300 * 10**9):
        raise ValueError("GBPUSD V11.1 requires M5-aligned candles")
    values = tuple(float(bar[k] if k in bar else bar[k.lower()]) for k in CANDLE_COLUMNS)
    if not all(math.isfinite(x) for x in values):
        raise ValueError("Nonfinite OHLCV")
    o, h, l, c, _ = values  # noqa: E741
    if h < max(o, c, l) or l > min(o, c):
        raise ValueError("Invalid OHLC")
    return int(t.value), values


output_record = _ewm.output_record
same_output = _ewm.same_output
_pack, _unpack = _ewm._pack, _ewm._unpack


def frame_from(times: np.ndarray, values: np.ndarray) -> pd.DataFrame:
    df = pd.DataFrame(values, columns=list(CANDLE_COLUMNS))
    df.insert(0, "Date", pd.to_datetime(times, utc=True))
    return df


def _decision_row(out: pd.DataFrame, frame_rows: int, decision_ns: int) -> dict[str, Any]:
    if len(out) != frame_rows:
        raise ValueError("V11.1 evaluation dropped candles")
    row = out.iloc[-1]
    if _utc(row["Date"]).value != int(decision_ns):
        raise ValueError("V11.1 evaluation row/candle misalignment")
    return output_record(row)


class GBPUSDV111NativeState:
    """Bounded retained state: candle window, absolute candle count, exact EWM heads."""

    def __init__(self, window_bars: int):
        if int(window_bars) < MIN_WINDOW_BARS:
            raise ValueError("Window too short for V11.1 daily/weekly lookbacks")
        self.window_bars = int(window_bars)
        self.times = np.empty(0, dtype=np.int64)
        self.values = np.empty((0, len(CANDLE_COLUMNS)), dtype=float)
        self.count = 0  # absolute closed candles seen since the warmup start
        self.heads: list = []
        self.cs_heads: list[CumsumHead] = []
        self.last_output: dict[str, Any] | None = None

    @property
    def absolute_start(self) -> int:
        return self.count - len(self.times)

    def appended(self, t_ns: int, values: tuple[float, ...]) -> "GBPUSDV111NativeState":
        if len(self.times) != self.window_bars:
            raise ValueError("GBPUSD V11.1 window must be full before advancing")
        nxt = GBPUSDV111NativeState(self.window_bars)
        nxt.times = np.append(self.times, np.int64(t_ns))[-self.window_bars:]
        nxt.values = np.vstack([self.values, np.asarray(values, float)])[-self.window_bars:]
        nxt.count = self.count + 1
        nxt.heads = self.heads
        nxt.cs_heads = self.cs_heads
        return nxt

    def frame(self) -> pd.DataFrame:
        return frame_from(self.times, self.values)

    def to_json(self) -> dict[str, Any]:
        return {"window_bars": self.window_bars, "count": int(self.count), "bars": int(len(self.times)),
                "first_ns": int(self.times[0]), "last_ns": int(self.times[-1]),
                "window": _pack(self.times, self.values),
                "ewm_heads": base64.b64encode(zlib.compress(json.dumps(
                    [h.to_json() for h in self.heads], separators=(",", ":")).encode(), 6)).decode("ascii"),
                "ewm_head_count": len(self.heads),
                "cumsum_heads": [h.to_json() for h in self.cs_heads],
                "last_output": self.last_output}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "GBPUSDV111NativeState":
        state = cls(int(data["window_bars"]))
        bars = int(data["bars"])
        state.times, state.values = _unpack(str(data["window"]), bars)
        state.count = int(data["count"])
        state.heads = [_ewm.EWMHead.from_json(h) for h in json.loads(zlib.decompress(
            base64.b64decode(str(data["ewm_heads"]).encode("ascii"))))]
        state.cs_heads = [CumsumHead.from_json(h) for h in data["cumsum_heads"]]
        if not state.cs_heads:
            raise ValueError("Checkpoint cumsum state missing")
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


def build_native_class(base: type, source: str) -> type:
    """Native lifecycle around the *unchanged* DB V11.1 class (generate() inherited)."""
    if not matches_pinned_source(source):
        raise ValueError("GBPUSD V11.1 native runtime requires the exact pinned DB source")
    from app.services.live.universal_incremental import make_incremental_strategy_class
    pinned_source = str(source).strip()

    class GBPUSDV111NativeIncremental(base):
        VERSION = globals()["VERSION"]
        LIVE_INCREMENTAL_STATE_SCHEMA_VERSION = 1
        LIVE_INCREMENTAL_CAPITAL_INDEPENDENT = True
        # Real broker sessions (daily break, weekends) are part of history; the
        # runner accepts a gap only when no stored candle was skipped.
        LIVE_INCREMENTAL_GAP_TOLERANT = True
        NATIVE_INCREMENTAL_RELEASE_ELIGIBLE = True
        NATIVE_REPORT_SCHEMA = REPORT_SCHEMA
        LIVE_HISTORY_BARS = WARMUP_BARS
        REQUIRED_HISTORY_BARS = WARMUP_BARS
        WINDOW_BARS = DEFAULT_WINDOW_BARS
        ENGINE_MODE = "FROZEN_V111_ABSOLUTE_GATE_WINDOW_EXACT_EWM_STATE"

        def __init__(self, df, **kwargs):
            public = {k: v for k, v in kwargs.items() if k not in PRIVATE_KWARGS}
            super().__init__(df, **public)
            self._native_params = public
            self._window_bars = int(kwargs.get("v111_window_bars", self.WINDOW_BARS))
            self._native: GBPUSDV111NativeState | None = None
            self._evaluator: WindowEvaluator | None = None
            self.native_timings: dict[str, float] = {}

        def _eval(self) -> WindowEvaluator:
            if self._evaluator is None:
                self._evaluator = WindowEvaluator(pinned_source)
            return self._evaluator

        def _emit(self, state: GBPUSDV111NativeState, record: dict[str, Any]) -> dict[str, Any]:
            bar = dict(zip(CANDLE_COLUMNS, map(float, state.values[-1])))
            return {"Date": pd.Timestamp(int(state.times[-1]), tz="UTC"), **bar, **record}

        def _params_identity(self):
            return json.loads(json.dumps({**self._native_params, "_window_bars": self._window_bars},
                                         sort_keys=True, default=str))

        # --------------------------------------------------------- lifecycle
        def initialize(self, history, context):
            self._native = None
            if len(history) != WARMUP_BARS:
                raise ValueError(f"GBPUSD V11.1 native warmup requires exactly {WARMUP_BARS} closed M5 candles")
            records = history.to_dict("records")
            times = np.empty(len(records), dtype=np.int64)
            values = np.empty((len(records), len(CANDLE_COLUMNS)), dtype=float)
            for i, record in enumerate(records):
                times[i], values[i] = canonical_bar(record)
            del records
            if np.any(np.diff(times) <= 0):
                raise ValueError("Warmup candles must be sorted and unique")
            W = self._window_bars
            if W >= WARMUP_BARS:
                raise ValueError("Window must be shorter than the 160K warmup")
            started = time.perf_counter()
            # 1) Record pass over the complete warmup: exact EWM traces.
            full = frame_from(times, values)
            recorder = EWMTracker("record", frame_rows=len(full), keep_tail=W + 4096)
            full_out = self._eval().evaluate(full, 0, self._native_params, recorder)
            full_decision = _decision_row(full_out, len(full), times[-1])
            del full, full_out
            # 2) Bootstrap the bounded window; every corrected EWM is verified
            #    bit-for-bit against the full warmup pass.
            state = GBPUSDV111NativeState(W)
            state.times, state.values, state.count = times[-W:].copy(), values[-W:].copy(), len(times)
            frame = state.frame()
            boot = EWMTracker("bootstrap", frame_rows=len(frame), record=recorder.record_out,
                              cs_record=recorder.cs_record_out)
            del recorder
            decision = _decision_row(self._eval().evaluate(frame, state.absolute_start, self._native_params, boot),
                                     len(frame), times[-1])
            if not same_output(decision, full_decision):
                raise ValueError(f"GBPUSD V11.1 window bootstrap mismatch: {decision} != {full_decision}")
            generated = (context or {}).get("generated")
            if generated is not None:
                expected = output_record(generated.iloc[-1])
                if _utc(generated.iloc[-1]["Date"]).value != int(times[-1]) or not same_output(decision, expected):
                    raise ValueError(f"GBPUSD V11.1 warmup parity mismatch: {decision} != {expected}")
            state.heads = boot.heads_out
            state.cs_heads = boot.cs_heads_out
            state.last_output = decision
            self._native = state
            self.native_timings["initialize_seconds"] = time.perf_counter() - started
            return True

        def on_closed_bar(self, bar):
            state = self._native
            if state is None:
                raise ValueError("GBPUSD V11.1 native state requires initialize/restore")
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
            started = time.perf_counter()
            try:
                nxt = state.appended(t_ns, values)
                frame = nxt.frame()
                tracker = EWMTracker("step", frame_rows=len(frame), heads=state.heads, m5_shift=1,
                                     cs_heads=state.cs_heads)
                decision = _decision_row(self._eval().evaluate(frame, nxt.absolute_start, self._native_params, tracker),
                                         len(frame), t_ns)
                nxt.heads = tracker.heads_out
                nxt.cs_heads = tracker.cs_heads_out
            except Exception:
                self._native = None  # never reuse a possibly inconsistent state
                raise
            nxt.last_output = decision
            self._native = nxt
            self.native_timings["last_bar_seconds"] = time.perf_counter() - started
            return self._emit(nxt, dict(decision))

        def snapshot(self):
            if self._native is None:
                raise ValueError("Cannot snapshot uninitialized GBPUSD V11.1 state")
            payload = {"schema": self.LIVE_INCREMENTAL_STATE_SCHEMA_VERSION, "version": self.VERSION,
                       "source_sha256": SOURCE_SHA256, "params": self._params_identity(),
                       "state": self._native.to_json()}
            payload["checksum"] = _checksum(payload)
            return payload

        def restore(self, snapshot, context):
            self._native = None
            payload = {k: v for k, v in dict(snapshot).items() if k != "checksum"}
            if snapshot.get("checksum") != _checksum(payload):
                raise ValueError("GBPUSD V11.1 checkpoint checksum mismatch")
            if (payload.get("schema") != self.LIVE_INCREMENTAL_STATE_SCHEMA_VERSION
                    or payload.get("version") != self.VERSION
                    or payload.get("source_sha256") != SOURCE_SHA256):
                raise ValueError("Incompatible GBPUSD V11.1 checkpoint")
            if payload.get("params") != self._params_identity():
                raise ValueError("GBPUSD V11.1 checkpoint parameters differ")
            state = GBPUSDV111NativeState.from_json(payload["state"])
            if state.count < WARMUP_BARS or state.last_output is None or state.window_bars != self._window_bars:
                raise ValueError("Incomplete GBPUSD V11.1 checkpoint")
            self._native = state
            return True

    GBPUSDV111NativeIncremental.__name__ = base.__name__ + "_V111Native"
    GBPUSDV111NativeIncremental.__qualname__ = GBPUSDV111NativeIncremental.__name__
    return make_incremental_strategy_class(GBPUSDV111NativeIncremental)

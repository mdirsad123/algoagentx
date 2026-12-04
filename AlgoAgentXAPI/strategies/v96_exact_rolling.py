"""Bit-exact streaming replicas of the pandas online kernels used by V9.6.

pandas' ``Series.rolling(n).mean()`` is an online add/remove accumulator with
Kahan compensation, and ``Series.ewm(..., adjust=False).mean()`` uses a
normalised weighted update.  Their last-bit results depend on the order of
operations, so a naive ``sum(window) / n`` or ``ema += a * (x - ema)`` differs
from the batch reference in the final ULPs.  Several V9.x thresholds were
fitted to in-sample feature values, so last-bit differences can flip decisions
at exact ties.  These classes reproduce the pandas kernels operation-for-
operation (IEEE-754 doubles in both CPython and the Cython kernels) so that an
incremental step yields exactly the value the batch calculation would produce.

Each class exposes ``self_check`` helpers used at warmup: the replica is primed
over the same history and compared bit-for-bit with the installed pandas.  Any
difference fails closed instead of silently drifting (e.g. a future pandas
kernel change).
"""
from __future__ import annotations

import math
from collections import deque
from fractions import Fraction
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd


class PandasRollingMean:
    """Replica of pandas ``roll_mean`` for a fixed trailing window.

    Equivalent to ``pd.Series(values).rolling(window, min_periods=minp).mean()``
    evaluated over the full stream from its first element.
    """

    __slots__ = ("window", "minp", "buf", "nobs", "sum_x", "neg_ct", "comp_add",
                 "comp_remove", "same_count", "prev_value", "started")

    def __init__(self, window: int, min_periods: int | None = None):
        self.window = int(window)
        self.minp = int(self.window if min_periods is None else min_periods)
        if self.window < 1 or self.minp < 0:
            raise ValueError("ROLLING_MEAN_INVALID_CONFIGURATION")
        self.buf: deque[float] = deque()
        self.nobs = 0
        self.sum_x = 0.0
        self.neg_ct = 0
        self.comp_add = 0.0
        self.comp_remove = 0.0
        self.same_count = 0
        self.prev_value = float("nan")
        self.started = False

    def _add(self, val: float) -> None:
        if val == val:
            self.nobs += 1
            y = val - self.comp_add
            t = self.sum_x + y
            self.comp_add = t - self.sum_x - y
            self.sum_x = t
            if math.copysign(1.0, val) < 0:
                self.neg_ct += 1
            if val == self.prev_value:
                self.same_count += 1
            else:
                self.same_count = 1
            self.prev_value = val

    def _remove(self, val: float) -> None:
        if val == val:
            self.nobs -= 1
            y = -val - self.comp_remove
            t = self.sum_x + y
            self.comp_remove = t - self.sum_x - y
            self.sum_x = t
            if math.copysign(1.0, val) < 0:
                self.neg_ct -= 1

    def _value(self) -> float:
        nobs = self.nobs
        if nobs >= self.minp and nobs > 0:
            result = self.sum_x / float(nobs)
            if self.same_count >= nobs:
                result = self.prev_value
            elif self.neg_ct == 0 and result < 0:
                result = 0.0
            elif self.neg_ct == nobs and result > 0:
                result = 0.0
            return result
        return float("nan")

    def update(self, value: float) -> float:
        value = float(value)
        if not self.started:
            # pandas initialises prev_value with values[0]
            self.prev_value = value
            self.same_count = 0
            self.started = True
        if len(self.buf) == self.window:
            self._remove(self.buf.popleft())
        self.buf.append(value)
        self._add(value)
        return self._value()

    def state(self) -> dict[str, Any]:
        return {"window": self.window, "minp": self.minp, "buf": [_enc(x) for x in self.buf],
                "nobs": self.nobs, "sum_x": _enc(self.sum_x), "neg_ct": self.neg_ct,
                "comp_add": _enc(self.comp_add), "comp_remove": _enc(self.comp_remove),
                "same_count": self.same_count, "prev_value": _enc(self.prev_value),
                "started": self.started}

    @classmethod
    def from_state(cls, s: Mapping[str, Any]) -> "PandasRollingMean":
        obj = cls(int(s["window"]), int(s["minp"]))
        obj.buf = deque(_dec(x) for x in s["buf"])
        obj.nobs = int(s["nobs"]); obj.sum_x = _dec(s["sum_x"]); obj.neg_ct = int(s["neg_ct"])
        obj.comp_add = _dec(s["comp_add"]); obj.comp_remove = _dec(s["comp_remove"])
        obj.same_count = int(s["same_count"]); obj.prev_value = _dec(s["prev_value"])
        obj.started = bool(s["started"])
        if len(obj.buf) > obj.window:
            raise ValueError("ROLLING_MEAN_STATE_INVALID")
        return obj


class PandasEwmMean:
    """Replica of pandas ``ewm(alpha=..|span=.., adjust=False).mean()``.

    Supports ``ignore_na=False`` (the pandas default) and ``min_periods``.
    """

    __slots__ = ("alpha", "minp", "weighted", "old_wt", "nobs", "started")

    def __init__(self, *, alpha: float | None = None, span: float | None = None, min_periods: int = 0):
        if (alpha is None) == (span is None):
            raise ValueError("EWM_REQUIRES_ALPHA_XOR_SPAN")
        if span is not None:
            com = (float(span) - 1.0) / 2.0
            alpha = 1.0 / (1.0 + com)
        else:
            # pandas converts alpha to com and back: com = 1/alpha - 1; alpha = 1/(1+com)
            com = 1.0 / float(alpha) - 1.0
            alpha = 1.0 / (1.0 + com)
        self.alpha = float(alpha)
        self.minp = max(int(min_periods), 1)
        self.weighted = float("nan")
        self.old_wt = 1.0
        self.nobs = 0
        self.started = False

    def update(self, value: float) -> float:
        cur = float(value)
        is_obs = cur == cur
        if not self.started:
            self.started = True
            self.weighted = cur
            self.nobs = int(is_obs)
            self.old_wt = 1.0
        else:
            self.nobs += int(is_obs)
            w = self.weighted
            if w == w:
                # ignore_na=False: decay on every row (observation or not)
                self.old_wt *= (1.0 - self.alpha)
                if is_obs:
                    if w != cur:
                        if _ewm_kernel_uses_fma():
                            w = _fma(self.old_wt, w, self.alpha * cur)
                        else:
                            w = self.old_wt * w + self.alpha * cur
                        w /= (self.old_wt + self.alpha)
                    self.old_wt = 1.0
                self.weighted = w
            elif is_obs:
                self.weighted = cur
        return self.weighted if self.nobs >= self.minp else float("nan")

    def state(self) -> dict[str, Any]:
        return {"alpha": _enc(self.alpha), "minp": self.minp, "weighted": _enc(self.weighted),
                "old_wt": _enc(self.old_wt), "nobs": self.nobs, "started": self.started}

    @classmethod
    def from_state(cls, s: Mapping[str, Any]) -> "PandasEwmMean":
        obj = cls(alpha=0.5)
        obj.alpha = _dec(s["alpha"]); obj.minp = int(s["minp"]); obj.weighted = _dec(s["weighted"])
        obj.old_wt = _dec(s["old_wt"]); obj.nobs = int(s["nobs"]); obj.started = bool(s["started"])
        return obj


def _fma(a: float, b: float, c: float) -> float:
    """Correctly rounded a*b + c (one rounding), like a hardware fused multiply-add."""
    if not (math.isfinite(a) and math.isfinite(b) and math.isfinite(c)):
        return a * b + c
    return float(Fraction(a) * Fraction(b) + Fraction(c))


_EWM_FMA: bool | None = None


def _ewm_kernel_uses_fma() -> bool:
    """Whether the installed pandas Cython ``ewm`` kernel contracts its update to an FMA.

    pandas wheels built for aarch64 (e.g. Oracle Ampere hosts) compile
    ``old_wt * weighted + new_wt * cur`` as ``fma(old_wt, weighted, new_wt * cur)``;
    x86-64 wheels round the product and the sum separately.  The two differ in
    the last bit, so the replica probes the installed kernel once and follows it.
    If neither formulation matches, the plain one is kept and the callers'
    bit-for-bit self-checks still fail closed.
    """
    global _EWM_FMA
    if _EWM_FMA is None:
        seed, values = 12345, []
        for _ in range(512):
            seed = (seed * 1103515245 + 12345) % 2147483648
            values.append(1.0 + 9.0 * seed / 2147483648.0)
        alpha = 1.0 / (1.0 + (1.0 - 1.0 / 14.0) / (1.0 / 14.0))
        ref = pd.Series(values, dtype=float).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(dtype=float)

        def replay(fused: bool) -> bool:
            w, out = values[0], [values[0]]
            for cur in values[1:]:
                old_wt = 1.0 * (1.0 - alpha)
                if w != cur:
                    w = _fma(old_wt, w, alpha * cur) if fused else old_wt * w + alpha * cur
                    w /= (old_wt + alpha)
                out.append(w)
            return bool(np.array_equal(np.asarray(out, dtype=float), ref))

        _EWM_FMA = (not replay(False)) and replay(True)
    return _EWM_FMA


def _enc(x: float):
    """JSON-safe exact float encoding (hex keeps every bit, incl. nan/inf)."""
    return float(x).hex()


def _dec(x) -> float:
    if isinstance(x, str):
        return float.fromhex(x)
    return float(x)


def same_bits(a: Iterable[float], b: Iterable[float]) -> bool:
    a = np.asarray(list(a) if not isinstance(a, np.ndarray) else a, dtype=float)
    b = np.asarray(list(b) if not isinstance(b, np.ndarray) else b, dtype=float)
    if a.shape != b.shape:
        return False
    return bool(np.all((a == b) | (np.isnan(a) & np.isnan(b))))


def self_check_rolling_mean(values: np.ndarray, window: int, min_periods: int | None = None) -> PandasRollingMean:
    """Prime a replica over ``values`` and fail closed unless it matches pandas bit-for-bit."""
    rep = PandasRollingMean(window, min_periods)
    out = np.fromiter((rep.update(v) for v in values), dtype=float, count=len(values))
    ref = pd.Series(values, dtype=float).rolling(window, min_periods=rep.minp).mean().to_numpy(dtype=float)
    if not same_bits(out, ref):
        raise RuntimeError("V96_EXACT_ROLLING_MEAN_DIVERGES_FROM_INSTALLED_PANDAS")
    return rep


def self_check_ewm(values: np.ndarray, *, alpha: float | None = None, span: float | None = None,
                   min_periods: int = 0) -> PandasEwmMean:
    rep = PandasEwmMean(alpha=alpha, span=span, min_periods=min_periods)
    out = np.fromiter((rep.update(v) for v in values), dtype=float, count=len(values))
    kw = {"alpha": alpha} if alpha is not None else {"span": span}
    ref = pd.Series(values, dtype=float).ewm(adjust=False, min_periods=min_periods, **kw).mean().to_numpy(dtype=float)
    if not same_bits(out, ref):
        raise RuntimeError("V96_EXACT_EWM_DIVERGES_FROM_INSTALLED_PANDAS")
    return rep


__all__ = ["PandasRollingMean", "PandasEwmMean", "self_check_rolling_mean", "self_check_ewm", "same_bits"]

"""GBPUSD M5 V11.1 pinned native runtime: registry, gate rewrite, exact state continuation.

The full 160K-candle parity proof is app/tools/run_gbpusd_v111_extended_parity.py
(it needs the market-data CSV); these tests pin the mechanics it relies on.
"""
from __future__ import annotations

import ast
from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.services.live import execution_policy as policy
from app.services.live.execution_policy import (
    FULL_HISTORY, RETAINED_INCREMENTAL, select_execution_mode,
)
from strategies import gbpusd_v111_native_runtime as rt
from strategies import nas100_v424_native_runtime as nas


# --------------------------------------------------------------- registry
def test_gbpusd_family_is_registered_mode_scoped():
    p = policy.NATIVE_APPROVAL_POLICIES[policy.GBPUSD_V111_REPORT_SCHEMA]
    assert p.mode_scoped is True
    assert "warmup_160000_passed" in p.required_gates
    assert "signal_parity_zero_mismatches" in p.required_gates
    assert rt.REPORT_SCHEMA == policy.GBPUSD_V111_REPORT_SCHEMA


def _approved(source: str, **override):
    digest = sha256(source.strip().encode()).hexdigest()
    report = {"schema": rt.REPORT_SCHEMA, "passed": True, "approval_eligible": True,
              "approval_status": "APPROVED", "approved_at": "2026-12-16T00:00:00+00:00",
              "source_sha256": digest, "market_data_source": {"data_sha256": "b" * 64},
              "gates": {g: True for g in policy.GBPUSD_V111_REQUIRED_GATES},
              "windows": 5, "tested_bars": 720, "mismatch_count": 0, "approved_modes": ["DEMO", "PAPER"]}
    report.update(override)
    return {"source_code": source, "live_incremental_approved_source_sha256": digest,
            "live_incremental_enabled": True, "live_incremental_parity_verified": True,
            "live_incremental_extended_parity_verified": True,
            "live_incremental_extended_parity_report": report}


class _Native:
    NATIVE_REPORT_SCHEMA = rt.REPORT_SCHEMA
    LIVE_INCREMENTAL_VERSION = 1

    def start_live_incremental(self, generated):
        return True

    def on_closed_candle(self, candle):
        return None


def _decide(params, mode="DEMO"):
    settings = SimpleNamespace(live_incremental_enabled=True, live_incremental_no_live_full_history=False,
                               live_incremental_require_adapter_instruments="XAUUSD,NAS100")
    return select_execution_mode(settings=settings, strategy_class=_Native, params=params, mode=mode,
                                 instrument="GBPUSD.X", execute=True)


def test_approved_source_selects_native_in_demo_only():
    params = _approved("class Strategy: pass")
    assert _decide(params).mode == RETAINED_INCREMENTAL
    live = _decide(params, mode="LIVE")
    assert live.mode == FULL_HISTORY and live.reason == "native_mode_not_approved"


@pytest.mark.parametrize("override", [{"mismatch_count": 1}, {"approval_status": "NOT_APPROVED"},
                                      {"gates": {"warmup_160000_passed": True}}, {"windows": 3}])
def test_incomplete_report_falls_back_to_full_history(override):
    assert _decide(_approved("class Strategy: pass", **override)).mode == FULL_HISTORY


def test_edited_source_never_inherits_approval():
    params = _approved("class Strategy: pass")
    params["source_code"] = "class Strategy:\n    X = 1\n"
    assert _decide(params).reason == "source_sha_differs_from_approved"


def test_pinned_runtime_matches_only_the_exact_source(monkeypatch):
    from dataclasses import replace
    from app.services.live import pinned_native_runtimes as registry
    from app.services.live.pinned_native_runtimes import pinned_runtime_for_source
    source = "class Strategy:\n    pass\n"
    assert pinned_runtime_for_source(source) is None
    assert registry.GBPUSD_V111_SOURCE_SHA256 == rt.SOURCE_SHA256
    digest = sha256(source.strip().encode()).hexdigest()
    monkeypatch.setattr(registry, "_RUNTIMES", tuple(
        replace(r, source_sha256=digest) if r.runtime_id == "gbpusd_v111_native_v1" else r for r in registry._RUNTIMES))
    runtime = pinned_runtime_for_source(source)
    assert runtime is not None and runtime.runtime_id == "gbpusd_v111_native_v1"
    assert runtime.report_schema == rt.REPORT_SCHEMA
    assert pinned_runtime_for_source(source + "# edit\n") is None


# ------------------------------------------------------------- gate rewrite
GATE_SNIPPET = """
class Base:
    LIVE_HISTORY_BARS = 80000
    MIN_HISTORY_ROWS = 80000
    def gate(self, n):
        return [j >= 80000 for j in range(n)], n < 80000, n < self.MIN_HISTORY_ROWS, self.LIVE_HISTORY_BARS
"""


def test_absolute_gate_rewrite_uses_absolute_candle_count():
    rewriter = rt._AbsoluteWarmupGate()
    tree = ast.fix_missing_locations(rewriter.visit(ast.parse(GATE_SNIPPET)))
    assert rewriter.sites == {"constant": 2, "attribute": 2, "class_constant_kept": 2}
    offset = [0]
    ns = {rt.OFFSET_NAME: offset}
    exec(compile(tree, "<gate>", "exec"), ns, ns)
    base = ns["Base"]
    assert base.LIVE_HISTORY_BARS == 80000  # declarations unchanged
    offset[0] = 79_998  # window row j is absolute candle 79,998 + j
    passed, short, short_attr, live_bars = base().gate(4)
    assert passed == [False, False, True, True]
    assert short is False and short_attr is False
    assert live_bars == 80000 - 79_998


def test_warmup_default_arguments_are_rejected():
    with pytest.raises(ValueError):
        rt._AbsoluteWarmupGate().visit(ast.parse("def f(n, warmup=80000):\n    return n >= warmup\n"))


# ------------------------------------------------------- exact continuation
def _cumsum_run(tracker, x):
    token = rt._CUMSUM_TRACKER.set(tracker)
    try:
        return rt._tracked_cumsum(x)
    finally:
        rt._CUMSUM_TRACKER.reset(token)


@pytest.mark.parametrize("kind", ["float", "bool"])
def test_seeded_cumsum_is_bit_identical_to_full_history(kind):
    rng = np.random.default_rng(7)
    full = rng.random(6_000) * 1e3 * np.pi if kind == "float" else rng.random(6_000) > 0.97
    n0, W = 5_000, 1_200
    rec = rt.EWMTracker("record", frame_rows=n0, keep_tail=W + 64)
    _cumsum_run(rec, full[:n0])
    window = full[n0 - W:n0].copy()
    window[0] = window[0] * 0 if kind == "float" else False  # window-start artifact
    boot = rt.EWMTracker("bootstrap", frame_rows=W, cs_record=rec.cs_record_out)
    out = _cumsum_run(boot, window)
    assert np.array_equal(out, np.cumsum(full[:n0])[n0 - W:])
    heads = [rt.CumsumHead.from_json(h.to_json()) for h in boot.cs_heads_out]  # checkpoint round trip
    for end in range(n0 + 1, n0 + 40):
        window = full[end - W:end].copy()
        window[0] = window[0] * 0 if kind == "float" else False
        step = rt.EWMTracker("step", frame_rows=W, cs_heads=heads)
        out = _cumsum_run(step, window)
        step.finish()
        assert np.array_equal(out, np.cumsum(full[:end])[end - W:])
        heads = step.cs_heads_out


def _ewm_run(tracker, x, **kw):
    token = nas._EWM_TRACKER.set(tracker)
    try:
        return pd.Series(x).ewm(adjust=False, **kw).mean().to_numpy()
    finally:
        nas._EWM_TRACKER.reset(token)


def test_ewm_continuation_supports_min_periods():
    rng = np.random.default_rng(11)
    full = 1.25 + np.cumsum(rng.normal(0, 1e-3, 4_000))
    n0, W = 3_000, 800
    rec = rt.EWMTracker("record", frame_rows=n0, keep_tail=W + 4096)
    _ewm_run(rec, full[:n0], span=50, min_periods=50)
    boot = rt.EWMTracker("bootstrap", frame_rows=W, record=rec.record_out)
    out = _ewm_run(boot, full[n0 - W:n0], span=50, min_periods=50)
    reference = pd.Series(full[:n0]).ewm(span=50, adjust=False, min_periods=50).mean().to_numpy()
    assert np.array_equal(out, reference[n0 - W:])
    heads = boot.heads_out
    for end in range(n0 + 1, n0 + 20):
        step = rt.EWMTracker("step", frame_rows=W, heads=heads, m5_shift=1)
        out = _ewm_run(step, full[end - W:end], span=50, min_periods=50)
        ref = pd.Series(full[:end]).ewm(span=50, adjust=False, min_periods=50).mean().to_numpy()
        assert np.array_equal(out, ref[end - W:])
        heads = step.heads_out


def test_cumsum_tracker_is_inert_outside_evaluation():
    x = np.arange(10, dtype=float)
    assert np.array_equal(rt._tracked_cumsum(x), np.cumsum(x))
    proxy = rt._numpy_proxy()
    assert proxy.cumsum is rt._tracked_cumsum and proxy.arange is np.arange


def test_frame_digest_tracks_content():
    df = pd.DataFrame({"Date": pd.date_range("2026-01-05", periods=4, freq="5min", tz="UTC"),
                       "Open": 1.0, "High": 1.1, "Low": 0.9, "Close": 1.0, "Volume": 5.0})
    other = df.copy()
    other.loc[2, "Close"] = 1.05
    assert rt.frame_digest(df) == rt.frame_digest(df.copy())
    assert rt.frame_digest(df) != rt.frame_digest(other)


def test_canonical_bar_rejects_bad_candles():
    good = {"Date": "2026-01-05 10:05:00+00:00", "Open": 1.3, "High": 1.31, "Low": 1.29, "Close": 1.305, "Volume": 10}
    assert rt.canonical_bar(good)[1] == (1.3, 1.31, 1.29, 1.305, 10.0)
    with pytest.raises(ValueError):
        rt.canonical_bar(dict(good, Date="2026-01-05 10:07:00+00:00"))
    with pytest.raises(ValueError):
        rt.canonical_bar(dict(good, High=1.2))

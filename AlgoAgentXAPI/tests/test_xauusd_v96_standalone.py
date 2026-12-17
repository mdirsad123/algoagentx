"""XAUUSD V9.6 standalone single-file strategy: loader, isolation, policy and helper exactness.

The trading-parity proof needs market data and lives in
app/tools/run_xauusd_v96_extended_parity.py; these tests pin what it relies on.
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.services.dynamic_strategy_loader import ALLOWED_BUILTINS, load_dynamic_strategy_class
from app.services.live import execution_policy as policy
from app.services.live.incremental_adapter_registry import select_registered_adapter
from app.services.live.universal_incremental import inspect_incremental_source
from app.tools.run_xauusd_v96_extended_parity import _audit_parent_execution

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "strategies" / "XAUUSD_V9_6.py").read_text(encoding="utf-8")
SHA = sha256(SOURCE.strip().encode()).hexdigest()


@pytest.fixture(scope="module")
def cls():
    return load_dynamic_strategy_class(SOURCE)


@pytest.fixture(scope="module")
def ns(cls):
    return cls.generate.__globals__


def _candles(n, seed=4, start="2024-01-01"):
    rng = np.random.default_rng(seed)
    close = 2000 + np.cumsum(rng.normal(0, 1.2, n))
    open_ = np.r_[close[0], close[:-1]]
    return pd.DataFrame({"Date": pd.date_range(start, periods=n, freq="5min"), "Open": open_,
                         "High": np.maximum(open_, close) + rng.random(n), "Low": np.minimum(open_, close) - rng.random(n),
                         "Close": close, "Volume": rng.integers(1, 900, n).astype(float)})


def test_loads_through_generic_native_lifecycle(cls):
    contract = inspect_incremental_source(SOURCE)
    assert contract["compatible"] and contract["entrypoint"] == "Strategy" and contract["sha256"] == SHA
    assert cls.LIVE_INCREMENTAL_NATIVE is True and cls.LIVE_INCREMENTAL_VERSION == 1 and cls.LIVE_APPROVED is False
    assert all(k.__module__ == "dynamic_strategy" for k in cls.__mro__[1:-1])
    assert policy.approval_policy_for_class(cls).schema == policy.V96_REPORT_SCHEMA


def test_every_global_name_exists_in_the_sandbox():
    import symtable
    top = symtable.symtable(SOURCE, "s", "exec")
    known = set(ALLOWED_BUILTINS) | {"pd", "pandas", "np", "numpy", "math", "__name__"} | {
        x.get_name() for x in top.get_symbols() if x.is_assigned() or x.is_imported() or x.is_namespace()}
    missing = set()

    def walk(table):
        missing.update(x.get_name() for x in table.get_symbols()
                       if x.is_global() and x.is_referenced() and x.get_name() not in known)
        for child in table.get_children():
            walk(child)
    walk(top)
    assert missing == set()


def test_loading_it_never_imports_a_strategy_module():
    code = ("import sys\n"
            "from app.services.dynamic_strategy_loader import load_dynamic_strategy_class\n"
            "load_dynamic_strategy_class(open('strategies/XAUUSD_V9_6.py', encoding='utf-8').read())\n"
            "assert not [m for m in sys.modules if m.startswith('strategies.')]\n")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-1500:]


def test_never_routed_to_a_legacy_gold_adapter():
    from types import SimpleNamespace
    settings = SimpleNamespace(live_incremental_adapter_enabled=True, live_incremental_enabled=True,
                               live_incremental_monitor_only=False, live_incremental_parity_approved=True)
    picked = select_registered_adapter(settings=settings, source_code=SOURCE, mode="DEMO", instrument="XAUUSD.X",
                                       timeframe_seconds=300, required_history_bars=80_000)
    assert picked.strategy_class is None and picked.adapter_id is None


def test_unapproved_source_stays_off_the_native_path(cls):
    params = {"source_code": SOURCE, "live_incremental_enabled": True, "live_incremental_parity_verified": True,
              "live_incremental_extended_parity_verified": True}
    assert policy.native_rejection(cls, params, global_enabled=True) == "source_not_approved"


def test_parent_audit_reads_the_parent_from_the_strategy_source(cls):
    audit = _audit_parent_execution(cls, SOURCE)
    assert audit["available"] and audit["fully_retained"], audit
    assert audit["parent_class"] == "dynamic_strategy.V932WindowedExactParent"
    assert "def on_closed_bar" in audit["method_source_excerpt"]
    assert audit["bounded_window"]["candle_buffer_maxlen"] == 6_000


def test_short_history_holds_and_cannot_start_live(cls):
    frame = _candles(300)
    out = cls(frame).generate()
    assert (out["Position"] == 0).all() and len(out) == 300 and out["strategy_stop_loss"].isna().all()
    with pytest.raises(ValueError, match="REQUIRES_80000_BARS"):
        cls(frame).initialize(frame)


def test_bos_allowlist_is_rejected_not_silently_ignored(cls):
    cls(_candles(10), v95_bos_enabled=False)
    with pytest.raises(ValueError, match="BOS"):
        cls(_candles(10), v95_bos_enabled=True)


@pytest.mark.parametrize("value", [None, True, False, 3, -7, 1e22, -0.0, 0.1 + 0.2, float("-inf"), "", "f1", "a b",
                                   [1, "x", []], {"a": {"b": [1.5, None]}}, pd.Timestamp("2024-01-01 00:05"),
                                   pd.Timestamp("2024-01-01", tz="UTC")])
def test_checkpoint_codec_is_lossless_through_json(ns, value):
    back = ns["_unpack"](json.loads(json.dumps(ns["_pack"](value))))
    assert repr(back) == repr(value)


def test_checkpoint_codec_keeps_na_and_nan_apart(ns):
    assert ns["_unpack"](ns["_pack"](pd.NA)) is pd.NA
    assert math.isnan(ns["_unpack"](ns["_pack"](float("nan"))))


def test_v35_stream_snapshot_round_trip_continues_identically(ns):
    frame = _candles(3000)
    stream = ns["BoundedV35Stream"]()
    stream.warmup(frame.iloc[:2900])
    other = ns["BoundedV35Stream"]().restore(json.loads(json.dumps(stream.snapshot(), allow_nan=False)))
    reference = ns["BoundedV35Stream"]().warmup(frame)
    for k in range(2900, 3000):
        row = frame.iloc[k].to_dict()
        a, b = stream.advance(row), other.advance(row)
        assert str(a) == str(b)
        assert a["Position"] == int(reference["Position"].iloc[k])
    # "df" is left out: pandas fills empty cells of new rows with nan or NA depending on
    # the frame's block layout (same in the original engine); both mean "no value".
    left, right = stream.snapshot(), other.snapshot()
    assert {k: v for k, v in left.items() if k != "df"} == {k: v for k, v in right.items() if k != "df"}

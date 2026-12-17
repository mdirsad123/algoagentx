"""NAS100 V4.24 standalone single-file strategy: loader, isolation, policy and checkpoint mechanics.

The trading-parity proof needs the market-data CSV and the original DB source and
lives in app/tools/run_nas100_v424_extended_parity.py; these tests pin what it relies on.
"""
from __future__ import annotations

import json
import subprocess
import sys
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.services.dynamic_strategy_loader import ALLOWED_BUILTINS, load_dynamic_strategy_class
from app.services.live import execution_policy as policy
from app.services.live.execution_policy import FULL_HISTORY, RETAINED_INCREMENTAL, select_execution_mode
from app.services.live.pinned_native_runtimes import pinned_runtime_for_source
from app.services.live.universal_incremental import inspect_incremental_source

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "strategies" / "NAS100_V4_24.py").read_text(encoding="utf-8")
SHA = sha256(SOURCE.strip().encode()).hexdigest()


@pytest.fixture(scope="module")
def cls():
    return load_dynamic_strategy_class(SOURCE)


def test_loads_through_generic_bridge_not_a_pinned_runtime(cls):
    contract = inspect_incremental_source(SOURCE)
    assert contract["compatible"] and contract["entrypoint"] == "Strategy" and contract["sha256"] == SHA
    assert pinned_runtime_for_source(SOURCE) is None
    assert cls.__name__ == "Strategy_NativeIncremental" and cls.LIVE_INCREMENTAL_NATIVE is True
    assert all(k.__module__ == "dynamic_strategy" for k in cls.__mro__[1:-1])
    assert cls.LIVE_APPROVED is False
    assert (cls.REQUIRED_HISTORY_BARS, cls.LIVE_HISTORY_BARS, cls.WINDOW_BARS) == (80_000, 80_000, 6_000)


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


def test_loading_it_never_imports_a_strategy_runtime_or_patches_pandas():
    code = (
        "import sys\n"
        "from pandas.core.window.ewm import ExponentialMovingWindow as E\n"
        "from pandas.core.arrays.datetimes import DatetimeArray as D\n"
        "before = (E.mean, D.strftime)\n"
        "from app.services.dynamic_strategy_loader import load_dynamic_strategy_class\n"
        "load_dynamic_strategy_class(open('strategies/NAS100_V4_24.py', encoding='utf-8').read())\n"
        "assert (E.mean, D.strftime) == before\n"
        "assert not [m for m in sys.modules if m.startswith('strategies.')], 'strategy module imported'\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-1500:]


# ------------------------------------------------------------------ approval policy
def _approved(**override):
    report = {"schema": policy.NAS100_V424_STANDALONE_REPORT_SCHEMA, "passed": True, "approval_eligible": True,
              "approval_status": "APPROVED", "approved_at": "2026-12-17T00:00:00+00:00", "source_sha256": SHA,
              "market_data_source": {"data_sha256": "f" * 64}, "windows": 4, "tested_bars": 480, "mismatch_count": 0,
              "gates": {g: True for g in policy.NAS100_V424_STANDALONE_REQUIRED_GATES}, "approved_modes": ["DEMO", "PAPER"]}
    report.update(override)
    return {"source_code": SOURCE, "live_incremental_approved_source_sha256": SHA, "live_incremental_enabled": True,
            "live_incremental_parity_verified": True, "live_incremental_extended_parity_verified": True,
            "live_incremental_extended_parity_report": report}


def _decide(cls, params, mode="DEMO"):
    settings = SimpleNamespace(live_incremental_enabled=True, live_incremental_no_live_full_history=False,
                               live_incremental_require_adapter_instruments="NAS100")
    return select_execution_mode(settings=settings, strategy_class=cls, params=params, mode=mode,
                                 instrument="NAS100.X", execute=True)


def test_policy_keeps_every_original_gate():
    old, new = policy.NAS100_V424_REQUIRED_GATES, policy.NAS100_V424_STANDALONE_REQUIRED_GATES
    assert len(old) == len(new) == 14
    assert set(old) - set(new) == {"pinned_native_runtime_selected"}
    assert set(new) - set(old) == {"standalone_native_lifecycle_selected"}


def test_selection_requires_its_own_approval(cls):
    assert _decide(cls, {"source_code": SOURCE}).mode == FULL_HISTORY
    assert _decide(cls, _approved()).mode == RETAINED_INCREMENTAL
    assert _decide(cls, _approved(), mode="LIVE").mode == "HOLD"
    # The platform V4.24 report can never approve this file.
    assert _decide(cls, _approved(schema=policy.NAS100_V424_REPORT_SCHEMA)).mode == FULL_HISTORY
    assert _decide(cls, _approved(mismatch_count=1)).mode == FULL_HISTORY
    edited = dict(_approved(), source_code=SOURCE + "\nX = 1\n")
    assert _decide(cls, edited).reason == "source_sha_differs_from_approved"


# ------------------------------------------------------------------ checkpoints
@pytest.fixture()
def engine(cls):
    ns = cls.__mro__[1].generate.__globals__
    n = 6_000
    times = pd.date_range("2026-01-05", periods=n, freq="5min", tz="UTC")
    frame = pd.DataFrame({"Date": times, "Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.1, "Volume": 5.0})
    strategy = cls(frame.iloc[-1:])
    state = ns["_NAS100V424State"](n)
    state.times = times.as_unit("ns").asi8.copy()
    state.values = frame[["Open", "High", "Low", "Close", "Volume"]].to_numpy(float)
    state.count = 80_123
    # Values JSON / JSONB would normalise: signed zero, huge, tiny, NaN, inf.
    state.heads = [ns["_NAS100V424EWMHead"](9.5, False, True, 0.1 + 0.2, 1, [np.nan, -0.0, 1e300], [np.inf, 5e-324, 1 / 3])]
    state.last_output = {"Position": 1, "strategy_stop_loss": 99.5, "strategy_target": None, "signal_reason": "x"}
    strategy._nas100_state = state
    return strategy


def test_checkpoint_round_trip_is_bit_exact(cls, engine):
    snap = engine.snapshot()
    restored = cls(engine.df)
    assert restored.restore(json.loads(json.dumps(snap, allow_nan=False)), {}) is True
    assert restored.snapshot() == snap
    a, b = engine._nas100_state.heads[0], restored._nas100_state.heads[0]
    assert a.hx.tobytes() == b.hx.tobytes() and a.hy.tobytes() == b.hy.tobytes() and a.state == b.state
    assert engine._nas100_state.values.tobytes() == restored._nas100_state.values.tobytes()


@pytest.mark.parametrize("mutate", [
    lambda s: s["state"].update(count=s["state"]["count"] + 1),
    lambda s: s["state"]["last_output"].update(Position=-1),
    lambda s: s["state"]["heads"][0].update(gap=2),
    lambda s: s["state"]["heads"].append(deepcopy(s["state"]["heads"][0])),
    lambda s: s.update(original_source_sha256="0" * 64),
    lambda s: s.pop("checksum"),
])
def test_tampered_checkpoint_is_rejected(cls, engine, mutate):
    snap = json.loads(json.dumps(engine.snapshot()))
    mutate(snap)
    target = cls(engine.df)
    with pytest.raises(ValueError):
        target.restore(snap, {})
    assert target._nas100_state is None


def test_checkpoint_with_other_parameters_is_rejected(cls, engine):
    with pytest.raises(ValueError, match="parameters differ"):
        cls(engine.df, research_label="other").restore(engine.snapshot(), {})
    with pytest.raises(ValueError, match="Frozen"):
        cls(engine.df, rr=9.0)


def _bar(engine, shift, **over):
    t = pd.Timestamp(int(engine._nas100_state.times[-1]), tz="UTC") + pd.Timedelta(minutes=5 * shift)
    return {"Date": t, "Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.1, "Volume": 5.0, **over}


def test_duplicate_is_idempotent_and_conflicts_invalidate(engine):
    before = engine.snapshot()
    assert engine.on_closed_candle(_bar(engine, 0)).iloc[-1]["Position"] == 1
    assert engine.snapshot() == before
    with pytest.raises(ValueError, match="duplicate"):
        engine.on_closed_candle(_bar(engine, 0, Close=100.2))
    assert engine._nas100_state is None


def test_out_of_order_candle_invalidates(engine):
    with pytest.raises(ValueError, match="out-of-order"):
        engine.on_closed_candle(_bar(engine, -1))
    assert engine._nas100_state is None


def test_warmup_must_be_exactly_80k(cls, engine):
    with pytest.raises(ValueError, match="80,000"):
        engine.initialize(pd.DataFrame({"Date": range(79_999)}), {})


def test_every_rule_layer_receives_the_absolute_warmup_gate():
    """V4.20's veto once lost its gate argument: correct in backtests, never active live."""
    from app.tools.run_nas100_v424_extended_parity import dropped_plumbing
    assert dropped_plumbing(SOURCE) == []
    call = "mod.make_larger_feature_bank(mod, b, _nas100_warmup=_nas100_warmup, "
    assert SOURCE.count(call) == 1
    broken = SOURCE.replace(call, "mod.make_larger_feature_bank(mod, b, ")
    assert [(x["callee"], x["missing"]) for x in dropped_plumbing(broken)] == [("make_larger_feature_bank", ["_nas100_warmup"])]
    assert "_nas100_warmup=80000" not in SOURCE  # no silent full-history default

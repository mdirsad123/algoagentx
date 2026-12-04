"""Universal, registry-driven deployment execution-mode selection.

A: approved exact source + native lifecycle + valid approval -> RETAINED_INCREMENTAL
   for ANY deployment (approval is strategy/source-bound, not deployment-bound).
B: unapproved / edited source or unsupported lifecycle -> FULL_HISTORY where
   permitted; LIVE safety HOLD unchanged.
C: missing checkpoint -> cold prime from verified history, then incremental.
D: failed native initialization -> exact error recorded, FULL_HISTORY result kept.
E: selection never approves a source or mutates approval records.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from app.services.live import execution_policy as policy
from app.services.live.execution_policy import (
    FULL_HISTORY, HOLD, RETAINED_INCREMENTAL, NativeApprovalPolicy,
    native_rejection, register_native_approval_policy, select_execution_mode,
    strategy_error_retry_seconds,
)
from app.services.live.retained_strategy_state import RetainedStateCache, is_opted_in

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "GBPUSD_TEST_EXTENDED_INCREMENTAL_PARITY_V1"
GATES = ("warmup_80000_passed", "signal_parity_zero_mismatches", "snapshot_restore_passed")
SOURCE = "class Strategy:\n    VERSION = 'GBPUSD_M5_TEST_V1'\n"


@pytest.fixture(autouse=True)
def _registered_family():
    register_native_approval_policy(NativeApprovalPolicy(schema=SCHEMA, required_gates=GATES))
    register_native_approval_policy(NativeApprovalPolicy(
        schema=SCHEMA + "_MODE_SCOPED", required_gates=GATES, mode_scoped=True))
    yield
    policy.NATIVE_APPROVAL_POLICIES.pop(SCHEMA, None)
    policy.NATIVE_APPROVAL_POLICIES.pop(SCHEMA + "_MODE_SCOPED", None)


def _native_class(schema=SCHEMA, *, init_error=None):
    class NativeStrategy:
        NATIVE_REPORT_SCHEMA = schema
        LIVE_INCREMENTAL_VERSION = 1
        LIVE_INCREMENTAL_NATIVE = True

        def __init__(self, df, **_):
            self.df = df

        def generate(self):
            out = self.df.copy()
            out["Position"] = 0
            return out

        def start_live_incremental(self, generated):
            if init_error is not None:
                raise init_error
            return True

        def on_closed_candle(self, candle):
            return pd.DataFrame([{"Date": candle["Date"], "Position": 0}])

    return NativeStrategy


def _approved_params(source=SOURCE, schema=SCHEMA, **report_overrides):
    digest = sha256(source.strip().encode()).hexdigest()
    report = {
        "schema": schema, "passed": True, "approval_eligible": True,
        "approval_status": "APPROVED", "approved_at": "2026-12-01T00:00:00+00:00",
        "source_sha256": digest, "market_data_source": {"data_sha256": "a" * 64},
        "gates": {g: True for g in GATES}, "windows": 4, "tested_bars": 96, "mismatch_count": 0,
        "approved_modes": ["DEMO", "PAPER"],
    }
    report.update(report_overrides)
    return {
        "source_code": source, "live_incremental_approved_source_sha256": digest,
        "live_incremental_enabled": True, "live_incremental_parity_verified": True,
        "live_incremental_extended_parity_verified": True,
        "live_incremental_extended_parity_report": report,
    }


def _settings(**overrides):
    base = dict(live_incremental_enabled=True, live_incremental_no_live_full_history=False,
                live_incremental_require_adapter_instruments="XAUUSD,XAUUSD.X,NAS100,NAS100.X,GBPUSD")
    base.update(overrides)
    return SimpleNamespace(**base)


def _decide(cls, params, mode="DEMO", instrument="GBPUSD", settings=None, **kw):
    return select_execution_mode(settings=settings or _settings(), strategy_class=cls, params=params,
                                 mode=mode, instrument=instrument, execute=True, **kw)


# A ---------------------------------------------------------------------------
def test_new_deployment_with_previously_approved_source_selects_native():
    cls, params = _native_class(), _approved_params()
    # Two independent deployments of the same approved strategy/source: the
    # decision inputs contain no deployment identity, so both select native.
    for instrument in ("GBPUSD", "GBPUSD.X"):
        decision = _decide(cls, copy.deepcopy(params), instrument=instrument)
        assert decision.mode == RETAINED_INCREMENTAL and decision.native_selected
        assert decision.reason == "native_approved"
    assert is_opted_in(cls, params, global_enabled=True) is True


def test_selection_never_approves_or_mutates_approval_records():
    params = _approved_params()
    before = copy.deepcopy(params)
    _decide(_native_class(), params)
    _decide(_native_class(), {"source_code": SOURCE})
    assert params == before


# B ---------------------------------------------------------------------------
def test_new_unapproved_strategy_version_uses_full_history_where_permitted():
    params = _approved_params()
    params["source_code"] = SOURCE + "# v2 edit\n"  # new version, approval not inherited
    cls = _native_class()
    assert native_rejection(cls, params, global_enabled=True) == "source_sha_differs_from_approved"
    for mode in ("DEMO", "PAPER"):
        decision = _decide(cls, params, mode=mode)
        assert decision.mode == FULL_HISTORY and not decision.native_selected
    # LIVE safety restriction on a required-adapter instrument is unchanged.
    live = _decide(cls, params, mode="LIVE")
    assert live.mode == HOLD and live.hold_code == "INCREMENTAL_ADAPTER_REQUIRED"
    # Unlisted LIVE instrument still runs the original generate().
    assert _decide(cls, params, mode="LIVE", instrument="EURUSD").mode == FULL_HISTORY


def test_never_approved_source_uses_full_history():
    decision = _decide(_native_class(), {"source_code": SOURCE})
    assert decision.mode == FULL_HISTORY and decision.reason == "source_not_approved"


def test_unsupported_native_lifecycle_uses_full_history():
    class PlainStrategy:
        def __init__(self, df, **_):
            self.df = df

        def generate(self):
            return self.df

    params = _approved_params()
    params.pop("live_incremental_extended_parity_report")
    assert native_rejection(PlainStrategy, params, global_enabled=True) == "native_lifecycle_unsupported"
    assert _decide(PlainStrategy, params).mode == FULL_HISTORY


def test_unregistered_report_schema_fails_closed_to_full_history():
    cls = _native_class("UNKNOWN_FAMILY_PARITY_V1")
    params = _approved_params(schema="UNKNOWN_FAMILY_PARITY_V1")
    assert native_rejection(cls, params, global_enabled=True) == "native_report_schema_not_registered"
    assert _decide(cls, params).mode == FULL_HISTORY


@pytest.mark.parametrize("override,reason", [
    ({"approval_status": "PENDING"}, "approval_report_not_committed"),
    ({"source_sha256": "0" * 64}, "approval_report_source_sha_mismatch"),
    ({"mismatch_count": 1}, "approval_report_insufficient_evidence"),
    ({"windows": 3}, "approval_report_insufficient_evidence"),
    ({"gates": {"warmup_80000_passed": True}}, "approval_report_gate_failed"),
])
def test_invalid_approval_report_uses_full_history(override, reason):
    params = _approved_params(**override)
    assert native_rejection(_native_class(), params, global_enabled=True) == reason
    assert _decide(_native_class(), params).mode == FULL_HISTORY


def test_global_disable_and_strict_mode():
    cls, params = _native_class(), _approved_params()
    off = _decide(cls, params, settings=_settings(live_incremental_enabled=False))
    assert off.mode == FULL_HISTORY and off.reason == "live_incremental_globally_disabled"
    strict = _decide(cls, {"source_code": SOURCE}, instrument="EURUSD",
                     settings=_settings(live_incremental_no_live_full_history=True))
    assert strict.mode == HOLD and strict.hold_code == "NATIVE_INCREMENTAL_REQUIRED"


def test_mode_scoped_approval_keeps_live_fail_closed():
    cls = _native_class(SCHEMA + "_MODE_SCOPED")
    params = _approved_params(schema=SCHEMA + "_MODE_SCOPED")
    assert _decide(cls, params, mode="DEMO").mode == RETAINED_INCREMENTAL
    live = _decide(cls, params, mode="LIVE")
    assert live.mode == HOLD and live.reason == "native_mode_not_approved"


def test_manual_or_refresh_runs_never_select_retained_state():
    decision = _decide(_native_class(), _approved_params(), refresh_broker_candles=True)
    assert decision.mode == FULL_HISTORY and decision.native_selected


# C / D / subsequent incremental ---------------------------------------------
T0 = datetime(2026, 12, 4, 7, 0, tzinfo=timezone.utc)


def _frame(n=3):
    return pd.DataFrame({"Date": [T0 + timedelta(minutes=5 * i) for i in range(n)],
                         "Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 10.0})


def _candle(ts):
    return {"Date": ts, "Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 10.0}


def test_missing_checkpoint_cold_primes_then_selects_incremental():
    cache, cls = RetainedStateCache(), _native_class()
    last = T0 + timedelta(minutes=10)
    nxt = last + timedelta(minutes=5)
    # No process state / checkpoint: cold.
    assert cache.get_for_next_candle("dep-new", fingerprint="fp", last_processed=last,
                                     next_candle_time=nxt, timeframe_seconds=300,
                                     previous_candle=_candle(last)) is None
    strategy = cls(_frame())
    generated = strategy.generate()
    assert cache.prime("dep-new", fingerprint="fp", candle_time=last, strategy=strategy,
                       generated=generated, candle_count=3, latest_candle=_candle(last)) is True
    # Subsequent candle: genuine retained incremental step.
    result = cache.advance("dep-new", fingerprint="fp", last_processed=last, next_candle_time=nxt,
                           timeframe_seconds=300, candle=_candle(nxt), previous_candle=_candle(last))
    assert result is not None
    out, bars = result
    assert bars == 4 and pd.Timestamp(out.iloc[-1]["Date"]) == pd.Timestamp(nxt)


def test_invalid_checkpoint_identity_forces_safe_reprime():
    cache, cls = RetainedStateCache(), _native_class()
    last = T0 + timedelta(minutes=10)
    strategy = cls(_frame())
    cache.prime("dep", fingerprint="fp", candle_time=last, strategy=strategy,
                generated=strategy.generate(), candle_count=3, latest_candle=_candle(last))
    # Changed runtime fingerprint (e.g. edited parameters) invalidates state.
    assert cache.get_for_next_candle("dep", fingerprint="other", last_processed=last,
                                     next_candle_time=last + timedelta(minutes=5),
                                     timeframe_seconds=300, previous_candle=_candle(last)) is None
    assert "dep" not in cache._entries


def test_failed_cold_initialization_reports_exact_error_and_keeps_full_history():
    cache = RetainedStateCache()
    cls = _native_class(init_error=RuntimeError("V942_EXACT_KERNEL_SELF_CHECK_FAILED"))
    last = T0 + timedelta(minutes=10)
    strategy = cls(_frame())
    generated = strategy.generate()  # FULL_HISTORY result is still valid
    assert cache.prime("dep", fingerprint="fp", candle_time=last, strategy=strategy,
                       generated=generated, candle_count=3, latest_candle=_candle(last)) is False
    assert cache.last_prime_error["dep"] == "RuntimeError: V942_EXACT_KERNEL_SELF_CHECK_FAILED"
    assert "dep" not in cache._entries
    assert len(generated) == 3 and "Position" in generated
    src = (ROOT / "app" / "services" / "live" / "strategy_runner.py").read_text(encoding="utf-8")
    assert "'RUNNER_NATIVE_INIT_FAILED'" in src and "'fallback': 'FULL_HISTORY'" in src
    # A successful re-prime clears the recorded failure.
    ok = _native_class()(_frame())
    assert cache.prime("dep", fingerprint="fp", candle_time=last, strategy=ok,
                       generated=ok.generate(), candle_count=3, latest_candle=_candle(last)) is True
    assert "dep" not in cache.last_prime_error


def test_repeated_runner_errors_back_off_instead_of_one_second_loop():
    assert [strategy_error_retry_seconds(n, 300) for n in (1, 2, 3)] == [1, 1, 1]
    delays = [strategy_error_retry_seconds(n, 300) for n in range(4, 12)]
    assert delays == sorted(delays) and delays[0] > 1 and max(delays) == 300
    assert strategy_error_retry_seconds(50, 60) == 60


# Registered production families keep their exact behaviour -------------------
def test_production_families_are_registry_entries():
    assert policy.V96_REPORT_SCHEMA in policy.NATIVE_APPROVAL_POLICIES
    assert policy.NAS100_V424_REPORT_SCHEMA in policy.NATIVE_APPROVAL_POLICIES
    assert policy.NATIVE_APPROVAL_POLICIES[policy.NAS100_V424_REPORT_SCHEMA].mode_scoped is True
    assert policy.NATIVE_APPROVAL_POLICIES[policy.V96_REPORT_SCHEMA].mode_scoped is False
    from app.services.dynamic_strategy_loader import load_dynamic_strategy_class
    v96 = load_dynamic_strategy_class((ROOT / "deploy" / "v96" / "DB_STRATEGY_SOURCE.py").read_text(encoding="utf-8"))
    assert policy.approval_policy_for_class(v96) is policy.NATIVE_APPROVAL_POLICIES[policy.V96_REPORT_SCHEMA]

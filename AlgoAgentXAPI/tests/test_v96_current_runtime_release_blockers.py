"""Release state of the V9.6 windowed-exact native runtime.

The runtime is *code-eligible* for the native incremental bridge, but broker
execution stays fail-closed: LIVE_APPROVED is False and the runner opt-in
(`is_opted_in`) still requires operator flags plus a DB-bound, APPROVED
extended-parity report whose every gate passed for the exact source SHA.
"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from app.services.dynamic_strategy_loader import load_dynamic_strategy_class
from app.services.live.retained_strategy_state import is_opted_in
from app.services.live.v96_extended_parity import build_release_gates
from app.tools.run_xauusd_v96_extended_parity import (
    _audit_bos_inference,
    _audit_parent_execution,
)


def _v96_source():
    path = Path(__file__).resolve().parents[1] / "deploy" / "v96" / "DB_STRATEGY_SOURCE.py"
    return path.read_text(encoding="utf-8")


def _windows(**overrides):
    base = {
        "tested_bars": 24,
        "warmup_bars": 80_000,
        "mismatch_count": 0,
        "snapshot_restore_passed": True,
        "duplicate_idempotency_passed": True,
        "gap_rejected_without_state_mutation": True,
    }
    base.update(overrides)
    return [dict(base) for _ in range(4)]


def test_v96_runtime_is_native_eligible_but_not_live_approved():
    strategy_class = load_dynamic_strategy_class(_v96_source())
    # The real loader wraps the trusted runtime in the native bridge.
    assert strategy_class.__name__.endswith("_NativeIncremental")
    assert strategy_class.LIVE_INCREMENTAL_NATIVE is True
    assert strategy_class.NATIVE_INCREMENTAL_RELEASE_ELIGIBLE is True
    assert strategy_class.LIVE_INCREMENTAL_GAP_TOLERANT is True
    assert strategy_class.RESEARCH_ONLY is False
    assert strategy_class.LIVE_APPROVED is False
    assert strategy_class.LIVE_INCREMENTAL_VERSION == 1
    assert strategy_class.VERSION.startswith("XAUUSD_M5_V9_6")
    assert strategy_class.RELEASE_BLOCKERS == ()
    assert strategy_class.KNOWN_LIMITATIONS  # documented, never empty
    assert callable(strategy_class.start_live_incremental)
    assert callable(strategy_class.on_closed_candle)


def test_parent_audit_inspects_the_real_bounded_window_parent():
    strategy_class = load_dynamic_strategy_class(_v96_source())
    parent = _audit_parent_execution(strategy_class)
    assert parent["available"] is True
    assert parent["parent_class"] == "strategies.v96_windowed_parent.V932WindowedExactParent"
    assert parent["parent_evaluation_scope"] == "BOUNDED_WINDOW"
    assert parent["bounded_window"]["verified"] is True
    assert parent["bounded_window"]["candle_buffer_maxlen"] == parent["bounded_window"]["window_bars"] >= 6_000
    assert parent["full_history_generate_call_detected"] is False
    assert parent["fully_retained"] is True
    bos = _audit_bos_inference(strategy_class)
    assert bos["available"] is False  # no future BOS inference model; BOS add-on is off


def test_parent_audit_still_flags_an_unbounded_or_replaying_parent(monkeypatch):
    from strategies import v96_windowed_parent

    strategy_class = load_dynamic_strategy_class(_v96_source())
    monkeypatch.setattr(v96_windowed_parent.V932WindowedExactParent,
                        "PARENT_REPLAYS_FULL_HISTORY_ON_EACH_CANDLE", True)
    audit = _audit_parent_execution(strategy_class)
    assert audit["full_history_generate_call_detected"] is True
    assert audit["fully_retained"] is False


def test_release_gates_pass_only_with_complete_evidence():
    strategy_class = load_dynamic_strategy_class(_v96_source())
    parent = _audit_parent_execution(strategy_class)
    good = build_release_gates(
        source_sha256="a" * 64, static_compatible=True, dynamic_native=True,
        windows=_windows(), required_warmup_bars=80_000,
        parent_engine_mode=strategy_class.PARENT_ENGINE_MODE,
        parent_replay_detected=parent["full_history_generate_call_detected"],
        bos_policy=strategy_class.BOS_POLICY, bos_inference_manifest=None,
    )
    assert good["approval_eligible"] is True
    assert good["release_blockers"] == []
    assert good["requirements"]["orders_approved"] is False

    for bad_windows, gate in (
        (_windows(mismatch_count=1), "signal_parity_zero_mismatches"),
        (_windows(gap_rejected_without_state_mutation=False), "gap_fail_closed_passed"),
        (_windows(snapshot_restore_passed=False), "snapshot_restore_passed"),
        (_windows(warmup_bars=79_999), "warmup_80000_passed"),
        (_windows(tested_bars=23), "chronological_extended_windows_passed"),
    ):
        report = build_release_gates(
            source_sha256="a" * 64, static_compatible=True, dynamic_native=True,
            windows=bad_windows, required_warmup_bars=80_000,
            parent_engine_mode=strategy_class.PARENT_ENGINE_MODE,
            parent_replay_detected=False, bos_policy=strategy_class.BOS_POLICY,
        )
        assert report["approval_eligible"] is False, gate
        assert gate in report["failed_verification_gates"], gate

    replay = build_release_gates(
        source_sha256="a" * 64, static_compatible=True, dynamic_native=True,
        windows=_windows(), required_warmup_bars=80_000,
        parent_engine_mode=strategy_class.PARENT_ENGINE_MODE + "|SOURCE_REPLAY_DETECTED",
        parent_replay_detected=True, bos_policy=strategy_class.BOS_POLICY,
    )
    assert "parent_engine_is_fully_retained" in replay["release_blockers"]


def _approved_params(source: str) -> dict:
    sha = sha256(source.strip().encode("utf8")).hexdigest()
    report = build_release_gates(
        source_sha256=sha, static_compatible=True, dynamic_native=True,
        windows=_windows(), required_warmup_bars=80_000,
        parent_engine_mode="V932_RETAINED_V35_BOUNDED_WINDOW_EXACT",
        parent_replay_detected=False, bos_policy="V95_BOS_RETEST_DISABLED_V932_BASELINE_UNCHANGED",
    )
    report.update(approval_status="APPROVED", approved_at="2026-12-03T00:00:00+00:00",
                  market_data_source={"data_sha256": "b" * 64})
    return {
        "source_code": source,
        "live_incremental_approved_source_sha256": sha,
        "live_incremental_enabled": True,
        "live_incremental_parity_verified": True,
        "live_incremental_extended_parity_verified": True,
        "live_incremental_extended_parity_report": report,
    }


def test_runner_opt_in_is_fail_closed_without_a_committed_approval():
    source = _v96_source()
    strategy_class = load_dynamic_strategy_class(source)
    params = _approved_params(source)
    # Sanity: the full, committed evidence set is what opens the gate ...
    assert is_opted_in(strategy_class, params, global_enabled=True) is True
    # ... and every single missing piece closes it again.
    assert is_opted_in(strategy_class, params, global_enabled=False) is False
    for key in ("live_incremental_enabled", "live_incremental_parity_verified",
                "live_incremental_extended_parity_verified",
                "live_incremental_extended_parity_report",
                "live_incremental_approved_source_sha256"):
        broken = deepcopy(params)
        broken.pop(key)
        assert is_opted_in(strategy_class, broken, global_enabled=True) is False, key
    for mutate in (
        lambda r: r.update(approval_status="NOT_APPROVED"),
        lambda r: r.pop("approved_at"),
        lambda r: r.update(source_sha256="c" * 64),
        lambda r: r.update(mismatch_count=1),
        lambda r: r["gates"].update(gap_fail_closed_passed=False),
        lambda r: r["gates"].update(parent_engine_is_fully_retained=False),
        lambda r: r.update(market_data_source={}),
    ):
        broken = deepcopy(params)
        mutate(broken["live_incremental_extended_parity_report"])
        assert is_opted_in(strategy_class, broken, global_enabled=True) is False
    edited = deepcopy(params)
    edited["source_code"] = source + "\n# edited after approval\n"
    assert is_opted_in(strategy_class, edited, global_enabled=True) is False

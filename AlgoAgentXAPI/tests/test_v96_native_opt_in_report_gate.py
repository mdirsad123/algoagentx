from hashlib import sha256

from app.services.live.retained_strategy_state import is_opted_in


class V96Class:
    VERSION = "XAUUSD_M5_V9_6_NATIVE_RETAINED_V1"
    LIVE_INCREMENTAL_VERSION = 1

    def start_live_incremental(self, generated):
        return True

    def on_closed_candle(self, candle):
        return {"Position": 0}


def _params(report=None):
    source = "class Strategy: pass"
    digest = sha256(source.encode()).hexdigest()
    values = {
        "source_code": source,
        "live_incremental_approved_source_sha256": digest,
        "live_incremental_enabled": True,
        "live_incremental_parity_verified": True,
        "live_incremental_extended_parity_verified": True,
    }
    if report is not None:
        values["live_incremental_extended_parity_report"] = report
    return values


def test_v96_cannot_opt_in_without_extended_report():
    assert not is_opted_in(V96Class, _params(), global_enabled=True)


def test_v96_cannot_opt_in_with_failed_report():
    source_sha = sha256("class Strategy: pass".encode()).hexdigest()
    report = {
        "schema": "V96_EXTENDED_INCREMENTAL_PARITY_V1",
        "source_sha256": source_sha,
        "passed": False,
        "approval_eligible": False,
    }
    assert not is_opted_in(V96Class, _params(report), global_enabled=True)


def test_v96_opt_in_requires_matching_sha_and_eligible_report():
    source_sha = sha256("class Strategy: pass".encode()).hexdigest()
    required_gates = (
        "source_sha_present", "static_native_protocol_compatible",
        "dynamic_native_loader_passed", "warmup_80000_passed",
        "chronological_extended_windows_passed", "signal_parity_zero_mismatches",
        "snapshot_restore_passed", "duplicate_idempotency_passed",
        "gap_fail_closed_passed", "parent_engine_is_fully_retained",
        "bos_policy_satisfied",
    )
    report = {
        "schema": "V96_EXTENDED_INCREMENTAL_PARITY_V1",
        "source_sha256": source_sha,
        "passed": True,
        "approval_eligible": True,
        "approval_status": "APPROVED",
        "approved_at": "2026-12-01T00:00:00+00:00",
        "market_data_source": {"data_sha256": "c" * 64},
        "windows": 4, "tested_bars": 96, "mismatch_count": 0,
        "gates": {key: True for key in required_gates},
    }
    assert is_opted_in(V96Class, _params(report), global_enabled=True)
    wrong = dict(report, source_sha256="0" * 64)
    assert not is_opted_in(V96Class, _params(wrong), global_enabled=True)


def test_v96_requires_commit_approval_marker_and_market_fingerprint():
    source_sha = sha256("class Strategy: pass".encode()).hexdigest()
    required_gates = (
        "source_sha_present", "static_native_protocol_compatible",
        "dynamic_native_loader_passed", "warmup_80000_passed",
        "chronological_extended_windows_passed", "signal_parity_zero_mismatches",
        "snapshot_restore_passed", "duplicate_idempotency_passed",
        "gap_fail_closed_passed", "parent_engine_is_fully_retained",
        "bos_policy_satisfied",
    )
    report = {
        "schema": "V96_EXTENDED_INCREMENTAL_PARITY_V1",
        "source_sha256": source_sha, "passed": True, "approval_eligible": True,
        "windows": 4, "tested_bars": 96, "mismatch_count": 0,
        "gates": {key: True for key in required_gates},
        "market_data_source": {"data_sha256": "c" * 64},
    }
    assert not is_opted_in(V96Class, _params(report), global_enabled=True)
    report["approval_status"] = "APPROVED"
    report["approved_at"] = "2026-12-01T00:00:00+00:00"
    report.pop("market_data_source")
    assert not is_opted_in(V96Class, _params(report), global_enabled=True)

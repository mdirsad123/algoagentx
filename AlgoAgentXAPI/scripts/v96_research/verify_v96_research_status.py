#!/usr/bin/env python3
"""Read-only check of the local V9.6 fail-closed research guard.

Exit 0 means the protective research-only guard is correctly installed.
It does NOT mean V9.6 is release-ready or native-incremental compatible.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[2]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.services.dynamic_strategy_loader import load_dynamic_strategy_class  # noqa: E402
from app.services.live.universal_incremental import inspect_incremental_source  # noqa: E402


def main() -> int:
    source_path = API_ROOT / "deploy" / "v96" / "DB_STRATEGY_SOURCE.py"
    if not source_path.is_file():
        print(json.dumps({"guard_check": "FAIL", "error": f"Missing {source_path}"}, indent=2))
        return 2

    source = source_path.read_text(encoding="utf-8")
    static = inspect_incremental_source(source)
    strategy_class = load_dynamic_strategy_class(source)
    blockers = list(getattr(strategy_class, "RELEASE_BLOCKERS", ()))

    checks = {
        "source_loads": strategy_class is not None,
        "source_protocol_static_shape_valid": bool(static.get("compatible")),
        "native_flag_disabled": getattr(strategy_class, "LIVE_INCREMENTAL_NATIVE", None) is False,
        "release_eligibility_disabled": getattr(strategy_class, "NATIVE_INCREMENTAL_RELEASE_ELIGIBLE", None) is False,
        "research_only": getattr(strategy_class, "RESEARCH_ONLY", None) is True,
        "live_approval_disabled": getattr(strategy_class, "LIVE_APPROVED", None) is False,
        "loader_did_not_wrap_as_native": not hasattr(strategy_class, "start_live_incremental"),
        "parent_full_history_replay_declared": getattr(strategy_class, "PARENT_ENGINE_MODE", None) == "V932_FULL_HISTORY_REPLAY_PER_CANDLE",
        "full_history_snapshot_restore_declared": getattr(strategy_class, "SNAPSHOT_MODE", None) == "FULL_HISTORY_SERIALIZATION_AND_REBUILD",
        "future_bos_model_not_approved": "NO_APPROVED_FUTURE_MODEL" in str(getattr(strategy_class, "BOS_POLICY", "")),
        "n8_batch_semantic_difference_declared": "NOT_LEGACY_BATCH_PARITY" in str(getattr(strategy_class, "N8_POLICY", "")),
        "required_release_blockers_present": all(
            item in blockers
            for item in (
                "parent_engine_is_not_fully_retained",
                "future_bos_inference_model_is_not_approved",
                "legacy_batch_n8_rm1_execution_semantics_are_not_equivalent",
                "full_80k_end_to_end_parity_is_not_certified",
            )
        ),
    }
    failed = [name for name, passed in checks.items() if not passed]
    report = {
        "schema": "V96_RESEARCH_GUARD_CHECK_V1",
        "guard_check": "PASS" if not failed else "FAIL",
        "release_eligibility": "NOT_APPROVED",
        "native_incremental": False,
        "live_approved": False,
        "strategy_class": strategy_class.__name__,
        "source_path": str(source_path),
        "parent_engine_mode": getattr(strategy_class, "PARENT_ENGINE_MODE", None),
        "snapshot_mode": getattr(strategy_class, "SNAPSHOT_MODE", None),
        "release_blockers": blockers,
        "checks": checks,
        "failed_checks": failed,
        "meaning": (
            "PASS means the fail-closed research guard is installed. It does not mean the full V9.6 native engine is complete."
        ),
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if not failed else 2


if __name__ == "__main__":
    raise SystemExit(main())

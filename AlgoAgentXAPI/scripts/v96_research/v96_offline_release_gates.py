"""Run the production extended-parity gate workflow OFFLINE (no DB, no writes).

Uses app.tools.run_xauusd_v96_extended_parity._run_checks - the exact code the
operator tool runs - on the deploy/v96/DB_STRATEGY_SOURCE.py entrypoint and the
local CSV.  The resulting report is evidence only: it is never persisted, it
grants no approval and places no orders (approval still requires the DB tool's
--approve-on-pass run against the deployment's own stored candles).

Usage: python v96_offline_release_gates.py [--windows 4] [--steps 24] [--out report.json]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

from v96_data import DEFAULT_CSV, load_m5  # noqa: E402
from app.tools.run_xauusd_v96_extended_parity import _run_checks, _safe  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--windows", type=int, default=4)
    ap.add_argument("--steps", type=int, default=24)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    source = (ROOT / "deploy" / "v96" / "DB_STRATEGY_SOURCE.py").read_text(encoding="utf-8")
    frame = load_m5()
    report = _run_checks(source, {}, frame, warmup_bars=80_000, windows=a.windows, steps_per_window=a.steps)
    report["market_data_source"] = {"csv": Path(DEFAULT_CSV).name,
                                    "csv_sha256": hashlib.sha256(Path(DEFAULT_CSV).read_bytes()).hexdigest()}
    report["offline_evidence_only"] = True
    report["approval_status"] = "NOT_APPROVED_OFFLINE_RUN"
    summary = {k: report.get(k) for k in ("passed", "approval_eligible", "failed_gates", "windows",
                                          "tested_bars", "mismatch_count", "parent_engine_mode", "gates")}
    print(json.dumps(_safe(summary), indent=1, default=str))
    for w in report["windows_detail"]:
        print(json.dumps({k: w[k] for k in ("window", "test_start", "test_end", "mismatch_count",
                                            "gap_rejected_without_state_mutation", "snapshot_restore_passed",
                                            "duplicate_idempotency_passed", "average_live_update_seconds",
                                            "snapshot_json_bytes", "session_gaps_streamed_with_parity")}, default=str))
    if a.out:
        Path(a.out).write_text(json.dumps(_safe(report), indent=2, default=str))
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Real-data V9.6 Mode A vs Mode B parity (opt-in, slow: ~3-5 minutes).

Runs only when V96_DATASET_PARITY=1 and the XAUUSD M5 CSV is present
(path from V96_XAUUSD_CSV, default ~/Downloads/market_data_5m_xauusd_2021_28nov2026.csv).
It drives the REAL runtime class through the REAL dynamic loader: Mode A
generate() on warmup+steps, Mode B 80K warmup then one candle at a time,
duplicate / conflicting duplicate / out-of-order handling, JSON snapshot ->
restore into a one-row instance -> continued parity, and executed-trade
ledger identity.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "v96_research"))

pytestmark = pytest.mark.skipif(os.environ.get("V96_DATASET_PARITY") != "1",
                                reason="set V96_DATASET_PARITY=1 to run the real-data parity test")


def test_runtime_mode_a_equals_mode_b_on_real_data_through_dynamic_loader():
    from v96_data import DEFAULT_CSV, load_m5
    if not Path(DEFAULT_CSV).exists():
        pytest.skip(f"dataset not found: {DEFAULT_CSV}")
    import v96_runtime_stream_parity as parity
    from app.services.dynamic_strategy_loader import load_dynamic_strategy_class

    source = (ROOT / "deploy" / "v96" / "DB_STRATEGY_SOURCE.py").read_text(encoding="utf-8")
    cls = load_dynamic_strategy_class(source)
    assert cls.__name__.endswith("_NativeIncremental") and cls.LIVE_APPROVED is False
    parity.S = cls  # exercise the exact class the runner would get
    df = load_m5()
    start = int(os.environ.get("V96_DATASET_PARITY_START", "288101"))
    steps = int(os.environ.get("V96_DATASET_PARITY_STEPS", "24"))
    report = parity.run(df, start, 80_000, steps, {})
    print(json.dumps({k: v for k, v in report.items() if k != "mismatches"}))
    assert report["mismatch_count"] == 0, report["mismatches"]
    assert report["trade_ledger_identical"] is True
    assert report["duplicate_idempotent"] is True
    assert report["conflicting_duplicate_rejected"] is True
    assert report["out_of_order_rejected"] is True
    assert report["restore_roundtrip_identical"] is True

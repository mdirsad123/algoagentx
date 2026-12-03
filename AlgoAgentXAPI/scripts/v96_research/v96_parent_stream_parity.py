"""End-to-end parity: streamed V932WindowedExactParent vs full-history batch.

For each requested window (start row S, warmup N, stream M):
  reference = frozen V9.32 batch (V3.5 ledger injected) over rows [S, S+N+M)
  engine    = warmup on [S, S+N), then M closed candles one at a time
  restored  = engine snapshot (JSON round trip) taken after M/2 candles,
              restored into a fresh engine and continued in lock-step.
Every streamed row is compared (Position, SL, TP, signal_reason).

Usage: python scripts/v96_research/v96_parent_stream_parity.py --start 0 --warmup 20000 --steps 200
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

from v96_data import load_m5  # noqa: E402
from strategies.v96_windowed_parent import V932WindowedExactParent  # noqa: E402


def _same(a, b) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        a, b = float(a), float(b)
        return a == b or (np.isnan(a) and np.isnan(b))
    return a == b


def run_window(df: pd.DataFrame, start: int, warmup: int, steps: int, window: int) -> dict:
    frame = df.iloc[start:start + warmup + steps].reset_index(drop=True)
    t0 = time.perf_counter()
    ref_engine = V932WindowedExactParent(window_bars=window)
    reference = ref_engine.warmup(frame)          # pure full-history batch of [S, S+N+M)
    ref_seconds = time.perf_counter() - t0
    eng = V932WindowedExactParent(window_bars=window)
    t0 = time.perf_counter()
    eng.warmup(frame.iloc[:warmup])
    warm_seconds = time.perf_counter() - t0
    restored = None
    mism, per_bar, snap_bytes = [], [], None
    for k in range(steps):
        bar = frame.iloc[warmup + k].to_dict()
        t0 = time.perf_counter()
        got = eng.on_closed_bar(bar)
        per_bar.append(time.perf_counter() - t0)
        if restored is not None:
            again = restored.on_closed_bar(bar)
            for key in ("Position", "strategy_stop_loss", "strategy_target", "signal_reason"):
                if not _same(got[key], again[key]):
                    mism.append({"kind": "RESTORE_DIVERGENCE", "row": warmup + k, "key": key})
        ref = reference.iloc[warmup + k]
        exp = {
            "Position": int(ref["Position"]),
            "strategy_stop_loss": float(ref["strategy_stop_loss"]) if int(ref["Position"]) else float("nan"),
            "strategy_target": float(ref["strategy_target"]) if int(ref["Position"]) else float("nan"),
            "signal_reason": ref["signal_reason"] if isinstance(ref["signal_reason"], str) else "",
        }
        for key, value in exp.items():
            if not _same(got[key], value):
                mism.append({"kind": "BATCH_MISMATCH", "row": warmup + k, "date": str(bar["Date"]), "key": key,
                             "stream": str(got[key])[:100], "batch": str(value)[:100]})
        if k == steps // 2:
            snap = json.loads(json.dumps(eng.snapshot()))
            snap_bytes = len(json.dumps(snap))
            restored = V932WindowedExactParent(window_bars=window).restore(snap)
    signals = int((reference["Position"].iloc[warmup:] != 0).sum())
    return {
        "start": start, "warmup": warmup, "steps": steps, "window": window,
        "first": str(frame.Date.iloc[warmup]), "last": str(frame.Date.iloc[-1]),
        "batch_signals_in_stream": signals, "mismatches": mism[:50], "mismatch_count": len(mism),
        "reference_batch_seconds": round(ref_seconds, 2), "warmup_seconds": round(warm_seconds, 2),
        "per_bar_ms_median": round(1000 * float(np.median(per_bar)), 1),
        "per_bar_ms_p95": round(1000 * float(np.percentile(per_bar, 95)), 1),
        "per_bar_ms_max": round(1000 * float(np.max(per_bar)), 1),
        "snapshot_json_bytes": snap_bytes,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, nargs="+", default=[0])
    ap.add_argument("--warmup", type=int, default=20000)
    ap.add_argument("--steps", type=int, default=200)
    ap.add_argument("--window", type=int, default=V932WindowedExactParent.DEFAULT_WINDOW_BARS)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    df = load_m5()
    results = []
    for s in args.start:
        r = run_window(df, s, args.warmup, args.steps, args.window)
        results.append(r)
        print(json.dumps({k: v for k, v in r.items() if k != "mismatches"}), flush=True)
        for m in r["mismatches"][:10]:
            print("   ", m, flush=True)
    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=2))
    return 0 if all(r["mismatch_count"] == 0 for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Long-range exactness of the bounded V3.5 stream (exact ATR + compaction + restore).

Warm on rows [0, N), stream rows [N, N+M) one candle at a time and compare every
ledger row (Position, SL, TP, reason) with the V3.5 batch over the same frame
(hor_full.pkl, built from row 0).  Every --restore-every candles the stream is
replaced by a JSON-restored copy of itself, so continuation-after-restore is
exercised repeatedly.  Reports retained-frame size and zone-archive size.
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
from strategies.v96_windowed_parent import BoundedV35Stream  # noqa: E402


def _missing(v) -> bool:
    if v is None or v is pd.NA:
        return True
    return isinstance(v, float) and np.isnan(v)


def _eq(a, b) -> bool:
    if _missing(a) or _missing(b):
        return _missing(a) and _missing(b)
    if isinstance(a, float) or isinstance(b, float):
        a = float("nan") if a is None or a is pd.NA else float(a)
        b = float("nan") if b is None or b is pd.NA else float(b)
        return a == b or (np.isnan(a) and np.isnan(b))
    return a == b


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refdir", required=True)
    ap.add_argument("--warmup", type=int, default=80000)
    ap.add_argument("--steps", type=int, default=120000)
    ap.add_argument("--restore-every", type=int, default=20000)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    df = load_m5()
    hor = pd.read_pickle(Path(a.refdir) / "hor_full.pkl")
    N, M = a.warmup, min(a.steps, len(df) - a.warmup)
    s = BoundedV35Stream()
    t0 = time.perf_counter()
    warm = s.warmup(df.iloc[:N])
    warm_s = time.perf_counter() - t0
    warm_bad = 0
    for col in ("Position", "strategy_stop_loss", "strategy_target", "signal_reason"):
        x = warm[col].to_numpy(); y = hor[col].iloc[:N].to_numpy()
        warm_bad += sum(not _eq(p, q) for p, q in zip(x, y))
    mism, times, restores, max_rows, max_snap = [], [], 0, 0, 0
    rows = df.iloc[N:N + M].to_dict("records")
    for k, bar in enumerate(rows):
        t1 = time.perf_counter()
        got = s.advance(bar)
        times.append(time.perf_counter() - t1)
        exp = hor.iloc[N + k]
        for col in ("Position", "strategy_stop_loss", "strategy_target"):
            if not _eq(got[col], exp[col] if col != "Position" else int(exp[col])):
                mism.append({"row": N + k, "col": col, "stream": got[col], "batch": exp[col]})
        er = exp["signal_reason"] if isinstance(exp["signal_reason"], str) else None
        gr = got["signal_reason"] if isinstance(got["signal_reason"], str) else None
        if gr != er:
            mism.append({"row": N + k, "col": "signal_reason", "stream": got["signal_reason"], "batch": er})
        max_rows = max(max_rows, len(s.engine._live_v35_state["df"]))
        if (k + 1) % a.restore_every == 0:
            snap = json.loads(json.dumps(s.snapshot()))
            max_snap = max(max_snap, len(json.dumps(snap)))
            s = BoundedV35Stream().restore(snap)
            restores += 1
            print(f"{k + 1}/{M} mismatches={len(mism)} rows={max_rows} zones={snap['zones']} snap_bytes={max_snap} "
                  f"median_ms={1000 * np.median(times):.1f}", flush=True)
        if len(mism) > 50:
            break
    report = {"warmup": N, "streamed": len(times), "warmup_seconds": round(warm_s, 1),
              "warmup_ledger_mismatches": int(warm_bad), "stream_mismatches": len(mism),
              "restores_exercised": restores, "max_retained_frame_rows": max_rows,
              "max_snapshot_json_bytes": max_snap, "final_zone_archive": len(s.engine._live_v35_state["zones"]),
              "per_bar_ms_median": round(1000 * float(np.median(times)), 2),
              "per_bar_ms_p99": round(1000 * float(np.percentile(times, 99)), 2), "details": mism[:50]}
    print(json.dumps({k: v for k, v in report.items() if k != "details"}), flush=True)
    for m in mism[:10]:
        print("  ", m, flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=2, default=str))
    return 0 if not mism and not warm_bad else 1


if __name__ == "__main__":
    raise SystemExit(main())

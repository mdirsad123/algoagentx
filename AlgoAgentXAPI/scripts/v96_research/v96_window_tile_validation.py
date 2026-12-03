"""Exhaustive bounded-window validation of the frozen V9.32 parent (V9.6 Mode B basis).

For a window length W the parent is replayed on tiles [s, s+W+K+1) with the
globally retained V3.5 ledger slice injected (exactly as the incremental engine
does) and rows [s+W, s+W+K) are compared with the full-history reference built
from the same dataset start. Every row of the dataset after the first W rows is
therefore checked with a lookback in [W, W+K).

Mismatches are classified with start-shifted full-history references: a row is a
NUMERICAL_TIE when full-history runs that differ only in their first few
candles already disagree at that row (pandas online rolling accumulators carry
~1e-9 relative rounding noise and several fitted research thresholds equal
in-sample feature values exactly). Any other mismatch is GENUINE.

Usage:
  python scripts/v96_research/v96_window_tile_validation.py --refdir DIR --windows 3000 6000 12000
where DIR contains hor_full.pkl and R_full_s{0,3,37}.pkl (see build_full_references).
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
from strategies.v932_pinned_strategy import V932_FilterOnly_Research  # noqa: E402
from strategies.v96_windowed_parent import relabel_positional_ids  # noqa: E402

SHIFTS = (0, 3, 37)
COLS = ["Position", "strategy_stop_loss", "strategy_target", "signal_reason"]


def build_full_references(refdir: Path, df: pd.DataFrame) -> None:
    from strategies.v64_hybrid_incremental import XAUUSD5MSupplyDemandRejectionV35CandidateA as V35

    hor = V35(df).generate().reset_index(drop=True)
    hor.to_pickle(refdir / "hor_full.pkl")
    for shift in SHIFTS:
        p = V932_FilterOnly_Research(df.iloc[shift:].reset_index(drop=True))
        p._v932_cached_hor_history = hor.iloc[shift:].reset_index(drop=True)
        out = p.generate().reset_index(drop=True)
        out[["Date"] + COLS].to_pickle(refdir / f"R_full_s{shift}.pkl")


def _decision_arrays(frame: pd.DataFrame, offset: int):
    pos = pd.to_numeric(frame["Position"], errors="coerce").fillna(0).to_numpy(int)
    sl = pd.to_numeric(frame["strategy_stop_loss"], errors="coerce").to_numpy(float)
    tp = pd.to_numeric(frame["strategy_target"], errors="coerce").to_numpy(float)
    reason = np.array([relabel_positional_ids(str(x) if isinstance(x, str) else "", offset)
                       for x in frame["signal_reason"]], dtype=object)
    return pos, sl, tp, reason


def _neq(a, b):
    return ~((a == b) | (np.isnan(a) & np.isnan(b)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refdir", required=True)
    ap.add_argument("--windows", type=int, nargs="+", default=[6000])
    ap.add_argument("--tile", type=int, default=20000)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    refdir = Path(args.refdir)
    df = load_m5()
    if not (refdir / "hor_full.pkl").exists():
        build_full_references(refdir, df)
    hor = pd.read_pickle(refdir / "hor_full.pkl")
    refs = {s: pd.read_pickle(refdir / f"R_full_s{s}.pkl") for s in SHIFTS}
    base = _decision_arrays(refs[0], 0)
    n = len(df)
    # Rows where shifted-start references disagree with start 0 = numerically ill-posed.
    unstable = np.zeros(n, dtype=bool)
    for s in SHIFTS[1:]:
        shifted = _decision_arrays(refs[s], s)
        part = np.zeros(n, dtype=bool)
        # Only rows well past the shifted start's own warmup are meaningful.
        lo = s + 20000
        for a, b in zip(base, shifted):
            if a.dtype == object:
                part[lo:] |= a[lo:] != b[lo - s:n - s]
            else:
                part[lo:] |= _neq(a[lo:], b[lo - s:n - s]) if a.dtype.kind == "f" else (a[lo:] != b[lo - s:n - s])
        unstable |= part
    report = {"dataset_rows": n, "reference_unstable_rows": int(unstable.sum()), "windows": {}}
    for W in args.windows:
        K = args.tile
        t0 = time.perf_counter()
        mism = []
        checked = 0
        max_sl_diff = 0.0
        for s in range(0, n - W - 1, K):
            e = min(s + W + K + 1, n)
            p = V932_FilterOnly_Research(df.iloc[s:e].reset_index(drop=True))
            p._v932_cached_hor_history = hor.iloc[s:e].reset_index(drop=True)
            out = p.generate().reset_index(drop=True)
            lo, hi = W, min(W + K, e - s - 1)
            pos, sl, tp, reason = _decision_arrays(out.iloc[lo:hi], s)
            rpos, rsl, rtp, rreason = (x[s + lo:s + hi] for x in base)
            bad = (pos != rpos) | _neq(sl, rsl) | _neq(tp, rtp) | (reason != rreason)
            both = np.isfinite(sl) & np.isfinite(rsl)
            if both.any():
                max_sl_diff = max(max_sl_diff, float(np.max(np.abs(sl[both] - rsl[both]))))
            checked += hi - lo
            for k in np.flatnonzero(bad):
                row = s + lo + int(k)
                mism.append({
                    "row": row, "date": str(df.Date.iloc[row]),
                    "window": [int(pos[k]), None if np.isnan(sl[k]) else float(sl[k]), str(reason[k])[:90]],
                    "full": [int(rpos[k]), None if np.isnan(rsl[k]) else float(rsl[k]), str(rreason[k])[:90]],
                    "class": "NUMERICAL_TIE" if unstable[row] else "GENUINE",
                })
            print(f"W={W} tile {s}:{e} checked={checked} mismatches={len(mism)}", flush=True)
        genuine = [m for m in mism if m["class"] == "GENUINE"]
        report["windows"][str(W)] = {
            "rows_checked": checked, "mismatches": len(mism), "genuine": len(genuine),
            "numerical_ties": len(mism) - len(genuine), "max_abs_sl_diff_on_matching_rows": max_sl_diff,
            "seconds": round(time.perf_counter() - t0, 1), "details": mism[:200],
        }
        print(json.dumps({k: v for k, v in report["windows"][str(W)].items() if k != "details"}), flush=True)
        for m in genuine[:20]:
            print("  GENUINE", m, flush=True)
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

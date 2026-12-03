"""No-silent-change check: original runtime generate() vs new runtime generate().

Loads the pre-change runtime from the backup directory under a private module
name and compares the final V9.6 output (Position, SL, TP, reason) row by row
on the same frame(s).  Both use the causal N8/RM1 policy, so the expected
difference is zero.

Usage: python v96_old_vs_new_generate.py --original PATH/v96_native_runtime.py
                                         --start S [S ...] --length N [--bos]
"""
from __future__ import annotations

import argparse
import importlib.util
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
from strategies.v96_native_runtime import V96NativeIncrementalStrategy as New  # noqa: E402

COLS = ("Position", "strategy_stop_loss", "strategy_target", "signal_reason")


def _load_original(path: str):
    spec = importlib.util.spec_from_file_location("v96_native_runtime_original", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.V96NativeIncrementalStrategy


def _norm(frame: pd.DataFrame) -> pd.DataFrame:
    out = pd.DataFrame({"Position": pd.to_numeric(frame["Position"], errors="coerce").fillna(0).astype(int)})
    active = out["Position"] != 0
    for c in ("strategy_stop_loss", "strategy_target"):
        v = pd.to_numeric(frame[c], errors="coerce").astype(float)
        out[c] = v.where(active, np.nan)
    out["signal_reason"] = [str(r) if a and isinstance(r, str) else "" for r, a in zip(frame["signal_reason"], active)]
    return out.reset_index(drop=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--original", required=True)
    ap.add_argument("--start", type=int, nargs="+", required=True)
    ap.add_argument("--length", type=int, default=80_300)
    ap.add_argument("--bos", action="store_true")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    Old = _load_original(a.original)
    df = load_m5()
    params = {"v95_bos_enabled": True} if a.bos else {}
    results = []
    for s in a.start:
        frame = df.iloc[s:s + a.length].reset_index(drop=True)
        t0 = time.perf_counter(); old = _norm(Old(frame, **params).generate()); t_old = time.perf_counter() - t0
        t0 = time.perf_counter(); new = _norm(New(frame, **params).generate()); t_new = time.perf_counter() - t0
        bad = []
        for c in COLS:
            x, y = old[c].to_numpy(), new[c].to_numpy()
            if c == "signal_reason":
                d = x != y
            else:
                d = ~((x == y) | (pd.isna(x) & pd.isna(y)))
            bad.extend((int(k), c) for k in np.flatnonzero(d))
        r = {"start": s, "rows": len(frame), "first": str(frame.Date.iat[0]), "last": str(frame.Date.iat[-1]),
             "bos": bool(a.bos), "original_signals": int((old.Position != 0).sum()),
             "new_signals": int((new.Position != 0).sum()), "mismatches": len(bad),
             "mismatch_detail": [{"row": k, "col": c, "date": str(frame.Date.iat[k]),
                                  "original": str(old[c].iat[k])[:80], "new": str(new[c].iat[k])[:80]} for k, c in bad[:30]],
             "original_generate_seconds": round(t_old, 1), "new_generate_seconds": round(t_new, 1)}
        results.append(r)
        print(json.dumps({k: v for k, v in r.items() if k != "mismatch_detail"}), flush=True)
        for m in r["mismatch_detail"][:10]:
            print("   ", m, flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(results, indent=2))
    return 0 if all(r["mismatches"] == 0 for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

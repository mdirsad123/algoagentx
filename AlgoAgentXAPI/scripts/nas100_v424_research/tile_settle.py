"""Tile validation: absolute-gate window evaluation vs the original full-history rows.

Reference: ORIGINAL generate() on candles [ref_start, ref_end).  For several
window sizes W, the absolute-gate variant is evaluated on [ref_end-W, ref_end)
with absolute_start = (ref_end-W) - ref_start.  Every window row is compared
with the reference row for the same candle; the settle distance is the first
window-relative row after which no mismatch occurs.
"""
import argparse
import json
import sys

import numpy as np

sys.path.insert(0, "/work")
sys.path.insert(0, "/work/scripts/nas100_v424_research")
from _common import KEYS, OUT, Timer, exec_source, ledger, load_candles, read_source, same_value  # noqa: E402
from strategies.nas100_v424_native_runtime import WindowEvaluator  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("--ref-start", type=int, default=0)
p.add_argument("--ref-end", type=int, default=100000)
p.add_argument("--windows", default="3000,6000,12000,24000")
args = p.parse_args()

df = load_candles()
src = read_source()
S = exec_source(src)["Strategy"]
frame = df.iloc[args.ref_start:args.ref_end].reset_index(drop=True)
with Timer() as t:
    ref = ledger(S(frame.copy()).generate())
print("reference_rows", len(ref), "seconds", round(t.s, 1), "signals", int((ref.Position != 0).sum()),
      "signals_after_80k", int((ref.Position.iloc[80000:] != 0).sum()), flush=True)
ev = WindowEvaluator(src)
print("gate_sites", ev.gate_sites, flush=True)
report = {}
for W in map(int, args.windows.split(",")):
    start = len(frame) - W
    with Timer() as t:
        out = ledger(ev.evaluate(frame.iloc[start:].reset_index(drop=True), start, {}))
    bad = []
    for j in range(W):
        r = start + j
        if not all(same_value(out.iloc[j][k], ref.iloc[r][k]) for k in KEYS):
            bad.append(j)
    settle = (max(bad) + 1) if bad else 0
    sig = int((ref.Position.iloc[start:] != 0).sum())
    report[W] = {"seconds": round(t.s, 2), "mismatch_rows": len(bad), "settle_rows": settle,
                 "last_mismatches": bad[-5:], "ref_signals_in_window": sig}
    print("W", W, report[W], flush=True)
json.dump(report, open(f"{OUT}/tile_settle_{args.ref_start}_{args.ref_end}.json", "w"), indent=1)

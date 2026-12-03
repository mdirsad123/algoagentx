"""Memo equivalence + window timing/mismatch vs the saved original reference."""
import argparse
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, "/work")
sys.path.insert(0, "/work/scripts/nas100_v424_research")
from _common import KEYS, OUT, Timer, ledger, load_candles, read_source, same_value  # noqa: E402
import strategies.nas100_v424_native_runtime as rt  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("--ref-start", type=int, default=0)
p.add_argument("--ref-end", type=int, default=100000)
p.add_argument("--windows", default="6000,24000,48000")
p.add_argument("--memo-check", type=int, default=6000)
args = p.parse_args()

df = load_candles()
frame = df.iloc[args.ref_start:args.ref_end].reset_index(drop=True)
ref = pd.read_pickle(f"{OUT}/ref_{args.ref_start}_{args.ref_end}.pkl")
ev = rt.WindowEvaluator(read_source())


def frames_equal(a, b):
    if list(a.columns) != list(b.columns) or len(a) != len(b):
        return False
    for c in a.columns:
        x, y = a[c].to_numpy(), b[c].to_numpy()
        if x.dtype.kind == "f" or y.dtype.kind == "f":
            if not np.array_equal(x.astype(float), y.astype(float), equal_nan=True):
                return False
        elif not (pd.Series(x).fillna("<NA>").astype(str).to_numpy() == pd.Series(y).fillna("<NA>").astype(str).to_numpy()).all():
            return False
    return True


if args.memo_check:
    W = args.memo_check
    start = len(frame) - W
    sub = frame.iloc[start:].reset_index(drop=True)
    with Timer() as t1:
        memo = ev.evaluate(sub, start, {})
    # Control: identical namespace, memo disabled (wrappers call the original functions).
    ev._gate[0] = rt.WARMUP_BARS - start
    ev._memo = None
    with Timer() as t2:
        plain = ev._strategy(sub).generate()
    ev._gate[0] = rt.WARMUP_BARS
    print("memo_equivalent_full_frame", frames_equal(memo, plain), "memo_s", round(t1.s, 2),
          "plain_s", round(t2.s, 2), flush=True)

for W in map(int, args.windows.split(",")):
    start = len(frame) - W
    with Timer() as t:
        out = ledger(ev.evaluate(frame.iloc[start:].reset_index(drop=True), start, {}))
    bad = [j for j in range(W) if not all(same_value(out.iloc[j][k], ref.iloc[start + j][k]) for k in KEYS)]
    print("W", W, {"seconds": round(t.s, 2), "mismatch_rows": len(bad), "settle_rows": (max(bad) + 1) if bad else 0,
                   "last_mismatches": bad[-5:], "ref_signals": int((ref.Position.iloc[start:] != 0).sum())}, flush=True)

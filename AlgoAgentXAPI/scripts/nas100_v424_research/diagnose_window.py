"""Profile one window evaluation and explain window-vs-reference mismatches.

Saves/reuses the original reference ledger (/out/ref_<start>_<end>.pkl).
"""
import argparse
import cProfile
import io
import os
import pstats
import sys

import pandas as pd

sys.path.insert(0, "/work")
sys.path.insert(0, "/work/scripts/nas100_v424_research")
from _common import KEYS, OUT, Timer, exec_source, ledger, load_candles, read_source, same_value  # noqa: E402
from strategies.nas100_v424_native_runtime import WindowEvaluator  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("--ref-start", type=int, default=0)
p.add_argument("--ref-end", type=int, default=100000)
p.add_argument("--window", type=int, default=6000)
p.add_argument("--profile", action="store_true")
args = p.parse_args()

df = load_candles()
src = read_source()
frame = df.iloc[args.ref_start:args.ref_end].reset_index(drop=True)
path = f"{OUT}/ref_{args.ref_start}_{args.ref_end}.pkl"
if os.path.exists(path):
    ref = pd.read_pickle(path)
else:
    with Timer() as t:
        ref = ledger(exec_source(src)["Strategy"](frame.copy()).generate())
    ref.insert(0, "Date", frame.Date.values)
    ref.to_pickle(path)
    print("reference seconds", round(t.s, 1), flush=True)
ev = WindowEvaluator(src)
start = len(frame) - args.window
sub = frame.iloc[start:].reset_index(drop=True)
prof = cProfile.Profile() if args.profile else None
with Timer() as t:
    if prof:
        prof.enable()
    out = ledger(ev.evaluate(sub, start, {}))
    if prof:
        prof.disable()
print("window", args.window, "seconds", round(t.s, 2), flush=True)
for j in range(args.window):
    r = start + j
    diff = [k for k in KEYS if not same_value(out.iloc[j][k], ref.iloc[r][k])]
    if diff:
        print(f"row_rel={j} abs={r} date={frame.Date.iloc[r]} cols={diff}")
        for k in diff:
            print(f"    {k}: window={out.iloc[j][k]!r} ref={ref.iloc[r][k]!r}")
if prof:
    s = io.StringIO()
    pstats.Stats(prof, stream=s).sort_stats("cumulative").print_stats(45)
    print(s.getvalue())

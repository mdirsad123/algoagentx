"""Chronological native streaming parity vs an original full-history reference tile.

Reference tile: ORIGINAL generate() over dataset rows [A, A+L) (saved by
make_reference.py) with the V4.22 parent output captured.  Valid rows are
>= A+80000 (warmup gate) and < A+L-1 (each has a real next candle).
Engine: the class returned by the real dynamic loader; warmup = 80,000
candles ending right before the first streamed candle.
"""
import argparse
import json
import sys

import pandas as pd

sys.path.insert(0, "/work")
sys.path.insert(0, "/work/scripts/nas100_v424_research")
from _common import KEYS, OUT, Timer, load_candles, read_source, same_value  # noqa: E402
from app.services.dynamic_strategy_loader import load_dynamic_strategy_class  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("--ref", required=True, help="reference pickle produced by make_reference.py")
p.add_argument("--first", type=int, required=True, help="dataset index of the first streamed candle")
p.add_argument("--n", type=int, default=20)
p.add_argument("--window", type=int, default=0)
args = p.parse_args()

ref = pd.read_pickle(f"{OUT}/{args.ref}")
A = int(ref.attrs["start"])
df = load_candles()
cls = load_dynamic_strategy_class(read_source())
kw = {"v424_window_bars": args.window} if args.window else {}
warm = df.iloc[args.first - 80000:args.first].reset_index(drop=True)
strategy = cls(warm, **kw)
parent = {}
with Timer() as t:
    strategy.initialize(warm, {"interface_version": 1})
ns = strategy._eval()._ns
original_filter = ns["nas424_filter_frozen_output"]


def capture(baseline):
    parent["row"] = baseline.iloc[-2][list(KEYS)].to_dict()
    return original_filter(baseline)


ns["nas424_filter_frozen_output"] = capture
print("initialize_seconds", round(t.s, 1), flush=True)
mism, times, sig = [], [], 0


def norm(k, v):
    if k == "Position":
        return int(v)
    if k == "signal_reason":
        return "" if v is None or v != v else str(v)
    return v


for i in range(args.n):
    idx = args.first + i
    r = idx - A
    assert 80000 <= r < len(ref) - 1, "streamed candle outside the reference's valid zone"
    with Timer() as t:
        out = strategy.on_closed_candle(df.iloc[idx].to_dict()).iloc[-1]
    times.append(t.s)
    exp = ref.iloc[r]
    diff = [k for k in KEYS if not same_value(norm(k, out[k]), exp[k])]
    pdiff = [k for k in KEYS if not same_value(norm(k, parent["row"][k]), exp["parent_" + k])]
    if int(exp.Position) != 0 or exp.signal_reason:
        sig += 1
    if diff or pdiff:
        mism.append((idx, str(exp.Date), diff, pdiff))
        print("MISMATCH", mism[-1], {k: (out[k], exp[k]) for k in diff}, flush=True)
print(json.dumps({"first": args.first, "bars": args.n, "mismatches": len(mism), "signal_or_reason_rows": sig,
                  "avg_bar_s": round(sum(times) / max(len(times), 1), 3), "max_bar_s": round(max(times), 3)}), flush=True)

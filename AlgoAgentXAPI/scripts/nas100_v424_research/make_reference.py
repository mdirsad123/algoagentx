"""ORIGINAL V4.24 generate() over dataset rows [A, A+L), with the V4.22 parent captured."""
import argparse
import sys

sys.path.insert(0, "/work")
sys.path.insert(0, "/work/scripts/nas100_v424_research")
from _common import KEYS, OUT, Timer, exec_source, ledger, load_candles, read_source  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("--start", type=int, required=True)
p.add_argument("--length", type=int, default=100000)
a = p.parse_args()
df = load_candles()
ns = exec_source(read_source())
captured = {}
orig = ns["nas424_filter_frozen_output"]


def capture(baseline):
    captured["parent"] = ledger(baseline)
    return orig(baseline)


ns["nas424_filter_frozen_output"] = capture  # observation only; rules untouched
end = min(a.start + a.length, len(df))
frame = df.iloc[a.start:end].reset_index(drop=True)
with Timer() as t:
    ref = ledger(ns["Strategy"](frame).generate())
ref.insert(0, "Date", frame.Date.values)
for k in KEYS:
    ref["parent_" + k] = captured["parent"][k].values
ref.attrs["start"] = a.start
ref.to_pickle(f"{OUT}/reftile_{a.start}_{end}.pkl")
valid = ref.iloc[80000:-1]
print(f"reference {a.start}-{end} seconds={t.s:.1f} valid_rows={len(valid)} signals={(valid.Position != 0).sum()} "
      f"v424_vetoes={valid.signal_reason.str.startswith('NAS100_V4_24').sum()} "
      f"v422_vetoes={valid.signal_reason.str.startswith('NAS100_V4_22').sum()} "
      f"first={valid.Date.iloc[0]} last={valid.Date.iloc[-1]}", flush=True)

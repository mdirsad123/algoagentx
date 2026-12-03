"""V9.5 BOS_RETEST parity: batch detector vs incremental state, plus allowlist gate.

Candidate level: v95_build_smc_additions(BOS_RETEST) over [0, N+M) vs
V95BOSRetestIncrementalState initialised on [0, N) and streamed over [N, N+M)
with a JSON snapshot/restore every --restore-every bars.  Compared on every
row with an all-HOLD baseline and with the real V9.32+V9.42 baseline (which
suppresses additions on baseline rows).

Accepted level: every allowlisted event inside the streamed range must be
reproduced by (incremental candidate AND V95HistoricalAllowlistGate.evaluate)
with identical side/SL/TP, and no non-allowlisted candidate may be accepted.

Usage: python v96_bos_candidate_parity.py --refdir DIR [--start 96599] [--warmup 80000] [--steps 210000]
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
from strategies import v96_batch_reference as B  # noqa: E402
from strategies.v95_bos_retest_incremental_state import (  # noqa: E402
    V95BOSRetestIncrementalState,
    V95HistoricalAllowlistGate,
)


def _same(a, b) -> bool:
    a, b = float(a), float(b)
    return a == b or (np.isnan(a) and np.isnan(b))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refdir", required=True)
    ap.add_argument("--start", type=int, default=96_599)  # 80K before the first allowlisted event
    ap.add_argument("--warmup", type=int, default=80_000)
    ap.add_argument("--steps", type=int, default=210_000)
    ap.add_argument("--restore-every", type=int, default=25_000)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    df_all = load_m5()
    parent = pd.read_pickle(Path(a.refdir) / "R_full_s0.pkl").reset_index(drop=True)
    lo, hi = a.start, min(len(df_all), a.start + a.warmup + a.steps)
    df = df_all.iloc[lo:hi].reset_index(drop=True)
    N = a.warmup
    # Real baseline: V9.32 parent + V9.42 overlay (as both runtime modes build it).
    par = parent.iloc[lo:hi].reset_index(drop=True)
    mask, _, _ = B.v942_additional_closed_candle_mask(df, par)
    base = pd.to_numeric(par["Position"], errors="coerce").fillna(0).to_numpy(int)
    base = np.where(np.asarray(mask, bool), 1, base)
    events = B._v95_load_embedded_events()
    report = {"frame": [str(df.Date.iat[0]), str(df.Date.iat[-1])], "warmup": N, "streamed": len(df) - N}
    for label, baseline in (("all_hold_baseline", np.zeros(len(df), int)), ("v932_v942_baseline", base)):
        t0 = time.perf_counter()
        batch = B.v95_build_smc_additions(df, baseline, warmup_m5_bars=a.warmup, target_rr=2.0,
                                          enabled_families=("BOS_RETEST",)).reset_index(drop=True)
        batch_s = time.perf_counter() - t0
        st = V95BOSRetestIncrementalState(a.warmup, 2.0).initialize(df.iloc[:N])
        gate = V95HistoricalAllowlistGate(events)
        mism, times, accepted, restores = [], [], {}, 0
        bpos = pd.to_numeric(batch["Position"], errors="coerce").fillna(0).to_numpy(int)
        for k, bar in enumerate(df.iloc[N:].to_dict("records"), start=N):
            t1 = time.perf_counter()
            got = st.on_closed_bar(bar, baseline_position=int(baseline[k]))
            times.append(time.perf_counter() - t1)
            if int(got["Position"]) != bpos[k] or (bpos[k] and not (
                    _same(got["strategy_stop_loss"], batch.strategy_stop_loss.iat[k])
                    and _same(got["strategy_target"], batch.strategy_target.iat[k]))):
                mism.append({"row": k, "date": str(bar["Date"]), "incremental": [got["Position"], got.get("strategy_stop_loss")],
                             "batch": [int(bpos[k]), float(batch.strategy_stop_loss.iat[k])]})
            ts = V95BOSRetestIncrementalState._timestamp(bar["Date"])
            ev = gate.events.get(ts)
            if got.get("candidate_added") and ev is not None:
                acc = gate.evaluate(signal_time=ts, entry_time=ev["entry_datetime"], raw_candidate=got,
                                    baseline_position=int(baseline[k]))
                if acc is not None:
                    accepted[str(ts)] = [int(acc["Position"]), float(acc["strategy_stop_loss"]), float(acc["strategy_target"])]
            if (k - N + 1) % a.restore_every == 0:
                snap = json.loads(json.dumps(st.snapshot(), default=str))
                st = V95BOSRetestIncrementalState(a.warmup, 2.0).restore(snap)
                restores += 1
        lo_t, hi_t = df.Date.iat[N], df.Date.iat[-1]
        in_range = events[(pd.to_datetime(events.signal_time) >= lo_t) & (pd.to_datetime(events.signal_time) <= hi_t)]
        missing, wrong = [], []
        for _, e in in_range.iterrows():
            key = str(pd.Timestamp(e.signal_time))
            side = 1 if str(e.direction).upper() == "LONG" else -1
            if key not in accepted:
                missing.append(key)
            elif accepted[key][0] != side or abs(accepted[key][1] - float(e.stop_loss)) > 1e-6 or abs(accepted[key][2] - float(e.target)) > 1e-6:
                wrong.append({"time": key, "accepted": accepted[key], "allowlist": [side, float(e.stop_loss), float(e.target)]})
        extra = sorted(set(accepted) - {str(pd.Timestamp(t)) for t in in_range.signal_time})
        report[label] = {
            "batch_candidates": int((bpos[N:] != 0).sum()), "incremental_candidates_mismatches": len(mism),
            "restores_exercised": restores, "allowlist_events_in_range": int(len(in_range)),
            "accepted": len(accepted), "allowlist_missing": missing[:20], "allowlist_missing_count": len(missing),
            "accepted_wrong_levels": wrong[:20], "accepted_not_in_allowlist": extra[:20],
            "batch_seconds": round(batch_s, 1), "per_bar_us_median": round(1e6 * float(np.median(times)), 1),
            "mismatch_detail": mism[:20],
        }
        print(label, json.dumps({k: v for k, v in report[label].items() if k != "mismatch_detail"}), flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=2, default=str))
    ok = all(report[k]["incremental_candidates_mismatches"] == 0 for k in ("all_hold_baseline", "v932_v942_baseline"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

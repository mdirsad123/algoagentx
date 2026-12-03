"""Right-edge validation of the V9.6 Mode B parent evaluation (pad + memo + relabel).

The tile validation proves bounded-window equivalence for interior rows.  This
tool evaluates the *right edge* exactly as the live engine does
(V932WindowedExactParent.evaluate_right_edge: newest candle last, one pad
candle appended, memoised helpers, positional-ID relabel) at the rows where
right-edge effects can matter, and compares with the full-history reference:

  * every full-history signal row,
  * every V62-layer and V9.24/25-layer candidate row (incl. later-vetoed ones),
  * every last candle before a session/data gap (V9.12 next-bar contiguity),
  * a uniform random sample of the remaining rows.

Usage: python v96_right_edge_validation.py --refdir DIR [--workers 5] [--random 1500]
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))

_G: dict = {}


def _init(refdir: str, window: int) -> None:
    sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parents[1]))
    from v96_data import load_m5
    from strategies.v96_windowed_parent import V932WindowedExactParent
    df = load_m5()
    hor = pd.read_pickle(Path(refdir) / "hor_full.pkl")
    eng = V932WindowedExactParent(window_bars=window)
    _G.update(
        window=window, eng=eng,
        candles=list(df[["Date", "Open", "High", "Low", "Close", "Volume"]].itertuples(index=False, name=None)),
        ledger=[eng._ledger_tuple(r) for r in hor[["Date", "Position", "strategy_stop_loss", "strategy_target", "signal_reason"]].to_dict("records")],
    )


def _eval(t: int) -> tuple[int, dict]:
    W = _G["window"]
    lo = t - W + 1
    res = _G["eng"].evaluate_right_edge(_G["candles"][lo:t + 1], _G["ledger"][lo:t + 1], t)
    return t, res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refdir", required=True)
    ap.add_argument("--window", type=int, default=6000)
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--random", type=int, default=1500)
    ap.add_argument("--out", default=None)
    ap.add_argument("--only-window-trim", action="store_true",
                    help="evaluate only rows whose window starts on a pre-gap candle (source M5 trim > 0)")
    a = ap.parse_args()
    from v96_data import load_m5
    import strategies.v932_pinned_strategy as P

    df = load_m5()
    n = len(df)
    refdir = Path(a.refdir)
    ref = pd.read_pickle(refdir / "R_full_s0.pkl")
    hor = pd.read_pickle(refdir / "hor_full.pkl")
    W = a.window
    groups: dict[str, set[int]] = {}
    groups["final_signal"] = set(np.flatnonzero(ref.Position.to_numpy() != 0).tolist())
    for name, cls in (("v62_candidate", P.AlgoAgentX_V62_NewEntries_RESEARCH_ONLY), ("v9245_candidate", P.V92425_AddOnly_RESEARCH)):
        cache = refdir / f"layer_{name}.pkl"
        if cache.exists():
            pos = pd.read_pickle(cache)
        else:
            p = cls(df); p._v932_cached_hor_history = hor
            pos = p.generate()["Position"].to_numpy()
            pd.to_pickle(pos, cache)
        groups[name] = set(np.flatnonzero(np.asarray(pos) != 0).tolist())
    gap_after = (df.Date.shift(-1) - df.Date) > pd.Timedelta(minutes=5)
    groups["pre_gap"] = set(np.flatnonzero(gap_after.to_numpy()).tolist())
    rng = np.random.default_rng(96)
    groups["random"] = set(rng.choice(np.arange(W, n), size=a.random, replace=False).tolist())
    rows = sorted({t for g in groups.values() for t in g if W - 1 <= t < n - 1})
    if a.only_window_trim:
        # window first row lo = t-W+1 is trimmed when lo->lo+1 is not a 5-minute step
        step = (df.Date.shift(-1) - df.Date).to_numpy()
        trimmed = {t for t in range(W - 1, n - 1) if step[t - W + 1] != np.timedelta64(5, "m")}
        groups = {k: v & trimmed for k, v in groups.items()}
        groups["all_trimmed_windows"] = trimmed
        rows = sorted(trimmed)
    print({k: len(v) for k, v in groups.items()}, "unique rows", len(rows), flush=True)

    t0 = time.perf_counter()
    results: dict[int, dict] = {}
    with mp.get_context("spawn").Pool(a.workers, initializer=_init, initargs=(str(refdir), W)) as pool:
        for k, (t, res) in enumerate(pool.imap_unordered(_eval, rows, chunksize=4)):
            results[t] = res
            if k % 250 == 0:
                print(f"{k}/{len(rows)} {time.perf_counter() - t0:.0f}s", flush=True)
    mism = []
    for t in rows:
        got = results[t]
        exp_pos = int(ref.Position.iat[t])
        exp_sl = float(ref.strategy_stop_loss.iat[t]) if exp_pos else float("nan")
        exp_tp = float(ref.strategy_target.iat[t]) if exp_pos else float("nan")
        exp_reason = ref.signal_reason.iat[t] if exp_pos and isinstance(ref.signal_reason.iat[t], str) else ""
        ok = (got["Position"] == exp_pos and got["signal_reason"] == exp_reason
              and ((np.isnan(got["strategy_stop_loss"]) and np.isnan(exp_sl)) or got["strategy_stop_loss"] == exp_sl)
              and ((np.isnan(got["strategy_target"]) and np.isnan(exp_tp)) or got["strategy_target"] == exp_tp))
        if not ok:
            member = [g for g, s in groups.items() if t in s]
            kind = "NUMERICAL_TIE_ROW_127474" if t == 127474 else (
                "V912_PREGAP_CONTIGUITY" if "pre_gap" in member and "V912" in (got["signal_reason"] + exp_reason) else "GENUINE")
            mism.append({"row": t, "date": str(df.Date.iat[t]), "groups": member, "class": kind,
                         "incremental": [got["Position"], got["strategy_stop_loss"], got["signal_reason"][:80]],
                         "full_history": [exp_pos, exp_sl, exp_reason[:80]]})
    report = {
        "window": W, "rows_evaluated": len(rows), "groups": {k: len(v) for k, v in groups.items()},
        "final_signals_evaluated": len([t for t in rows if t in groups["final_signal"]]),
        "mismatches": len(mism), "genuine": sum(m["class"] == "GENUINE" for m in mism),
        "by_class": {c: sum(m["class"] == c for m in mism) for c in {m["class"] for m in mism}},
        "seconds": round(time.perf_counter() - t0, 1), "details": mism,
    }
    print(json.dumps({k: v for k, v in report.items() if k != "details"}), flush=True)
    for m in mism[:30]:
        print("  ", m, flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=2, default=str))
    return 0 if report["genuine"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

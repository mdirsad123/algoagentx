"""Quantify the N8/RM1 execution policy change on the full dataset.

baseline  = frozen V9.32 parent (full-history reference, R_full_s0.pkl) + V9.42 overlay
legacy    = batch _v96_apply_n8_rm1_filter (frees the slot using the *current*
            candle's High/Low at open time -> look-ahead)
causal    = V96N8RM1CausalState replayed bar by bar (the policy both runtime modes use)

Each final signal stream is executed by the SAME neutral simulator: entry at the
next bar's open, one position at a time, stop checked before target inside a
bar (STOP_FIRST), R = PnL / |entry - stop|.  Reports trades, win rate, total R,
expectancy, max drawdown in R, and the signal rows that differ between policies.

Usage: python v96_n8_policy_study.py --refdir DIR [--out report.json]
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
from strategies.v96_n8_rm1_causal_state import V96N8RM1CausalState  # noqa: E402

COLS = ["Position", "strategy_stop_loss", "strategy_target", "signal_reason"]


def simulate(df: pd.DataFrame, sig: pd.DataFrame) -> dict:
    o, h, l = (df[c].to_numpy(float) for c in ("Open", "High", "Low"))
    pos = pd.to_numeric(sig["Position"], errors="coerce").fillna(0).to_numpy(int)
    sl = pd.to_numeric(sig["strategy_stop_loss"], errors="coerce").to_numpy(float)
    tp = pd.to_numeric(sig["strategy_target"], errors="coerce").to_numpy(float)
    n, i, rs, trades = len(df), 0, [], []
    while i < n - 1:
        if pos[i] == 0 or not np.isfinite(sl[i]) or not np.isfinite(tp[i]):
            i += 1
            continue
        side, entry, stop, target = pos[i], o[i + 1], sl[i], tp[i]
        risk = abs(entry - stop)
        if risk <= 0 or (side == 1 and not stop < entry < target) or (side == -1 and not target < entry < stop):
            i += 1  # signal invalid at the actual fill price: not executed
            continue
        j, r = i + 1, None
        while j < n:
            if side == 1:
                if l[j] <= stop: r = (stop - entry) / risk
                elif h[j] >= target: r = (target - entry) / risk
            else:
                if h[j] >= stop: r = (entry - stop) / risk
                elif l[j] <= target: r = (entry - target) / risk
            if r is not None:
                break
            j += 1
        if r is None:
            break  # still open at end of data
        rs.append(r)
        trades.append((int(i), int(j), int(side), round(float(r), 6)))
        i = j  # a signal on the exit bar may be taken (enters next open)
    rs_a = np.asarray(rs, float)
    eq = np.cumsum(rs_a) if len(rs_a) else np.zeros(1)
    dd = float(np.max(np.maximum.accumulate(np.r_[0.0, eq]) - np.r_[0.0, eq]))
    return {"trades": len(rs), "wins": int((rs_a > 0).sum()), "win_rate": round(float((rs_a > 0).mean()), 4) if len(rs) else 0,
            "total_r": round(float(rs_a.sum()), 3), "expectancy_r": round(float(rs_a.mean()), 4) if len(rs) else 0,
            "max_drawdown_r": round(dd, 3), "_trades": trades}


def causal_n8(df: pd.DataFrame, merged: pd.DataFrame) -> pd.DataFrame:
    st = V96N8RM1CausalState(minimum_history_bars=2)
    out = {k: [] for k in COLS}
    for bar, s in zip(df.to_dict("records"), merged[COLS].to_dict("records")):
        r = st.on_closed_bar(bar, s)
        out["Position"].append(int(r.get("Position", 0) or 0))
        out["strategy_stop_loss"].append(r.get("strategy_stop_loss", np.nan))
        out["strategy_target"].append(r.get("strategy_target", np.nan))
        out["signal_reason"].append(r.get("signal_reason", "") or "")
    return pd.DataFrame(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refdir", required=True)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    df = load_m5()
    parent = pd.read_pickle(Path(a.refdir) / "R_full_s0.pkl").reset_index(drop=True)
    t0 = time.perf_counter()
    mask, stops, targets = B.v942_additional_closed_candle_mask(df, parent)
    mask = np.asarray(mask, bool)
    base = parent.copy()
    base.loc[mask, "Position"] = 1
    base.loc[mask, "strategy_stop_loss"] = np.asarray(stops, float)[mask]
    base.loc[mask, "strategy_target"] = np.asarray(targets, float)[mask]
    base.loc[mask, "signal_reason"] = B.V942_LABEL
    legacy, legacy_diag = B._v96_apply_n8_rm1_filter(df, base[COLS].copy(), enabled=True)
    legacy = legacy.reset_index(drop=True)
    causal = causal_n8(df, base)
    secs = time.perf_counter() - t0
    lp = pd.to_numeric(legacy["Position"], errors="coerce").fillna(0).to_numpy(int)
    cp = causal["Position"].to_numpy(int)
    diff_rows = np.flatnonzero(lp != cp)
    report = {
        "rows": len(df), "first": str(df.Date.iat[0]), "last": str(df.Date.iat[-1]),
        "v942_additions": int(mask.sum()),
        "baseline_signals": int((pd.to_numeric(base.Position).fillna(0) != 0).sum()),
        "legacy_signals": int((lp != 0).sum()), "causal_signals": int((cp != 0).sum()),
        "signal_rows_differing": int(len(diff_rows)),
        "differing_rows_detail": [{"row": int(k), "date": str(df.Date.iat[k]), "legacy": int(lp[k]), "causal": int(cp[k]),
                                   "reason": str(base.signal_reason.iat[k])[:80]} for k in diff_rows[:60]],
        "execution": {name: {k: v for k, v in simulate(df, s).items() if k != "_trades"}
                      for name, s in (("baseline_no_n8", base), ("legacy_n8", legacy), ("causal_n8", causal))},
        "legacy_filter_diagnostics": {k: v for k, v in legacy_diag.items() if isinstance(v, (int, float, str, bool))},
        "seconds": round(secs, 1),
        "simulator": "next-open entry, single position, STOP_FIRST intrabar, R=pnl/|entry-stop|; identical for all variants",
    }
    print(json.dumps({k: v for k, v in report.items() if k != "differing_rows_detail"}, indent=1), flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

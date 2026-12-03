"""End-to-end V9.6 parity: Mode A generate() vs Mode B stream (runtime class).

For each start row S: Mode A = V96NativeIncrementalStrategy(frame[S:S+N+M]).generate()
Mode B = same class warmed on frame[S:S+N] then fed M closed candles.  A JSON
snapshot is taken at M/2, restored into a fresh instance (constructed from a
single canonical candle, as the runner's checkpoint store does) and continued
in lock-step.  Also verifies restore->snapshot round-trips byte-identically,
duplicate idempotency and conflicting-duplicate / out-of-order rejection.
Outputs the executed trade ledger (N8/RM1 shadow trades) for both modes.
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
from strategies.v96_native_runtime import V96NativeIncrementalStrategy as S  # noqa: E402
from strategies.v96_n8_rm1_causal_state import V96N8RM1CausalState  # noqa: E402


def canon(o):
    return json.dumps(o, sort_keys=True, separators=(",", ":"), allow_nan=False)


def ledger_from_signals(bars: pd.DataFrame, signals: pd.DataFrame) -> list[dict]:
    """Executed-trade ledger: replay the causal N8 machine over final signals.

    Used identically for both modes; completed records come from its own
    STOP_FIRST next-open execution contract.
    """
    st = V96N8RM1CausalState(minimum_history_bars=2)
    trades = []
    for bar, sig in zip(bars.to_dict("records"), signals.to_dict("records")):
        r = st.on_closed_bar(bar, sig)
        if r.get("entered_shadow_trade"):
            trades.append({"entry_time": r["entry"]["entry_time"], "side": r["entry"]["side"],
                           "entry_price": r["entry"]["entry_price"]})
        if r.get("closed_trade"):
            c = r["closed_trade"]
            trades.append({"exit_time": c["exit_time"], "reason": c["exit_reason"], "r": round(c["realized_r"], 10)})
    return trades


def same(a, b):
    if isinstance(a, float) or isinstance(b, float):
        a, b = float(a), float(b)
        return a == b or (np.isnan(a) and np.isnan(b))
    return a == b


def run(df, start, warmup, steps, params):
    frame = df.iloc[start:start + warmup + steps].reset_index(drop=True)
    t0 = time.perf_counter()
    ref = S(frame, **params).generate()
    ref_s = time.perf_counter() - t0
    eng = S(frame.iloc[:warmup], **params)
    t0 = time.perf_counter()
    eng.initialize(frame.iloc[:warmup])
    warm_s = time.perf_counter() - t0
    restored, mism, times, out_rows, snap_info = None, [], [], [], {}
    for k in range(steps):
        bar = frame.iloc[warmup + k].to_dict()
        t0 = time.perf_counter()
        got = eng.on_closed_bar(bar)
        times.append(time.perf_counter() - t0)
        out_rows.append({c: got[c] for c in ("Date", "Position", "strategy_stop_loss", "strategy_target", "signal_reason")})
        if restored is not None:
            again = restored.on_closed_bar(bar)
            for c in ("Position", "strategy_stop_loss", "strategy_target", "signal_reason"):
                if not same(got[c], again[c]):
                    mism.append({"kind": "RESTORE_DIVERGENCE", "row": warmup + k, "key": c})
        exp = ref.iloc[warmup + k]
        for c in ("Position", "strategy_stop_loss", "strategy_target", "signal_reason"):
            e = exp[c]
            if c == "signal_reason":
                e = e if isinstance(e, str) else ""
            if c in ("strategy_stop_loss", "strategy_target") and int(exp["Position"]) == 0:
                e = float("nan")
            if not same(got[c], e):
                mism.append({"kind": "MODE_A_MISMATCH", "row": warmup + k, "date": str(bar["Date"]), "key": c,
                             "incremental": str(got[c])[:90], "full_history": str(e)[:90]})
        if k == 0:
            dup = eng.on_closed_bar(bar)
            snap_info["duplicate_idempotent"] = dup.get("status") == "DUPLICATE_IGNORED" and dup["Position"] == got["Position"]
            bad = dict(bar); bad["Close"] = float(bad["Close"]) + 0.5; bad["High"] = max(float(bad["High"]), bad["Close"])
            try:
                eng.on_closed_bar(bad); snap_info["conflicting_duplicate_rejected"] = False
            except ValueError:
                snap_info["conflicting_duplicate_rejected"] = True
            old = frame.iloc[warmup + k - 1].to_dict()
            try:
                eng.on_closed_bar(old); snap_info["out_of_order_rejected"] = False
            except ValueError:
                snap_info["out_of_order_rejected"] = True
        if k == steps // 2:
            t0 = time.perf_counter()
            snap = json.loads(canon(eng.snapshot()))
            snap_info["snapshot_seconds"] = round(time.perf_counter() - t0, 3)
            snap_info["snapshot_json_bytes"] = len(canon(snap))
            canonical = pd.DataFrame([{k2: bar[k2] for k2 in ("Date", "Open", "High", "Low", "Close", "Volume")}])
            t0 = time.perf_counter()
            restored = S(canonical, **params)
            restored.restore(snap, {"interface_version": 1, "restored": True})
            snap_info["restore_seconds"] = round(time.perf_counter() - t0, 3)
            snap_info["restore_roundtrip_identical"] = canon(restored.snapshot()) == canon(snap)
    bars = frame.iloc[warmup:].reset_index(drop=True)
    inc = pd.DataFrame(out_rows)
    ref_tail = ref.iloc[warmup:].reset_index(drop=True)
    led_inc = ledger_from_signals(bars, inc)
    led_ref = ledger_from_signals(bars, ref_tail)
    return {
        "start": start, "warmup": warmup, "steps": steps, "params": params,
        "first": str(bars.Date.iloc[0]), "last": str(bars.Date.iloc[-1]),
        "session_gaps_in_stream": int((bars.Date.diff().dropna() > pd.Timedelta(minutes=5)).sum()),
        "full_history_signals": int((ref_tail.Position != 0).sum()),
        "incremental_signals": int((inc.Position != 0).sum()),
        "trade_ledger_events": len(led_ref), "trade_ledger_identical": led_inc == led_ref,
        "mismatch_count": len(mism), "mismatches": mism[:40],
        "mode_a_generate_seconds": round(ref_s, 2), "mode_b_warmup_seconds": round(warm_s, 2),
        "per_bar_ms_median": round(1000 * float(np.median(times)), 1),
        "per_bar_ms_p95": round(1000 * float(np.percentile(times, 95)), 1),
        "per_bar_ms_max": round(1000 * float(np.max(times)), 1),
        **snap_info,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, nargs="+", default=[0])
    ap.add_argument("--warmup", type=int, default=80000)
    ap.add_argument("--steps", type=int, default=60)
    ap.add_argument("--bos", action="store_true")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    df = load_m5()
    params = {"v95_bos_enabled": True} if a.bos else {}
    res = []
    for s in a.start:
        r = run(df, s, a.warmup, a.steps, params)
        res.append(r)
        print(json.dumps({k: v for k, v in r.items() if k != "mismatches"}), flush=True)
        for m in r["mismatches"][:10]:
            print("   ", m, flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(res, indent=2, default=str))
    ok = all(r["mismatch_count"] == 0 and r["trade_ledger_identical"] and r.get("restore_roundtrip_identical")
             and r.get("duplicate_idempotent") and r.get("conflicting_duplicate_rejected") and r.get("out_of_order_rejected")
             for r in res)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

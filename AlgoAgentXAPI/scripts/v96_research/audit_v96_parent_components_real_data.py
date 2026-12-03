from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from strategies.v64_hybrid_incremental import XAUUSD5MSupplyDemandRejectionV35CandidateA as BatchV35
from strategies.v96_v35_parent_stream import V96V35ParentComponent
from strategies.v932_trendline_stream import TrendlineCache, _ORIGINAL_DETECTOR


def same_signal(actual: dict, expected: pd.Series) -> dict:
    fields = {}
    for key in ("Position", "strategy_stop_loss", "strategy_target", "signal_reason"):
        a = actual.get(key)
        b = expected.get(key)
        if key in ("strategy_stop_loss", "strategy_target"):
            aa = np.nan if a is None else float(a)
            bb = np.nan if pd.isna(b) else float(b)
            ok = (np.isnan(aa) and np.isnan(bb)) or np.isclose(aa, bb, rtol=0, atol=1e-8)
        elif key == "Position":
            ok = int(a or 0) == int(0 if pd.isna(b) else b)
        else:
            aa = "" if a is None or pd.isna(a) else str(a)
            bb = "" if pd.isna(b) else str(b)
            ok = aa == bb
        fields[key] = bool(ok)
    return fields


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--max-bars", type=int, default=5000)
    args = ap.parse_args()
    raw_bytes = args.data.read_bytes()
    raw = pd.read_csv(args.data).rename(columns={
        "timestamp": "Date", "open": "Open", "high": "High",
        "low": "Low", "close": "Close", "volume": "Volume",
    })
    raw["Date"] = pd.to_datetime(raw["Date"])
    first = int(np.flatnonzero(raw.Date.diff().eq(pd.Timedelta(minutes=5)).to_numpy())[0]) - 1
    m5 = raw.iloc[first:].reset_index(drop=True)
    # Select the longest contiguous five-minute run to isolate component parity
    # from weekend/session gaps; the stream component also accepts later gaps.
    best = (0, 0, 0)
    run, run_start = 0, 0
    for i in range(1, len(m5)):
        if m5.Date.iloc[i] - m5.Date.iloc[i - 1] == pd.Timedelta(minutes=5):
            run += 1
        else:
            if run > best[0]:
                best = (run, run_start, i)
            run, run_start = 0, i
    if run > best[0]:
        best = (run, run_start, len(m5))
    _, start, end = best
    segment = m5.iloc[start:min(end, start + args.max_bars)].copy().reset_index(drop=True)
    if len(segment) < 100:
        raise SystemExit("Not enough consecutive M5 rows for component audit")
    next_rows = m5[m5.Date > segment.Date.iloc[-1]].head(3)

    t0 = time.perf_counter()
    component = V96V35ParentComponent(segment.copy())
    init_seconds = time.perf_counter() - t0
    current_history = segment.copy()
    v35_comparisons = []
    snapshot_size = None
    restored = None
    for idx, row in enumerate(next_rows.to_dict("records")):
        actual = component.on_closed_bar(row)
        current_history = pd.concat([current_history, pd.DataFrame([row])], ignore_index=True)
        expected = BatchV35(current_history.copy()).generate().iloc[-1]
        fields = same_signal(actual, expected)
        v35_comparisons.append({"date": str(row["Date"]), "fields": fields, "all_match": all(fields.values())})
        if idx == 0:
            snap = component.snapshot()
            snapshot_size = len(json.dumps(snap, separators=(",", ":")))
            restored = V96V35ParentComponent().restore(snap)
        elif idx == 1 and restored is not None:
            restored_output = restored.on_closed_bar(row)
            v35_comparisons[-1]["snapshot_restore_match"] = restored_output == actual

    trend_cache = TrendlineCache()
    batch_events, batch_anchors = _ORIGINAL_DETECTOR(segment[["Date", "Open", "High", "Low", "Close"]].copy(), {})
    stream_events, stream_anchors = trend_cache.detect(segment[["Date", "Open", "High", "Low", "Close"]].copy(), {})
    trendline_initial_exact = batch_events.reset_index(drop=True).equals(stream_events.reset_index(drop=True)) and batch_anchors.reset_index(drop=True).equals(stream_anchors.reset_index(drop=True))
    trendline_snapshot = trend_cache.snapshot()
    trend_restored = TrendlineCache().restore(trendline_snapshot)
    trendline_append_exact = None
    if len(next_rows):
        row = next_rows.iloc[0]
        full = pd.concat([segment[["Date", "Open", "High", "Low", "Close"]], row[["Date", "Open", "High", "Low", "Close"]].to_frame().T], ignore_index=True)
        full["Date"] = pd.to_datetime(full["Date"])
        ev_b, an_b = _ORIGINAL_DETECTOR(full, {})
        ev_s, an_s = trend_restored.detect(full, {})
        trendline_append_exact = ev_b.reset_index(drop=True).equals(ev_s.reset_index(drop=True)) and an_b.reset_index(drop=True).equals(an_s.reset_index(drop=True))

    report = {
        "dataset_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "dataset_rows": int(len(raw)),
        "authentic_m5_rows_after_preamble": int(len(m5)),
        "selected_contiguous_segment_rows": int(len(segment)),
        "segment_start": str(segment.Date.iloc[0]),
        "segment_end": str(segment.Date.iloc[-1]),
        "v35_initialization_seconds": round(init_seconds, 4),
        "v35_one_bar_results": v35_comparisons,
        "v35_one_bar_all_match": bool(all(x["all_match"] for x in v35_comparisons)),
        "v35_snapshot_json_chars": snapshot_size,
        "trendline_batch_event_count": int(len(batch_events)),
        "trendline_stream_event_count": int(len(stream_events)),
        "trendline_batch_anchor_count": int(len(batch_anchors)),
        "trendline_stream_anchor_count": int(len(stream_anchors)),
        "trendline_initial_exact": bool(trendline_initial_exact),
        "trendline_snapshot_restore_append_exact": trendline_append_exact,
        "scope_warning": "Component-level V3.5 and V4.x trendline-event parity only. This does not establish V62 arbitration, V9.32 filters, V9.42 merge, V9.5 BOS inference, N8/RM1 portfolio parity, 80K warmup performance, or full V9.6 runner integration.",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
    if not report["v35_one_bar_all_match"] or not report["trendline_initial_exact"] or report["trendline_snapshot_restore_append_exact"] is False:
        raise SystemExit(2)


if __name__ == "__main__":
    main()

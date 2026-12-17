"""GBPUSD M5 V11.1 native-incremental extended parity + DB approval workflow.

Run inside Docker (API image).  Read-only unless ``--approve-on-pass`` (or
``--persist-report``) is given; approval is written only for the exact DB
strategy whose saved source matches the pinned V11.1 SHA, under a row lock, and
only when every gate passes with zero mismatches.

Reference semantics.  For every tested candle ``r`` the reference is the
ORIGINAL, unmodified V11.1 ``generate()`` (raw exec of the DB source, no
runtime code) over the SAME stored candles the engine has seen: from the
engine's warmup start ``A`` through ``r`` plus one real next candle.  The
engine is the class returned by the real dynamic loader for the DB source,
initialized with exactly 160,000 candles ``[A, s)`` and fed one closed candle
at a time.  ``as_of_prefix`` re-runs the original code on ``[A, r]`` only (no
future candle exists) to prove the reference row itself is causal.
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import hashlib
import json
import math
import sys
import warnings
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from app.tools.run_nas100_v424_extended_parity import (  # shared, strategy-agnostic helpers
    KEYS, PEAK_RSS_MB, Clock, _dispose_engine, data_sha256, isolated, json_safe, ledger, load_csv, norm, same,
    trade_ledger,
)

WARMUP = 160_000


def _sha(source: str) -> str:
    return hashlib.sha256(str(source or "").strip().encode("utf-8")).hexdigest()


def _raw_strategy(source: str):
    """The ORIGINAL DB source executed in the dynamic-loader sandbox, no runtime code."""
    from app.services.dynamic_strategy_loader import ALLOWED_BUILTINS, _safe_import
    builtins = dict(ALLOWED_BUILTINS)
    builtins["__import__"] = _safe_import
    ns = {"__name__": "gbpusd_v111_reference", "__builtins__": builtins, "pd": pd, "np": np, "math": math}
    exec(compile(source.strip(), "<GBPUSD V11.1 reference>", "exec"), ns, ns)
    return ns["Strategy"]


def original_generate(source: str, frame: pd.DataFrame, params: dict) -> pd.DataFrame:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        out = ledger(_raw_strategy(source)(frame.reset_index(drop=True), **params).generate())
    out.insert(0, "Date", frame.Date.values)
    return out


def active_mask(ref: pd.DataFrame) -> np.ndarray:
    return ((ref.Position != 0) | (ref.signal_reason != "")).to_numpy()


# ------------------------------------------------------------- engine run
def stream(cls, df, source, A, s, n, params, *, restore_every=0, duplicate_at=None, negative=False, log=print):
    """Initialize on [A, s) (exactly 160K) and stream candles s .. s+n-1; reference = original over [A, s+n]."""
    if s - A != WARMUP:
        raise ValueError("engine warmup must be exactly 160K candles")
    end = min(s + n + 1, len(df))  # one real next candle after the last tested row when available
    with Clock() as c_ref:
        ref = original_generate(source, df.iloc[A:end], params)
    log(f"reference [{A},{end}) {c_ref.s:.0f}s")
    warm = df.iloc[A:s].reset_index(drop=True)
    engine = cls(warm, **params)
    with Clock() as c_init:
        engine.initialize(warm, {"interface_version": 1})
    init_ref = ref.iloc[WARMUP - 1].to_dict()
    init_diff = same(engine._native.last_output, init_ref)
    rows, times, restores, dup_ok, gaps = [], [], 0, None, 0
    neg: dict[str, bool] = {}
    for i in range(n):
        idx = s + i
        if restore_every and i and i % restore_every == 0:
            snap = json.loads(json.dumps(engine.snapshot(), allow_nan=False))
            restored = cls(df.iloc[idx - 1:idx].reset_index(drop=True), **params)
            restored.restore(snap, {"interface_version": 1, "restored": True})
            if json.dumps(restored.snapshot(), sort_keys=True) != json.dumps(snap, sort_keys=True):
                raise ValueError("snapshot/restore round trip differs")
            engine = restored  # continue on the restored instance (fresh evaluator)
            restores += 1
        bar = df.iloc[idx].to_dict()
        if i and (df.Date.iloc[idx] - df.Date.iloc[idx - 1]) > pd.Timedelta(minutes=5):
            gaps += 1
        with Clock() as c:
            out = engine.on_closed_candle(bar).iloc[-1].to_dict()
        times.append(c.s)
        if duplicate_at == i:
            before = json.dumps(engine.snapshot(), sort_keys=True)
            again = engine.on_closed_candle(bar).iloc[-1].to_dict()
            dup_ok = (not same(again, out)) and json.dumps(engine.snapshot(), sort_keys=True) == before
        exp = ref.iloc[idx - A].to_dict()
        diff = same(out, exp)
        rows.append({"index": idx, "date": str(exp["Date"]), "diff": diff,
                     "engine": {k: norm(k, out[k]) for k in KEYS}, "reference": {k: exp[k] for k in KEYS},
                     "active": bool(exp["Position"] != 0 or exp["signal_reason"])})
        if diff:
            log(f"MISMATCH idx={idx} {exp['Date']} diff={diff} engine={rows[-1]['engine']} ref={rows[-1]['reference']}")
    if negative:
        neg = negative_checks(cls, engine, df, s + n, params)
    return {"rows": rows, "times": times, "init_seconds": c_init.s, "init_diff": init_diff,
            "restores": restores, "duplicate_ok": dup_ok, "session_gaps": gaps, "negative": neg,
            "reference_active": int(active_mask(ref.iloc[WARMUP:]).sum())}


def negative_checks(cls, engine, df, nxt, params) -> dict[str, bool]:
    from app.services.live.retained_strategy_state import (RetainedEntry, RetainedStateCache, candle_fingerprint,
                                                           canonical_candle)
    res: dict[str, bool] = {}
    for n in (WARMUP - 1, WARMUP + 1):
        warm = df.iloc[nxt - n:nxt].reset_index(drop=True)
        try:
            cls(warm, **params).initialize(warm, {})
            res[f"warmup_{n}_rejected"] = False
        except ValueError:
            res[f"warmup_{n}_rejected"] = True
    snap = engine.snapshot()
    tampered = deepcopy(snap)
    tampered["state"]["count"] += 1
    try:
        cls(df.iloc[nxt - 1:nxt], **params).restore(tampered, {})
        res["tampered_checkpoint_rejected"] = False
    except ValueError:
        res["tampered_checkpoint_rejected"] = True
    try:
        cls(df.iloc[nxt - 1:nxt], **dict(params, v111_enabled=False)).restore(snap, {})
        res["parameter_mismatch_rejected"] = False
    except (ValueError, TypeError):
        res["parameter_mismatch_rejected"] = True
    try:
        cls(df.iloc[nxt - 1:nxt], **dict(params, v111_window_bars=25_000)).restore(snap, {})
        res["window_mismatch_rejected"] = False
    except (ValueError, TypeError):
        res["window_mismatch_rejected"] = True
    # Out-of-order and revised candles on a restored copy (the streamed engine stays intact).
    probe = cls(df.iloc[nxt - 1:nxt], **params)
    probe.restore(snap, {})
    last = {"Date": pd.Timestamp(int(probe._native.times[-1]), tz="UTC"),
            **dict(zip(("Open", "High", "Low", "Close", "Volume"), map(float, probe._native.values[-1])))}
    revised = dict(last, Close=last["Close"] + 0.0005, High=max(last["High"], last["Close"] + 0.0005))
    try:
        probe.on_closed_candle(revised)
        res["revised_ohlcv_rejected_and_invalidated"] = False
    except ValueError:
        res["revised_ohlcv_rejected_and_invalidated"] = probe._native is None
    probe2 = cls(df.iloc[nxt - 1:nxt], **params)
    probe2.restore(snap, {})
    older = {"Date": pd.Timestamp(int(probe2._native.times[-2]), tz="UTC"),
             **dict(zip(("Open", "High", "Low", "Close", "Volume"), map(float, probe2._native.values[-2])))}
    try:
        probe2.on_closed_candle(older)
        res["out_of_order_rejected"] = False
    except ValueError:
        res["out_of_order_rejected"] = probe2._native is None
    # Runner gap policy (RetainedStateCache): a real session gap is accepted only
    # when the DB predecessor is the retained candle; a skipped stored candle is rejected.
    gap_idx = next(i for i in range(len(df) - 1, 1, -1) if df.Date.iloc[i] - df.Date.iloc[i - 1] > pd.Timedelta(minutes=5))
    prev = canonical_candle(df.iloc[gap_idx - 1].to_dict())
    entry = RetainedEntry("fp", prev["Date"], engine, WARMUP, candle_fingerprint(prev), {}, dict(prev))
    cache = RetainedStateCache()
    cache._entries["d"] = entry
    nxt_time = canonical_candle(df.iloc[gap_idx].to_dict())["Date"]
    res["session_gap_accepted_by_runner"] = cache.get_for_next_candle(
        "d", fingerprint="fp", last_processed=prev["Date"], next_candle_time=nxt_time,
        timeframe_seconds=300, previous_candle=df.iloc[gap_idx - 1].to_dict()) is not None
    cache._entries["d"] = entry
    skipped = df.iloc[gap_idx + 3].to_dict()
    res["skipped_stored_candle_rejected_by_runner"] = cache.get_for_next_candle(
        "d", fingerprint="fp", last_processed=prev["Date"],
        next_candle_time=canonical_candle(df.iloc[gap_idx + 4].to_dict())["Date"],
        timeframe_seconds=300, previous_candle=skipped) is None
    return res


def as_of_prefix_check(source, df, A, r, ref_row, params):
    """ORIGINAL code on prefix [A, r]: no future candle exists."""
    out = original_generate(source, df.iloc[A:r + 1], params)
    got = out.iloc[-1].to_dict()
    return not same(got, ref_row), {k: norm(k, got[k]) for k in KEYS}


def selection_checks(source: str, db_params: dict, cls) -> dict[str, Any]:
    from app.core.config import settings
    from app.services.live.incremental_adapter_registry import adapter_required_hold, select_registered_adapter
    from app.services.live.pinned_native_runtimes import native_mode_permitted
    from app.services.live.retained_strategy_state import is_opted_in
    out: dict[str, Any] = {}
    sel = select_registered_adapter(settings=settings, source_code=source, mode="DEMO", instrument="GBPUSD.X",
                                    timeframe_seconds=300, required_history_bars=WARMUP)
    out["registry_reason"] = sel.reason
    out["registry_adapter_none"] = sel.strategy_class is None
    out["opted_in_current_db_params"] = is_opted_in(cls, db_params, global_enabled=bool(settings.live_incremental_enabled))
    out["demo_full_history_fallback_when_not_selected"] = not adapter_required_hold(
        settings, mode="DEMO", instrument="GBPUSD.X", execute=True, incremental_selected=False)
    out["effective_settings"] = {k: getattr(settings, k, None) for k in (
        "live_incremental_enabled", "live_incremental_adapter_enabled", "live_incremental_monitor_only",
        "live_incremental_no_live_full_history", "live_incremental_require_adapter_instruments")}
    out["native_mode_scope"] = {m: native_mode_permitted(cls, {"live_incremental_extended_parity_report": {
        "approved_modes": ["DEMO", "PAPER"]}}, m) for m in ("DEMO", "PAPER", "LIVE")}
    return out


def pick_start(source, df, P, L, S, params, *, want_gap=False) -> int:
    """Choose a stream start s >= P+160K inside [P+160K, P+160K+L) with the most active rows."""
    lo, hi = P + WARMUP, min(P + WARMUP + L, len(df) - 2)
    if want_gap:
        gaps = [i for i in range(lo + S // 2, hi - S // 2) if df.Date.iloc[i] - df.Date.iloc[i - 1] > pd.Timedelta(minutes=5)]
        if not gaps:
            raise SystemExit("no session gap in the requested gap window")
        return gaps[0] - S // 2
    scan = original_generate(source, df.iloc[P:hi], params)
    act = active_mask(scan.iloc[WARMUP:]).astype(int)
    csum = np.r_[0, np.cumsum(act)]
    best = max(range(0, max(1, len(act) - S), 6), key=lambda j: csum[min(j + S, len(act))] - csum[j])
    return lo + best


# ----------------------------------------------------------------- main
async def _load_strategy(strategy_id: str):
    from sqlalchemy import select
    from app.db.models import Strategy
    from app.db.session import async_session
    async with async_session() as db:
        s = (await db.execute(select(Strategy).where(Strategy.id == strategy_id))).scalar_one_or_none()
        if s is None:
            raise SystemExit("Strategy not found")
        data = {"id": s.id, "name": s.name, "parameters": deepcopy(s.parameters or {}), "visibility": s.visibility}
    await _dispose_engine()
    return data


async def _persist(strategy_id: str, source_sha: str, report: dict, approve: bool) -> None:
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified
    from app.db.models import Strategy
    from app.db.session import async_session
    from strategies import gbpusd_v111_native_runtime as rt
    async with async_session() as db:
        s = (await db.execute(select(Strategy).where(Strategy.id == strategy_id).with_for_update(of=Strategy))).scalar_one_or_none()
        if s is None:
            raise RuntimeError("Strategy disappeared before write")
        params = deepcopy(s.parameters if isinstance(s.parameters, dict) else {})
        if _sha(params.get("source_code") or "") != source_sha or source_sha != rt.SOURCE_SHA256:
            raise RuntimeError("Saved DB source SHA changed during parity; refusing write")
        final = json_safe(report)
        json.dumps(final, allow_nan=False)  # PostgreSQL JSONB rejects NaN/Infinity
        final["orders_approved"] = False
        if approve:
            if not (report.get("passed") is True and report.get("approval_eligible") is True):
                raise RuntimeError("Report not approval-eligible; database flags NOT changed")
            final.update(approval_status="APPROVED", approved_at=datetime.now(timezone.utc).isoformat(),
                         approval_write_performed=True)
            params.update(live_incremental_enabled=True, live_incremental_parity_verified=True,
                          live_incremental_extended_parity_verified=True,
                          live_incremental_approved_source_sha256=source_sha)
        else:
            final.update(approval_status="NOT_APPROVED", approval_write_performed=False,
                         approval_recorded_at=datetime.now(timezone.utc).isoformat())
            params.update(live_incremental_enabled=False, live_incremental_parity_verified=False,
                          live_incremental_extended_parity_verified=False)
            params.pop("live_incremental_approved_source_sha256", None)
        params["live_incremental_extended_parity_report"] = final
        s.parameters = params
        flag_modified(s, "parameters")
        await db.commit()
    await _dispose_engine()


def run(args) -> dict:
    from app.services.dynamic_strategy_loader import extract_dynamic_strategy_params, load_dynamic_strategy_class
    from app.services.live.execution_policy import GBPUSD_V111_REPORT_SCHEMA, GBPUSD_V111_REQUIRED_GATES
    from app.services.live.pinned_native_runtimes import pinned_runtime_for_source
    from strategies import gbpusd_v111_native_runtime as rt

    log = lambda *a: print(*a, flush=True)  # noqa: E731
    strat = asyncio.run(_load_strategy(args.strategy_id))
    source = str(strat["parameters"].get("source_code") or "")
    source_sha = _sha(source)
    gates: dict[str, bool] = {"source_sha_present": bool(source) and source_sha == rt.SOURCE_SHA256}
    if not gates["source_sha_present"]:
        raise SystemExit("DB source is not the pinned GBPUSD V11.1 source")
    if args.source_file:
        with open(args.source_file, encoding="utf-8") as fh:
            gates["source_sha_present"] &= _sha(fh.read()) == source_sha
    params = extract_dynamic_strategy_params(strat["parameters"])
    df = load_csv(args.csv)
    report: dict[str, Any] = {"schema": GBPUSD_V111_REPORT_SCHEMA, "strategy_id": strat["id"],
                              "strategy_name": strat["name"], "source_sha256": source_sha,
                              "runtime_version": rt.VERSION, "window_bars": rt.DEFAULT_WINDOW_BARS,
                              "warmup_bars": WARMUP, "approved_modes": ["DEMO", "PAPER"],
                              "reference_semantics": "original generate() over the same stored candles from the "
                                                     "engine warmup start through the decision candle (+1 real next candle)",
                              "market_data_source": {"kind": "csv", "path": args.csv, "rows": len(df),
                                                     "first": str(df.Date.iloc[0]), "last": str(df.Date.iloc[-1]),
                                                     "data_sha256": data_sha256(df)},
                              "started_at": datetime.now(timezone.utc).isoformat()}
    cls = load_dynamic_strategy_class(source)
    pinned = pinned_runtime_for_source(source)
    gates["pinned_native_runtime_selected"] = pinned is not None and getattr(cls, "VERSION", "") == rt.VERSION
    gates["dynamic_native_loader_passed"] = bool(getattr(cls, "LIVE_INCREMENTAL_NATIVE", False)) and all(
        callable(getattr(cls, m, None)) for m in ("start_live_incremental", "on_closed_candle", "snapshot", "restore"))
    report["selection"] = selection_checks(source, strat["parameters"], cls)
    log("selection", json.dumps(report["selection"], default=str))

    # Original generate() unchanged: inherited untouched + identical output on a 160K slice.
    gen_inherited = all("generate" not in vars(k) for k in cls.__mro__[:2])
    sl = df.iloc[-WARMUP:].reset_index(drop=True)

    def _native_generate():
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with Clock() as c_gen:
                out = ledger(cls(sl, **params).generate())
        return out, c_gen.s

    native_led, gen_s = isolated(_native_generate, "generate_native_160k")
    raw_led = isolated(lambda: ledger(original_generate(source, sl, params)), "generate_raw_160k")
    gates["original_generate_unchanged"] = gen_inherited and native_led.equals(raw_led)
    report["full_history_generate_160k_seconds"] = round(gen_s, 2)
    del native_led, raw_led, sl
    gc.collect()
    log("original_generate_unchanged", gates["original_generate_unchanged"])

    windows, prefix_checks, all_rows, times, inits, init_diffs = [], [], [], [], [], []
    ledger_ok, restores_ok, dup_ok, gaps, negative = True, True, True, 0, {}
    plan = [(int(p), False) for p in args.eras.split(",")] + [(int(args.gap_era), True)]
    for n_w, (P, want_gap) in enumerate(plan):
        s = isolated(lambda: pick_start(source, df, P, args.scan_bars, args.stream_bars, params, want_gap=want_gap),
                     f"era{P}_pick")
        A = s - WARMUP
        last_window = n_w == len(plan) - 1
        res = isolated(lambda: stream(cls, df, source, A, s, args.stream_bars, params,
                                      restore_every=args.restore_every, duplicate_at=args.stream_bars // 2,
                                      negative=last_window, log=log), f"era{P}_window")
        rows = res["rows"]
        all_rows += rows
        times += res["times"]
        inits.append(res["init_seconds"])
        init_diffs.append(res["init_diff"])
        gaps += res["session_gaps"]
        restores_ok &= res["restores"] >= 1
        dup_ok &= bool(res["duplicate_ok"])
        if res["negative"]:
            negative = res["negative"]
        eng_trades, ref_trades = isolated(lambda: (trade_ledger(df, s, [r["engine"] for r in rows]),
                                                   trade_ledger(df, s, [r["reference"] for r in rows])),
                                          f"era{P}_trade_ledger")
        ledger_ok &= eng_trades == ref_trades
        windows.append({"era_start": P, "warmup_start": A, "first": str(df.Date.iloc[s]),
                        "last": str(df.Date.iloc[s + len(rows) - 1]), "bars": len(rows),
                        "active_rows": sum(r["active"] for r in rows),
                        "buy_rows": sum(r["reference"]["Position"] == 1 for r in rows),
                        "sell_rows": sum(r["reference"]["Position"] == -1 for r in rows),
                        "mismatches": sum(bool(r["diff"]) for r in rows), "init_parity": not res["init_diff"],
                        "trades": len(eng_trades), "trade_ledger_equal": eng_trades == ref_trades,
                        "restores": res["restores"], "session_gaps": res["session_gaps"],
                        "initialize_seconds": round(res["init_seconds"], 1),
                        "avg_bar_seconds": round(float(np.mean(res["times"])), 3)})
        log("window", json.dumps(windows[-1]))
        sig = next((r for r in rows if r["reference"]["Position"] != 0), None) or next((r for r in rows if r["active"]), None)
        if sig is not None:
            ok, got = isolated(lambda: as_of_prefix_check(source, df, A, sig["index"], sig["reference"], params),
                               f"era{P}_prefix")
            prefix_checks.append({"index": sig["index"], "date": sig["date"], "equal": ok,
                                  "reference": sig["reference"], "prefix": got})
            log("as_of_prefix", json.dumps(prefix_checks[-1], default=str))
        gc.collect()
    report["negative_checks"] = negative
    log("negative", json.dumps(negative))
    mismatches = [r for r in all_rows if r["diff"]]
    directions = {r["reference"]["Position"] for r in all_rows}
    t = np.asarray(times)
    report.update({
        "windows": len(windows), "window_details": windows,
        "tested_bars": len(all_rows), "active_rows_tested": sum(r["active"] for r in all_rows),
        "buy_rows": sum(r["reference"]["Position"] == 1 for r in all_rows),
        "sell_rows": sum(r["reference"]["Position"] == -1 for r in all_rows),
        "veto_rows": sum(r["reference"]["Position"] == 0 and bool(r["reference"]["signal_reason"]) for r in all_rows),
        "peak_phase_rss_mb": round(max(PEAK_RSS_MB or [0.0]), 1),
        "mismatch_count": len(mismatches) + sum(bool(d) for d in init_diffs), "mismatches": mismatches[:25],
        "as_of_prefix_checks": prefix_checks, "session_gaps_streamed": gaps,
        "performance": {"avg_bar_seconds": round(float(t.mean()), 3), "p95_bar_seconds": round(float(np.percentile(t, 95)), 3),
                        "max_bar_seconds": round(float(t.max()), 3), "avg_initialize_seconds": round(float(np.mean(inits)), 1),
                        "full_history_generate_160k_seconds": report["full_history_generate_160k_seconds"]},
    })
    neg = negative
    gates.update({
        "warmup_160000_passed": bool(neg.get("warmup_159999_rejected")) and bool(neg.get("warmup_160001_rejected"))
        and len(inits) > 0 and not any(init_diffs),
        "chronological_extended_windows_passed": len(windows) >= 4 and all(w["mismatches"] == 0 and w["init_parity"] for w in windows),
        "signal_parity_zero_mismatches": not mismatches and not any(init_diffs) and directions == {-1, 0, 1},
        "trade_ledger_parity_passed": ledger_ok,
        "as_of_prefix_no_lookahead_passed": bool(prefix_checks) and all(p["equal"] for p in prefix_checks),
        "snapshot_restore_passed": restores_ok and bool(neg.get("tampered_checkpoint_rejected"))
        and bool(neg.get("parameter_mismatch_rejected")) and bool(neg.get("window_mismatch_rejected")),
        "duplicate_idempotency_passed": dup_ok and bool(neg.get("revised_ohlcv_rejected_and_invalidated")),
        "gap_handling_passed": gaps > 0 and bool(neg.get("out_of_order_rejected"))
        and bool(neg.get("session_gap_accepted_by_runner")) and bool(neg.get("skipped_stored_candle_rejected_by_runner")),
        "per_candle_performance_passed": float(t.mean()) <= args.max_avg_bar_seconds and float(t.max()) <= args.max_bar_seconds,
    })
    sel = report["selection"]
    gates["dynamic_native_loader_passed"] &= sel["registry_adapter_none"] and sel["demo_full_history_fallback_when_not_selected"] \
        and sel["native_mode_scope"] == {"DEMO": True, "PAPER": True, "LIVE": False}
    report["gates"] = gates
    report["passed"] = all(gates.get(k) is True for k in GBPUSD_V111_REQUIRED_GATES) and not mismatches
    report["approval_eligible"] = report["passed"]
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    return report


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy-id", required=True)
    p.add_argument("--csv", required=True)
    p.add_argument("--source-file", default=None)
    p.add_argument("--eras", default="0,90000,180000,270000", help="warmup-region starts of the chronological windows")
    p.add_argument("--gap-era", default="265000", help="warmup-region start of the weekend-gap window")
    p.add_argument("--scan-bars", type=int, default=3000)
    p.add_argument("--stream-bars", type=int, default=96)
    p.add_argument("--restore-every", type=int, default=24)
    p.add_argument("--max-avg-bar-seconds", type=float, default=15.0)
    p.add_argument("--max-bar-seconds", type=float, default=60.0)
    p.add_argument("--report-file", default=None)
    p.add_argument("--approve-on-pass", action="store_true")
    p.add_argument("--persist-report", action="store_true")
    args = p.parse_args()
    report = run(args)
    text = json.dumps(json_safe(report), indent=1, default=str, allow_nan=False)
    if args.report_file:
        with open(args.report_file, "w", encoding="utf-8") as fh:
            fh.write(text)
    print("REPORT", json.dumps({k: report[k] for k in ("passed", "approval_eligible", "tested_bars", "mismatch_count",
                                                       "windows", "gates", "performance")}, default=str), flush=True)
    if args.approve_on_pass and report["passed"]:
        asyncio.run(_persist(args.strategy_id, report["source_sha256"], report, approve=True))
        print("APPROVAL_WRITTEN", report["source_sha256"], flush=True)
    elif args.approve_on_pass or args.persist_report:
        asyncio.run(_persist(args.strategy_id, report["source_sha256"], report, approve=False))
        print("REPORT_PERSISTED_NOT_APPROVED", flush=True)
    sys.exit(0 if report["passed"] else 2)


if __name__ == "__main__":
    main()

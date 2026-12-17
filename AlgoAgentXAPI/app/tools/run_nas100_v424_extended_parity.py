"""NAS100 M5 V4.24 native-incremental extended parity + DB approval workflow.

Run inside Docker (API image).  Read-only unless ``--approve-on-pass`` (or
``--persist-report``) is given; approval is written only for the exact DB
strategy whose saved source matches the pinned V4.24 SHA, under row locks, and
only when every gate passes with zero mismatches.

Reference = the ORIGINAL, unmodified V4.24 ``generate()`` over long history
tiles of the supplied NAS100 M5 dataset (each tested row has >= 80,000 prior
candles and a real next candle).  Engine = the class returned by the real
dynamic loader for the DB source, initialized with exactly 80,000 candles and
fed one closed candle at a time.

Two candidate kinds, chosen by the candidate source SHA:

* pinned      - the platform V4.24 DB source (lifecycle from the pinned runtime).
* standalone  - a single-file V4.24 strategy with its own lifecycle.  The reference
  is still the ORIGINAL V4.24 source (``--reference-source-file``, SHA-checked).
  "pinned runtime selected" is replaced by "standalone native lifecycle selected":
  loaded through the generic bridge from its own source, numpy/pandas imports only,
  and the V4.24 pinned runtime never imported in this process.  Every other gate is
  the same, and generate() must also equal the original on every reference tile.

A standalone candidate can be proven before it is saved (``--source-file`` with
``--candidate-from-file``: no database access), then approved with
``--approve-from-report`` once the DB row holds exactly that source.
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import hashlib
import json
import math
import os
import sys
import time
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

KEYS = ("Position", "strategy_stop_loss", "strategy_target", "signal_reason")
WARMUP = 80_000
CANDLES = ("Open", "High", "Low", "Close", "Volume")
ORIGINAL_SOURCE_SHA256 = "e90e05b0722d834ba8708af6fdcbea58b806a319f77a37b971d8c2a376e0d5b1"
PINNED_MODULE = "strategies.nas100_v424_native_runtime"


# ----------------------------------------------------------------- helpers
def _sha(source: str) -> str:
    return hashlib.sha256(str(source or "").strip().encode("utf-8")).hexdigest()


def load_csv(path: str) -> pd.DataFrame:
    raw = pd.read_csv(path)
    df = pd.DataFrame({"Date": pd.to_datetime(raw["timestamp"], utc=True),
                       **{c.title(): raw[c].astype(float) for c in ("open", "high", "low", "close", "volume")}})
    return df.sort_values("Date").drop_duplicates("Date", keep="last").reset_index(drop=True)


def data_sha256(df: pd.DataFrame) -> str:
    h = hashlib.sha256()
    h.update(df["Date"].astype("int64").to_numpy().tobytes())
    for c in ("Open", "High", "Low", "Close", "Volume"):
        h.update(np.ascontiguousarray(df[c].to_numpy(float)).tobytes())
    return h.hexdigest()


def norm(key: str, value: Any) -> Any:
    if key == "Position":
        return 0 if value is None or (isinstance(value, float) and math.isnan(value)) else int(value)
    if key == "signal_reason":
        return "" if value is None or (not isinstance(value, str) and pd.isna(value)) else str(value)
    return None if value is None or pd.isna(value) else float(value)


def same(a: dict, b: dict, prefix: str = "") -> list[str]:
    return [k for k in KEYS if norm(k, a[k]) != norm(k, b[prefix + k])]


def ledger(frame: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame({k: [norm(k, v) for v in frame[k].tolist()] for k in KEYS})


PEAK_RSS_MB: list[float] = []


def isolated(fn, label: str = ""):
    """Run ``fn()`` in a forked child and return its (pickled) result.

    Bounded memory without weakening any check: each heavy phase (80K
    generate(), one engine stream, a prefix replay) gets a fresh copy-on-write
    process whose heap is released when it exits, so peak RSS is one phase
    instead of the fragmented sum of all phases.  An OOM-killed or failing child
    raises in the parent - a phase can never be silently skipped.
    """
    import pickle
    import resource
    import traceback
    sys.stdout.flush()
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:  # child
        os.close(r)
        try:
            payload = pickle.dumps(("ok", fn(), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))
        except BaseException as exc:  # noqa: BLE001 - reported to the parent verbatim
            payload = pickle.dumps(("err", f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}", 0.0))
        sys.stdout.flush()
        with os.fdopen(w, "wb") as fh:
            fh.write(payload)
        os._exit(0)
    os.close(w)
    with os.fdopen(r, "rb") as fh:
        data = fh.read()
    _, status = os.waitpid(pid, 0)
    if not data or not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
        raise RuntimeError(f"isolated phase {label!r} died (status={status}; OOM-killed?)")
    kind, value, rss = pickle.loads(data)
    if kind != "ok":
        raise RuntimeError(f"isolated phase {label!r} failed: {value}")
    PEAK_RSS_MB.append(rss)
    print(f"phase {label} peak_rss_mb={rss:.0f}", flush=True)
    return value


class Clock:
    def __enter__(self):
        self.t = time.perf_counter()
        return self

    def __exit__(self, *exc):
        self.s = time.perf_counter() - self.t


# ------------------------------------------------------------- candidate kinds
def is_pinned(source: str) -> bool:
    return _sha(source) == ORIGINAL_SOURCE_SHA256


def native_state(engine):
    """Retained state of either candidate kind (None = invalidated)."""
    return engine._nas100_state if hasattr(engine, "_nas100_state") else engine._native


def rule_namespace(engine) -> dict:
    """Module namespace holding the V4.24 rules, used only to OBSERVE the V4.22 parent row."""
    if hasattr(engine, "_nas100_state"):
        return next(k for k in type(engine).__mro__ if k.__name__ == "Strategy").generate.__globals__
    return engine._eval()._ns


def dropped_plumbing(source: str) -> list[dict[str, Any]]:
    """Calls that forget the per-instance warmup gate / EWM tracker of a helper.

    Full-history generate() hides such a call (its gate is 80,000 anyway); in the
    bounded live window it silently disables a rule layer. This found a V4.20 veto
    that never ran live, so any hit rejects the source.
    """
    import ast
    names = ("_nas100_warmup", "_nas100_tracker")
    tree, needs, missing = ast.parse(source), {}, []
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    for fn in functions:
        args = {a.arg for a in fn.args.args + fn.args.kwonlyargs}
        needs.setdefault(fn.name, set()).update(n for n in names if n in args)
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        callee = getattr(call.func, "id", getattr(call.func, "attr", None))
        lost = needs.get(callee, set()) - {k.arg for k in call.keywords}
        if lost:
            missing.append({"line": call.lineno, "callee": callee, "missing": sorted(lost)})
    return missing


def standalone_contract(source: str, cls: type) -> dict[str, Any]:
    """Counterpart of the pinned-runtime check for a self-contained source."""
    import ast
    from app.services.live.pinned_native_runtimes import pinned_runtime_for_source
    from app.services.live.universal_incremental import inspect_incremental_source
    protocol = inspect_incremental_source(source)
    roots = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            roots.add("." * node.level + (node.module or "").split(".")[0])
    defined = [k for k in cls.__mro__[1:] if k is not object]
    checks = {
        "no_pinned_runtime_for_source": pinned_runtime_for_source(source) is None,
        "protocol_compatible": protocol.get("compatible") is True and protocol.get("entrypoint") == "Strategy",
        "protocol_sha_is_candidate": protocol.get("sha256") == _sha(source),
        "no_dropped_gate_or_tracker_argument": not dropped_plumbing(source),
        "imports_numpy_pandas_only": roots <= {"__future__", "numpy", "pandas"},
        "generic_bridge_class": cls.__qualname__.startswith("make_incremental_strategy_class.")
        and cls.__name__ == "Strategy_NativeIncremental",
        "all_bases_from_candidate_source": bool(defined) and all(k.__module__ == "dynamic_strategy" for k in defined),
        "lifecycle_defined_by_candidate": all(
            m in vars(cls.__mro__[1]) for m in ("generate", "initialize", "on_closed_bar", "snapshot", "restore")),
        "live_approved_flag_false": getattr(cls, "LIVE_APPROVED", None) is False,
        "pinned_runtime_not_imported": PINNED_MODULE not in sys.modules,
    }
    return {"checks": checks, "imports": sorted(roots), "passed": all(checks.values())}


# ------------------------------------------------------------- reference
def reference_tile(source: str, df: pd.DataFrame, start: int, length: int) -> pd.DataFrame:
    """ORIGINAL generate() over [start, start+length); V4.22 parent captured by observation only."""
    ns = {"__name__": "nas100_v424_reference"}
    from app.services.dynamic_strategy_loader import ALLOWED_BUILTINS, _safe_import
    builtins = dict(ALLOWED_BUILTINS)
    builtins["__import__"] = _safe_import
    ns.update({"__builtins__": builtins, "pd": pd, "np": np, "math": math})
    exec(compile(source.strip(), "<NAS100 V4.24 reference>", "exec"), ns, ns)
    captured = {}
    original = ns["nas424_filter_frozen_output"]

    def capture(baseline):
        captured["parent"] = ledger(baseline)
        return original(baseline)

    ns["nas424_filter_frozen_output"] = capture
    end = min(start + length, len(df))
    frame = df.iloc[start:end].reset_index(drop=True)
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        ref = ledger(ns["Strategy"](frame).generate())
    ref.insert(0, "Date", frame.Date.values)
    for k in KEYS:
        ref["parent_" + k] = captured["parent"][k].values
    ref.attrs["start"] = start
    return ref


# ------------------------------------------------------------- engine run
def make_engine(cls, df: pd.DataFrame, first: int, params: dict):
    warm = df.iloc[first - WARMUP:first].reset_index(drop=True)
    engine = cls(warm, **params)
    with Clock() as c:
        engine.initialize(warm, {"interface_version": 1})
    parent: dict = {}
    ns = rule_namespace(engine)
    original = ns["nas424_filter_frozen_output"]

    def capture(baseline, **kwargs):  # observation of the V4.22 parent decision row
        parent["row"] = baseline.iloc[-2][list(KEYS)].to_dict()
        return original(baseline, **kwargs)

    ns["nas424_filter_frozen_output"] = capture
    return engine, parent, c.s


def stream(cls, df, ref, first, n, params, *, restore_every=0, duplicate_at=None, log=print):
    A = int(ref.attrs["start"])
    engine, parent, init_s = make_engine(cls, df, first, params)
    rows, times, restores, dup_ok, gaps = [], [], 0, None, 0
    for i in range(n):
        idx = first + i
        r = idx - A
        if not (WARMUP <= r < len(ref) - 1):
            raise ValueError("streamed candle outside the reference's valid zone")
        if restore_every and i and i % restore_every == 0:
            snap = json.loads(json.dumps(engine.snapshot(), allow_nan=False))
            restored = cls(df.iloc[idx - 1:idx].reset_index(drop=True), **params)
            restored.restore(snap, {"interface_version": 1, "restored": True})
            if json.dumps(restored.snapshot(), sort_keys=True) != json.dumps(snap, sort_keys=True):
                raise ValueError("snapshot/restore round trip differs")
            ns_old = rule_namespace(engine)
            if not hasattr(engine, "_nas100_state"):
                restored._evaluator = engine._evaluator  # same compiled frozen namespace (parent capture)
            engine = restored
            restores += 1
            assert rule_namespace(engine) is ns_old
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
        exp = ref.iloc[r].to_dict()
        diff, pdiff = same(out, exp), same(parent["row"], exp, "parent_")
        rows.append({"index": idx, "date": str(exp["Date"]), "diff": diff, "parent_diff": pdiff,
                     "engine": {k: norm(k, out[k]) for k in KEYS}, "reference": {k: exp[k] for k in KEYS},
                     "active": bool(exp["Position"] != 0 or exp["signal_reason"])})
        if diff or pdiff:
            log(f"MISMATCH idx={idx} {exp['Date']} diff={diff} parent={pdiff}")
    return {"rows": rows, "times": times, "init_seconds": init_s, "restores": restores,
            "duplicate_ok": dup_ok, "session_gaps": gaps, "ewm_heads": len(native_state(engine).heads),
            "window_rows": len(native_state(engine).times), "pinned_runtime_loaded": PINNED_MODULE in sys.modules}


def trade_ledger(df: pd.DataFrame, first: int, signals: list[dict]) -> list[tuple]:
    """Score a signal sequence with the original AlgoAgentX backtest engine."""
    from engine.backtest_engine import BacktestParams, run_backtest_engine
    seg = df.iloc[first:first + len(signals) + 1].reset_index(drop=True)
    sig = pd.DataFrame(signals + [{"Position": 0, "strategy_stop_loss": None, "strategy_target": None,
                                   "signal_reason": ""}])
    frame = pd.concat([seg, sig[list(KEYS)]], axis=1)

    class Replay:
        def __init__(self, df, **kw):
            self.df = df

        def generate(self):
            return frame.copy()

    result = run_backtest_engine(seg, Replay, {}, BacktestParams(rr_ratio=3.0, use_strategy_sl_tp=True))
    return [(str(t.entry_datetime), str(t.exit_datetime), t.direction, round(float(t.entry_price), 6),
             round(float(t.exit_price), 6), str(getattr(t, "exit_reason", ""))) for t in result.trades]


def as_of_prefix_check(source, df, ref, r_idx):
    """ORIGINAL code on prefix [A, r] + one content-free pad: no future candle exists."""
    A = int(ref.attrs["start"])
    frame = df.iloc[A:r_idx + 1][["Date", *CANDLES]].reset_index(drop=True)
    close = float(frame.Close.iloc[-1])
    pad = {"Date": frame.Date.iloc[-1] + pd.Timedelta(minutes=5), "Open": close, "High": close, "Low": close,
           "Close": close, "Volume": 0.0}
    frame = pd.concat([frame, pd.DataFrame([pad])], ignore_index=True)
    ns = {"__name__": "nas100_v424_prefix"}
    exec(compile(source.strip(), "<prefix>", "exec"), ns, ns)
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        out = ns["Strategy"](frame).generate()
    got = {k: norm(k, out.iloc[-2][k]) for k in KEYS}
    return not same(got, ref.iloc[r_idx - A].to_dict()), got


# --------------------------------------------------------------- checks
def negative_checks(cls, df, first, params) -> dict[str, bool]:
    from app.services.live.retained_strategy_state import RetainedStateCache, RetainedEntry, candle_fingerprint, canonical_candle
    res = {}
    for n in (WARMUP - 1, WARMUP + 1):
        warm = df.iloc[first - n:first].reset_index(drop=True)
        try:
            cls(warm, **params).initialize(warm, {})
            res[f"warmup_{n}_rejected"] = False
        except ValueError:
            res[f"warmup_{n}_rejected"] = True
    engine, _, _ = make_engine(cls, df, first, params)
    engine.on_closed_candle(df.iloc[first].to_dict())
    snap = engine.snapshot()
    tampered = deepcopy(snap)
    tampered["state"]["count"] += 1
    try:
        cls(df.iloc[first:first + 1], **params).restore(tampered, {})
        res["tampered_checkpoint_rejected"] = False
    except ValueError:
        res["tampered_checkpoint_rejected"] = True
    other = dict(params, rr=9.0)
    try:
        cls(df.iloc[first:first + 1], **other).restore(snap, {})
        res["parameter_mismatch_rejected"] = False
    except (ValueError, TypeError):
        res["parameter_mismatch_rejected"] = True
    revised = df.iloc[first].to_dict()
    revised["Close"] = revised["Close"] + 0.25
    revised["High"] = max(revised["High"], revised["Close"])
    try:
        engine.on_closed_candle(revised)
        res["revised_ohlcv_rejected_and_invalidated"] = False
    except ValueError:
        res["revised_ohlcv_rejected_and_invalidated"] = native_state(engine) is None
    engine2, _, _ = make_engine(cls, df, first, params)
    engine2.on_closed_candle(df.iloc[first].to_dict())
    try:
        engine2.on_closed_candle(df.iloc[first - 1].to_dict())
        res["out_of_order_rejected"] = False
    except ValueError:
        res["out_of_order_rejected"] = native_state(engine2) is None
    # Runner gap policy (RetainedStateCache): a real session gap is accepted only
    # when the DB predecessor is the retained candle; a skipped stored candle is rejected.
    gap_idx = next(i for i in range(first + 2, len(df)) if df.Date.iloc[i] - df.Date.iloc[i - 1] > pd.Timedelta(minutes=5))
    prev = canonical_candle(df.iloc[gap_idx - 1].to_dict())
    entry = RetainedEntry("fp", prev["Date"], engine2 if native_state(engine2) else engine, WARMUP,
                          candle_fingerprint(prev), {}, dict(prev))

    class Strat:
        LIVE_INCREMENTAL_GAP_TOLERANT = True
    entry.strategy = Strat()
    cache = RetainedStateCache()
    cache._entries["d"] = entry
    nxt = canonical_candle(df.iloc[gap_idx].to_dict())["Date"]
    ok = cache.get_for_next_candle("d", fingerprint="fp", last_processed=prev["Date"], next_candle_time=nxt,
                                   timeframe_seconds=300, previous_candle=df.iloc[gap_idx - 1].to_dict()) is not None
    cache._entries["d"] = entry
    skipped = df.iloc[gap_idx + 3].to_dict()
    rejected = cache.get_for_next_candle("d", fingerprint="fp", last_processed=prev["Date"],
                                         next_candle_time=canonical_candle(df.iloc[gap_idx + 4].to_dict())["Date"],
                                         timeframe_seconds=300, previous_candle=skipped) is None
    res["session_gap_accepted_by_runner"] = ok
    res["skipped_stored_candle_rejected_by_runner"] = rejected
    return res


def selection_checks(source: str, db_params: dict, cls) -> dict[str, Any]:
    from app.core.config import settings
    from app.services.live.incremental_adapter_registry import adapter_required_hold, select_registered_adapter
    from app.services.live.pinned_native_runtimes import native_mode_permitted
    from app.services.live.retained_strategy_state import is_opted_in
    out: dict[str, Any] = {}
    sel = select_registered_adapter(settings=settings, source_code=source, mode="DEMO", instrument="NAS100",
                                    timeframe_seconds=300, required_history_bars=WARMUP)
    out["registry_reason"] = sel.reason
    out["registry_adapter_none"] = sel.strategy_class is None
    out["opted_in_current_db_params"] = is_opted_in(cls, db_params, global_enabled=bool(settings.live_incremental_enabled))
    out["demo_full_history_fallback_when_not_selected"] = not adapter_required_hold(
        settings, mode="DEMO", instrument="NAS100", execute=True, incremental_selected=False)
    out["live_hold_when_not_selected"] = adapter_required_hold(
        settings, mode="LIVE", instrument="NAS100", execute=True, incremental_selected=False)
    out["effective_settings"] = {k: getattr(settings, k, None) for k in (
        "live_incremental_enabled", "live_incremental_adapter_enabled", "live_incremental_monitor_only",
        "live_incremental_no_live_full_history", "live_incremental_require_adapter_instruments")}
    out["native_mode_scope"] = {m: native_mode_permitted(cls, {"live_incremental_extended_parity_report": {
        "approved_modes": ["DEMO", "PAPER"]}}, m) for m in ("DEMO", "PAPER", "LIVE")}
    return out


def pick_segment(ref: pd.DataFrame, n: int) -> int:
    active = ((ref.Position != 0) | (ref.signal_reason != "")).to_numpy().astype(int)
    lo, hi = WARMUP, len(ref) - 1 - n
    csum = np.r_[0, np.cumsum(active)]
    best = max(range(lo, hi, 12), key=lambda s: csum[s + n] - csum[s])
    return best


# ----------------------------------------------------------------- main
async def _load_strategy(strategy_id: str):
    from sqlalchemy import select
    from app.db.models import Strategy
    from app.db.session import async_session
    async with async_session() as db:
        s = (await db.execute(select(Strategy).where(Strategy.id == strategy_id))).scalar_one_or_none()
        if s is None:
            raise SystemExit("Strategy not found")
        data = {"id": s.id, "name": s.name, "parameters": deepcopy(s.parameters or {}),
                "is_deployable_demo": bool(s.is_deployable_demo), "visibility": s.visibility}
    await _dispose_engine()
    return data


async def _dispose_engine() -> None:
    """Close pooled connections in the loop that opened them (asyncio.run closes it next)."""
    from app.db import session as db_session
    engine = getattr(db_session, "engine", None) or getattr(db_session, "async_engine", None)
    if engine is not None:
        await engine.dispose()


def json_safe(value: Any) -> Any:
    """Deep copy with non-finite floats as None (JSONB has no NaN/Infinity)."""
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return float(value) if math.isfinite(float(value)) else None
    return deepcopy(value)


async def _persist(strategy_id: str, source_sha: str, report: dict, approve: bool) -> None:
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified
    from app.db.models import Strategy
    from app.db.session import async_session
    async with async_session() as db:
        s = (await db.execute(select(Strategy).where(Strategy.id == strategy_id).with_for_update(of=Strategy))).scalar_one_or_none()
        if s is None:
            raise RuntimeError("Strategy disappeared before write")
        params = deepcopy(s.parameters if isinstance(s.parameters, dict) else {})
        if _sha(params.get("source_code") or "") != source_sha:
            raise RuntimeError("Saved DB source SHA changed during parity; refusing write")
        final = json_safe(report)
        json.dumps(final, allow_nan=False)  # PostgreSQL JSONB rejects NaN/Infinity
        final["orders_approved"] = False
        if approve:
            if not (report.get("passed") is True and report.get("approval_eligible") is True):
                raise RuntimeError("Report not approval-eligible; database flags NOT changed")
            if is_pinned(str(params.get("source_code") or "")):
                if not s.is_deployable_demo:
                    raise RuntimeError("Strategy is not DEMO-deployable; refusing approval")
            else:  # owner-private strategy: same rule the live runner enforces on every run
                from app.services.live.owner_private_strategy import ineligibility_reason_db
                reason = await ineligibility_reason_db(db, s, s.created_by, "DEMO")
                if reason is not None:
                    raise RuntimeError(f"Strategy is not DEMO-deployable by its owner; refusing approval: {reason}")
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


def approval_contract(source: str) -> tuple[str, tuple[str, ...]]:
    """(report schema, required gates) of the candidate kind, from the platform policy registry."""
    from app.services.live import execution_policy as policy
    schema = policy.NAS100_V424_REPORT_SCHEMA if is_pinned(source) else policy.NAS100_V424_STANDALONE_REPORT_SCHEMA
    return schema, policy.NATIVE_APPROVAL_POLICIES[schema].required_gates


def run(args) -> dict:
    from app.services.dynamic_strategy_loader import extract_dynamic_strategy_params, load_dynamic_strategy_class
    from app.services.live.pinned_native_runtimes import pinned_runtime_for_source

    log = lambda *a: print(*a, flush=True)  # noqa: E731
    file_source = None
    if args.source_file:
        with open(args.source_file, encoding="utf-8") as fh:
            file_source = fh.read()
    if args.candidate_from_file:
        if not file_source or is_pinned(file_source):
            raise SystemExit("--candidate-from-file requires --source-file with a standalone (non-pinned) source")
        if args.approve_on_pass or args.persist_report:
            raise SystemExit("--candidate-from-file never writes; save the source, then use --approve-from-report")
        strat = {"id": args.strategy_id, "name": args.strategy_name, "parameters": {"source_code": file_source.strip()}}
    else:
        strat = asyncio.run(_load_strategy(args.strategy_id))
    source = str(strat["parameters"].get("source_code") or "")
    source_sha = _sha(source)
    pinned_kind = is_pinned(source)
    schema, required_gates = approval_contract(source)
    gates: dict[str, bool] = {"source_sha_present": bool(source)}
    if file_source is not None:
        gates["source_sha_present"] &= _sha(file_source) == source_sha
    reference_source = source
    if not pinned_kind:
        if not args.reference_source_file:
            raise SystemExit("A standalone candidate requires --reference-source-file (the original V4.24 source)")
        with open(args.reference_source_file, encoding="utf-8") as fh:
            reference_source = fh.read()
    if not is_pinned(reference_source):
        raise SystemExit("Reference is not the original NAS100 V4.24 source")
    params = extract_dynamic_strategy_params(strat["parameters"])
    df = load_csv(args.csv)
    cls = load_dynamic_strategy_class(source)
    report: dict[str, Any] = {"schema": schema, "strategy_id": strat["id"],
                              "strategy_name": strat["name"], "source_sha256": source_sha,
                              "candidate_kind": "pinned" if pinned_kind else "standalone",
                              "reference_source_sha256": _sha(reference_source),
                              "runtime_version": cls.VERSION, "window_bars": cls.WINDOW_BARS,
                              "approved_modes": ["DEMO", "PAPER"],
                              "market_data_source": {"kind": "csv", "path": args.csv, "rows": len(df),
                                                     "first": str(df.Date.iloc[0]), "last": str(df.Date.iloc[-1]),
                                                     "data_sha256": data_sha256(df)},
                              "started_at": datetime.now(timezone.utc).isoformat()}
    # Loader / selection
    if pinned_kind:
        from strategies import nas100_v424_native_runtime as rt
        pinned = pinned_runtime_for_source(source)
        gates["pinned_native_runtime_selected"] = pinned is not None and getattr(cls, "VERSION", "") == rt.VERSION
    else:
        report["standalone_contract"] = standalone_contract(source, cls)
        gates["standalone_native_lifecycle_selected"] = report["standalone_contract"]["passed"]
        log("standalone_contract", json.dumps(report["standalone_contract"]))
    gates["dynamic_native_loader_passed"] = bool(getattr(cls, "LIVE_INCREMENTAL_NATIVE", False)) and all(
        callable(getattr(cls, m, None)) for m in ("start_live_incremental", "on_closed_candle", "snapshot", "restore"))
    report["selection"] = selection_checks(source, strat["parameters"], cls)
    log("selection", json.dumps(report["selection"], default=str))
    # Original generate() unchanged: inherited untouched + identical output on an 80K slice.
    from app.services.dynamic_strategy_loader import _load_dynamic_strategy_class_cached  # noqa: F401
    # Pinned: the original generate() must be inherited untouched.  Standalone: it is a
    # different file, so it must reproduce the original output here AND on every tile below.
    gen_inherited = not pinned_kind or (all("generate" not in vars(k) for k in cls.__mro__[:2])
                                        and cls.__mro__[2].__name__ == "NAS100V424CombinedFilterResearch")
    sl = df.iloc[-WARMUP:].reset_index(drop=True)

    def _native_generate():
        with Clock() as c_gen:
            out = ledger(cls(sl, **params).generate())
        return out, c_gen.s

    def _raw_generate():
        raw_ns: dict = {"__name__": "raw"}
        exec(compile(reference_source.strip(), "<raw>", "exec"), raw_ns, raw_ns)
        return ledger(raw_ns["Strategy"](sl, **params).generate())

    native_led, gen_s = isolated(_native_generate, "generate_native_80k")
    raw_led = isolated(_raw_generate, "generate_raw_80k")
    gates["original_generate_unchanged"] = gen_inherited and native_led.equals(raw_led)
    report["full_history_generate_80k_seconds"] = round(gen_s, 2)
    del native_led, raw_led, sl
    gc.collect()
    log("original_generate_unchanged", gates["original_generate_unchanged"])

    windows, targets, prefix_checks, all_rows, times, inits = [], [], [], [], [], []
    ledger_ok, restores_ok, dup_ok, gaps = True, True, True, 0
    tile_generate, runtime_flags = [], []
    reachable_labels: set[str] = set()
    for tile in map(int, args.tiles.split(",")):
        cached = f"{args.ref_dir}/reftile_{tile}_{min(tile + args.tile_length, len(df))}.pkl" if args.ref_dir else None
        with Clock() as c:
            if cached and os.path.exists(cached):
                ref = pd.read_pickle(cached)  # produced by the same original generate() (make_reference.py)
                if int(ref.attrs.get("start", -1)) != tile or not ref.Date.equals(
                        pd.Series(df.Date.iloc[tile:tile + len(ref)].values, name="Date")):
                    raise SystemExit(f"cached reference {cached} does not match the dataset")
            else:
                ref = isolated(lambda: reference_tile(reference_source, df, tile, args.tile_length), f"tile{tile}_reference")
        log(f"tile {tile}: reference {c.s:.0f}s rows={len(ref)}")
        if not pinned_kind:
            def _tile_generate():
                led = ledger(cls(df.iloc[tile:tile + len(ref)].reset_index(drop=True), **params).generate())
                return {k: sum(norm(k, a) != norm(k, b) for a, b in zip(led[k], ref[k])) for k in KEYS}
            diff = isolated(_tile_generate, f"tile{tile}_candidate_generate")
            tile_generate.append({"tile": tile, "rows": len(ref), "rows_after_warmup": len(ref) - WARMUP,
                                  "mismatches_by_field": diff})
            gates["original_generate_unchanged"] &= not any(diff.values())
            log("tile_generate", json.dumps(tile_generate[-1]))
        first = tile + pick_segment(ref, args.stream_bars)
        res = isolated(lambda: stream(cls, df, ref, first, args.stream_bars, params, restore_every=args.restore_every,
                                      duplicate_at=args.stream_bars // 2, log=log), f"tile{tile}_window")
        rows = res["rows"]
        runtime_flags.append((res["ewm_heads"], res["window_rows"], res["pinned_runtime_loaded"]))
        all_rows += rows
        times += res["times"]
        inits.append(res["init_seconds"])
        gaps += res["session_gaps"]
        restores_ok &= res["restores"] >= 1
        dup_ok &= bool(res["duplicate_ok"])
        eng_trades, ref_trades = isolated(lambda: (trade_ledger(df, first, [r["engine"] for r in rows]),
                                                   trade_ledger(df, first, [r["reference"] for r in rows])),
                                          f"tile{tile}_trade_ledger")
        ledger_ok &= eng_trades == ref_trades
        windows.append({"tile": tile, "first": str(df.Date.iloc[first]), "last": str(df.Date.iloc[first + len(rows) - 1]),
                        "bars": len(rows), "active_rows": sum(r["active"] for r in rows),
                        "mismatches": sum(bool(r["diff"] or r["parent_diff"]) for r in rows),
                        "trades": len(eng_trades), "trade_ledger_equal": eng_trades == ref_trades,
                        "restores": res["restores"], "session_gaps": res["session_gaps"]})
        log("window", json.dumps(windows[-1]))
        # Signal-targeted streams outside the contiguous window (BUY, SELL and veto rows).
        A = tile
        valid = ref.iloc[WARMUP + 2:len(ref) - 2]
        used = set(range(first, first + len(rows)))
        cand = [A + i for i in valid.index if (A + i) not in used and
                (valid.Position[i] != 0 or valid.signal_reason[i].startswith(("NAS100_V4_24", "NAS100_V4_22")))]
        picks = []
        for want in (1, -1):
            picks += [i for i in cand if ref.Position[i - A] == want][:max(1, args.targets_per_tile // 3)]
        picks += [i for i in cand if ref.Position[i - A] == 0][:max(1, args.targets_per_tile // 3)]
        if not pinned_kind:
            # Standalone: every rule label the tile can reach is streamed at least once.
            reachable = valid.signal_reason[valid.signal_reason != ""]
            reachable_labels |= set(reachable)
            seen = {r["reference"]["signal_reason"] for r in all_rows} | {ref.signal_reason[i - A] for i in picks}
            picks += [A + int(i) for i in reachable.drop_duplicates().index if reachable[i] not in seen]
        for idx in sorted(set(picks)):
            t = isolated(lambda: stream(cls, df, ref, idx - 1, 3, params, log=log), f"tile{tile}_target{idx}")
            all_rows += t["rows"]
            times += t["times"]
            inits.append(t["init_seconds"])
            targets.append({"index": idx, "date": str(df.Date.iloc[idx]), "reference": {k: norm(k, ref.iloc[idx - A][k]) for k in KEYS},
                            "mismatches": sum(bool(r["diff"] or r["parent_diff"]) for r in t["rows"])})
            log("target", json.dumps(targets[-1], default=str))
        # Real market-session gap (daily break / weekend) streamed natively.
        dates = df.Date.iloc[A + WARMUP + 4:A + len(ref) - 6]
        gap_at = next((i for i in dates.index[1:] if dates[i] - dates[i - 1] > pd.Timedelta(minutes=5)), None)
        if gap_at is not None:
            g = isolated(lambda: stream(cls, df, ref, gap_at - 3, 6, params, restore_every=3, log=log),
                         f"tile{tile}_gap{gap_at}")
            all_rows += g["rows"]
            times += g["times"]
            inits.append(g["init_seconds"])
            gaps += g["session_gaps"]
            targets.append({"index": int(gap_at), "date": str(df.Date.iloc[gap_at]), "kind": "session_gap",
                            "gap_minutes": (df.Date.iloc[gap_at] - df.Date.iloc[gap_at - 1]).total_seconds() / 60,
                            "mismatches": sum(bool(r["diff"] or r["parent_diff"]) for r in g["rows"])})
            log("target", json.dumps(targets[-1], default=str))
        sig_rows = [i for i in picks if ref.Position[i - A] != 0]
        if sig_rows:
            ok, got = isolated(lambda: as_of_prefix_check(reference_source, df, ref, sig_rows[0]), f"tile{tile}_prefix")
            prefix_checks.append({"index": sig_rows[0], "date": str(df.Date.iloc[sig_rows[0]]), "equal": ok})
            log("as_of_prefix", json.dumps(prefix_checks[-1]))
        del ref
        gc.collect()
    report["negative_checks"] = isolated(lambda: negative_checks(cls, df, len(df) - 2000, params), "negative_checks")
    log("negative", json.dumps(report["negative_checks"]))
    mismatches = [r for r in all_rows if r["diff"] or r["parent_diff"]]
    directions = {r["reference"]["Position"] for r in all_rows}
    t = np.asarray(times)
    report.update({
        "windows": len(windows), "window_details": windows, "targets": targets,
        "tested_bars": len(all_rows), "active_rows_tested": sum(r["active"] for r in all_rows),
        "buy_rows": sum(r["reference"]["Position"] == 1 for r in all_rows),
        "sell_rows": sum(r["reference"]["Position"] == -1 for r in all_rows),
        "veto_rows": sum(r["reference"]["signal_reason"].startswith(("NAS100_V4_24", "NAS100_V4_22")) for r in all_rows),
        "peak_phase_rss_mb": round(max(PEAK_RSS_MB or [0.0]), 1),
        "mismatch_count": len(mismatches), "mismatches": mismatches[:25],
        "as_of_prefix_checks": prefix_checks, "session_gaps_streamed": gaps,
        "performance": {"avg_bar_seconds": round(float(t.mean()), 3), "p95_bar_seconds": round(float(np.percentile(t, 95)), 3),
                        "max_bar_seconds": round(float(t.max()), 3), "avg_initialize_seconds": round(float(np.mean(inits)), 1),
                        "full_history_generate_80k_seconds": report["full_history_generate_80k_seconds"]},
    })
    neg = report["negative_checks"]
    gates.update({
        "warmup_80000_passed": neg["warmup_79999_rejected"] and neg["warmup_80001_rejected"] and len(inits) > 0,
        "parent_v422_parity_passed": not any(r["parent_diff"] for r in all_rows),
        "chronological_extended_windows_passed": len(windows) >= 4 and all(w["mismatches"] == 0 for w in windows),
        "signal_parity_zero_mismatches": not mismatches and directions == {-1, 0, 1},
        "trade_ledger_parity_passed": ledger_ok,
        "as_of_prefix_no_lookahead_passed": bool(prefix_checks) and all(p["equal"] for p in prefix_checks),
        "snapshot_restore_passed": restores_ok and neg["tampered_checkpoint_rejected"] and neg["parameter_mismatch_rejected"],
        "duplicate_idempotency_passed": dup_ok and neg["revised_ohlcv_rejected_and_invalidated"],
        "gap_handling_passed": gaps > 0 and neg["out_of_order_rejected"] and neg["session_gap_accepted_by_runner"]
        and neg["skipped_stored_candle_rejected_by_runner"],
        "per_candle_performance_passed": float(t.mean()) <= args.max_avg_bar_seconds and float(t.max()) <= args.max_bar_seconds,
    })
    if not pinned_kind:
        tested_labels = {r["reference"]["signal_reason"] for r in all_rows} - {""}
        report["rule_label_coverage"] = {"reachable": len(reachable_labels), "tested": len(tested_labels),
                                         "untested": sorted(reachable_labels - tested_labels)}
        gates["signal_parity_zero_mismatches"] &= not report["rule_label_coverage"]["untested"]
    report["retained_ewm_heads"] = sorted({f[0] for f in runtime_flags})
    report["retained_window_rows"] = sorted({f[1] for f in runtime_flags})
    if not pinned_kind:
        report["candidate_generate_tiles"] = tile_generate
        report["pinned_runtime_imported"] = PINNED_MODULE in sys.modules or any(f[2] for f in runtime_flags)
        gates["standalone_native_lifecycle_selected"] &= not report["pinned_runtime_imported"]
    sel = report["selection"]
    gates["dynamic_native_loader_passed"] &= sel["registry_adapter_none"] and sel["demo_full_history_fallback_when_not_selected"] \
        and sel["live_hold_when_not_selected"] and sel["native_mode_scope"] == {"DEMO": True, "PAPER": True, "LIVE": False}
    report["gates"] = gates
    report["passed"] = all(gates.get(k) is True for k in required_gates) and not mismatches
    report["approval_eligible"] = report["passed"]
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    return report


def verify_saved_report(args) -> dict:
    """Re-verify a complete report written by an earlier run of THIS workflow.

    No parity result is recomputed or edited: the saved report is accepted only
    if it is bound to the current DB source (pinned V4.24 or standalone), the current
    runtime version/window, the same dataset bytes (SHA recomputed from the
    CSV), all required gates true and zero mismatches.  Any discrepancy aborts.
    """
    from app.services.dynamic_strategy_loader import load_dynamic_strategy_class
    with open(args.approve_from_report, "rb") as fh:
        raw = fh.read()
    report = json.loads(raw)  # tolerant read: earlier report files may contain NaN tokens
    strat = asyncio.run(_load_strategy(args.strategy_id))
    db_source = str(strat["parameters"].get("source_code") or "")
    db_sha = _sha(db_source)
    schema, required_gates = approval_contract(db_source)
    cls = load_dynamic_strategy_class(db_source)
    df = load_csv(args.csv)
    checks = {
        "schema": report.get("schema") == schema == getattr(cls, "NATIVE_REPORT_SCHEMA", None),
        "strategy_id": str(report.get("strategy_id")) == str(strat["id"]),
        "reference_is_original_v424": is_pinned(db_source)
        or (report.get("candidate_kind") == "standalone" and report.get("reference_source_sha256") == ORIGINAL_SOURCE_SHA256
            and standalone_contract(db_source, cls)["passed"]),
        "report_source_is_db_source": str(report.get("source_sha256")) == db_sha,
        "runtime_version": report.get("runtime_version") == cls.VERSION,
        "window_bars": report.get("window_bars") == cls.WINDOW_BARS,
        "approved_modes_demo_paper_only": report.get("approved_modes") == ["DEMO", "PAPER"],
        "dataset_sha256": (report.get("market_data_source") or {}).get("data_sha256") == data_sha256(df)
        and (report.get("market_data_source") or {}).get("rows") == len(df),
        "required_gates_true": isinstance(report.get("gates"), dict)
        and all(report["gates"].get(k) is True for k in required_gates),
        "passed_and_eligible": report.get("passed") is True and report.get("approval_eligible") is True,
        "zero_mismatches": report.get("mismatch_count") == 0 and not report.get("mismatches"),
        "windows_and_bars": int(report.get("windows") or 0) >= 4 and int(report.get("tested_bars") or 0) >= 96
        and all(w.get("mismatches") == 0 and w.get("trade_ledger_equal") is True for w in report.get("window_details") or []),
        "targets_zero_mismatches": all(t.get("mismatches") == 0 for t in report.get("targets") or []),
        "every_reachable_rule_label_tested": is_pinned(db_source)
        or (report.get("rule_label_coverage") or {"untested": None}).get("untested") == [],
        "not_previously_approved_report": report.get("approval_status") is None,
    }
    print("REVERIFY", json.dumps(checks), flush=True)
    if not all(checks.values()):
        raise SystemExit(f"Saved report rejected: {[k for k, v in checks.items() if not v]}")
    report = dict(report)
    report["approval_evidence"] = {"mode": "approve_from_verified_saved_report",
                                   "report_file_sha256": hashlib.sha256(raw).hexdigest(),
                                   "reverified_at": datetime.now(timezone.utc).isoformat(),
                                   "reverification_checks": checks}
    return report


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy-id", required=True)
    p.add_argument("--csv", required=True)
    p.add_argument("--source-file", default=None)
    p.add_argument("--candidate-from-file", action="store_true",
                   help="prove a standalone --source-file without any database access (report only)")
    p.add_argument("--strategy-name", default=None, help="report label with --candidate-from-file")
    p.add_argument("--reference-source-file", default=None, help="original V4.24 source (standalone candidates)")
    p.add_argument("--tiles", default="0,100000,200000,305358")
    p.add_argument("--tile-length", type=int, default=100_000)
    p.add_argument("--stream-bars", type=int, default=96)
    p.add_argument("--targets-per-tile", type=int, default=6)
    p.add_argument("--restore-every", type=int, default=24)
    p.add_argument("--max-avg-bar-seconds", type=float, default=15.0)
    p.add_argument("--max-bar-seconds", type=float, default=60.0)
    p.add_argument("--report-file", default=None)
    p.add_argument("--ref-dir", default=None, help="reuse original-generate() reference tiles")
    p.add_argument("--approve-on-pass", action="store_true")
    p.add_argument("--persist-report", action="store_true")
    p.add_argument("--approve-from-report", default=None,
                   help="re-verify a complete saved report of this workflow and approve through _persist")
    args = p.parse_args()
    if args.approve_from_report:
        report = verify_saved_report(args)
        asyncio.run(_persist(args.strategy_id, report["source_sha256"], report, approve=True))
        print("APPROVAL_WRITTEN", report["source_sha256"], flush=True)
        sys.exit(0)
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

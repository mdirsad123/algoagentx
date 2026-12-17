"""Run the DB-bound XAUUSD V9.6 extended retained-state parity workflow.

Read-only by default. It loads the exact Strategy.parameters['source_code'] for
one deployment, pulls real M5 MarketData candles, runs multi-window 80K warmup
batch-vs-incremental comparisons, exercises duplicate/gap/snapshot/restore,
and prints a JSON report. Database approval fields are written ONLY when
--approve-on-pass is supplied AND every release gate is eligible.

Example:
  python -m app.tools.run_xauusd_v96_extended_parity --deployment-id UUID
  python -m app.tools.run_xauusd_v96_extended_parity --deployment-id UUID --approve-on-pass

``--strategy-id`` verifies (and approves) a saved strategy that no deployment uses
yet, e.g. the standalone single-file V9.6, so it can be approved before the switch.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import inspect
import json
import logging
import math
from pathlib import Path
import sys
import time
from typing import Any, Mapping
from uuid import UUID

import numpy as np
import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import settings
from app.services.dynamic_strategy_loader import (
    extract_dynamic_strategy_params,
    load_dynamic_strategy_class,
)
from app.services.live.universal_incremental import inspect_incremental_source
from app.services.live.v96_extended_parity import (
    REQUIRED_WARMUP_BARS,
    REPORT_SCHEMA,
    trim_non_m5_prefix,
    build_release_gates,
    choose_contiguous_window_starts,
    compare_signal_rows,
)

LOG = logging.getLogger("v96_extended_parity")
TIMEFRAME_ALIASES = ("m5", "5m", "5min", "5minute")


def _sha(source: str) -> str:
    return hashlib.sha256(str(source or "").strip().encode("utf-8")).hexdigest()


def _safe(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, (datetime, pd.Timestamp)):
        return v.isoformat()
    if isinstance(v, np.generic):
        v = v.item()
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, dict):
        return {str(k): _safe(value) for k, value in v.items()}
    if isinstance(v, (list, tuple)):
        return [_safe(value) for value in v]
    if isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


async def _resolve_market_data_source(db, *, deployment_instrument: str,
                                      instrument_id_override: int | None,
                                      max_candles: int) -> tuple[pd.DataFrame, dict[str, Any]]:
    from app.db.models import Instrument, MarketData

    wanted = {str(deployment_instrument or "").upper().strip(), "XAUUSD", "XAUUSD.X"}
    wanted.discard("")
    if instrument_id_override is not None:
        instrument_rows = (await db.execute(
            select(Instrument.id, Instrument.symbol, Instrument.broker_symbol)
            .where(Instrument.id == int(instrument_id_override))
        )).all()
    else:
        instrument_rows = (await db.execute(
            select(Instrument.id, Instrument.symbol, Instrument.broker_symbol)
            .where(
                func.upper(Instrument.symbol).in_(wanted)
                | func.upper(func.coalesce(Instrument.broker_symbol, "")).in_(wanted)
            )
        )).all()
    if not instrument_rows:
        raise RuntimeError(
            "No matching XAUUSD instrument found in instruments. "
            "Re-run with --instrument-id after checking the instrument table."
        )

    candidates: list[dict[str, Any]] = []
    for instrument in instrument_rows:
        counts = (await db.execute(
            select(MarketData.timeframe, func.count())
            .where(
                MarketData.instrument_id == instrument.id,
                func.lower(MarketData.timeframe).in_(TIMEFRAME_ALIASES),
            )
            .group_by(MarketData.timeframe)
        )).all()
        for timeframe_value, count in counts:
            candidates.append({
                "instrument_id": int(instrument.id),
                "symbol": str(instrument.symbol),
                "broker_symbol": str(instrument.broker_symbol or ""),
                "timeframe": str(timeframe_value),
                "count": int(count),
            })
    if not candidates:
        raise RuntimeError("No XAUUSD M5 rows found in market_data for matching instrument IDs")
    candidates.sort(key=lambda x: (x["count"], x["symbol"].upper() == "XAUUSD"), reverse=True)
    chosen = candidates[0]
    chosen_symbol = f"{chosen['symbol']} {chosen['broker_symbol']}".upper()
    if not any(token in chosen_symbol for token in ("XAUUSD", "GOLD")):
        raise RuntimeError(f"Selected instrument ID is not XAUUSD/Gold: {chosen}")
    if len(candidates) > 1 and candidates[0]["count"] == candidates[1]["count"] and instrument_id_override is None:
        top = [x for x in candidates if x["count"] == candidates[0]["count"]]
        if len({x["instrument_id"] for x in top}) > 1:
            raise RuntimeError(
                "Multiple XAUUSD instrument IDs have the same M5 candle count; "
                "re-run with --instrument-id. Candidates=" + json.dumps(top)
            )

    rows = (await db.execute(
        select(
            MarketData.timestamp, MarketData.open, MarketData.high,
            MarketData.low, MarketData.close, MarketData.volume,
        )
        .where(
            MarketData.instrument_id == chosen["instrument_id"],
            MarketData.timeframe == chosen["timeframe"],
        )
        .order_by(MarketData.timestamp.desc())
        .limit(int(max_candles))
    )).all()
    if not rows:
        raise RuntimeError("MarketData query returned no candles")
    rows.reverse()
    frame = pd.DataFrame.from_records(
        [{
            "Date": row.timestamp,
            "Open": float(row.open), "High": float(row.high),
            "Low": float(row.low), "Close": float(row.close),
            "Volume": float(row.volume or 0),
        } for row in rows]
    )
    frame["Date"] = pd.to_datetime(frame["Date"], errors="raise")
    if frame["Date"].duplicated().any() or not frame["Date"].is_monotonic_increasing:
        raise RuntimeError("MarketData candles are duplicated or not strictly ascending")
    # The M5 timeframe bucket may contain a leading daily-history preamble
    # from the historical importer. Remove only that prefix using the same
    # first exact 5-minute pair rule enforced by V942's 80K initializer.
    frame, m5_quality = trim_non_m5_prefix(frame, timestamp_col="Date", timeframe_minutes=5)
    vals = frame[["Open", "High", "Low", "Close", "Volume"]].to_numpy(dtype=float)
    if not np.isfinite(vals).all() or (vals[:, 4] < 0).any():
        raise RuntimeError("MarketData contains nonfinite OHLCV or negative volume")
    if (vals[:, 1] < np.maximum.reduce((vals[:, 0], vals[:, 2], vals[:, 3]))).any():
        raise RuntimeError("MarketData OHLC high envelope invalid")
    if (vals[:, 2] > np.minimum.reduce((vals[:, 0], vals[:, 1], vals[:, 3]))).any():
        raise RuntimeError("MarketData OHLC low envelope invalid")
    chosen["loaded_count"] = len(frame)
    chosen["m5_quality"] = m5_quality
    chosen["first_candle"] = str(frame.iloc[0]["Date"])
    chosen["last_candle"] = str(frame.iloc[-1]["Date"])
    chosen["data_sha256"] = hashlib.sha256(
        frame[["Date", "Open", "High", "Low", "Close", "Volume"]].to_json(
            orient="split", date_format="iso", date_unit="ns", double_precision=15
        ).encode("utf-8")
    ).hexdigest()
    return frame, chosen


async def _linked_to_live(db, strategy_id: str) -> bool:
    from app.db.models import StrategyDeployment

    modes = (await db.execute(select(StrategyDeployment.mode).where(
        StrategyDeployment.strategy_id == strategy_id))).scalars().all()
    return any(str(mode or "").upper() not in {"DEMO", "PAPER"} for mode in modes)


async def _load_deployment_and_market(deployment_id: UUID | None, *, strategy_id: str | None = None, instrument_id: int | None,
                                      max_candles: int) -> tuple[dict[str, Any], str, dict[str, Any], pd.DataFrame, dict[str, Any]]:
    from app.db.models import Strategy, StrategyDeployment
    from app.db.session import async_session

    async with async_session() as db:
        if deployment_id is None:
            strategy = (await db.execute(select(Strategy).where(Strategy.id == strategy_id))).scalar_one_or_none()
            if strategy is None:
                raise RuntimeError(f"Strategy not found: {strategy_id}")
            deployment = None
        else:
            row = (await db.execute(
                select(StrategyDeployment, Strategy)
                .join(Strategy, Strategy.id == StrategyDeployment.strategy_id)
                .where(StrategyDeployment.id == deployment_id)
            )).first()
            if row is None:
                raise RuntimeError(f"Deployment not found: {deployment_id}")
            deployment, strategy = row
        detail = {
            "deployment_id": None, "strategy_id": str(strategy.id), "strategy_name": str(strategy.name),
            "deployment_instrument": "XAUUSD", "broker_symbol": "", "timeframe": "M5",
            "mode": "DEMO", "status": "NOT_DEPLOYED",
        } if deployment is None else {
            "deployment_id": str(deployment.id),
            "strategy_id": str(strategy.id),
            "strategy_name": str(strategy.name),
            "deployment_instrument": str(deployment.instrument),
            "broker_symbol": str(deployment.broker_symbol or ""),
            "timeframe": str(deployment.timeframe),
            "mode": str(deployment.mode or "").upper(),
            "status": str(deployment.status or "").upper(),
        }
        raw_params = strategy.parameters if isinstance(strategy.parameters, dict) else {}
        source = str(raw_params.get("source_code") or "")
        if not source.strip():
            raise RuntimeError("Linked Strategy.parameters.source_code is empty")
        params = deepcopy(raw_params)
        if detail["mode"] not in {"DEMO", "PAPER", "LIVE"}:
            raise RuntimeError(f"Unsupported deployment mode for native parity: {detail['mode']}")
        if detail["timeframe"].upper() not in {"M5", "5M", "5MIN"}:
            raise RuntimeError(f"V9.6 parity requires M5; got {detail['timeframe']}")
        if not any(token in detail["deployment_instrument"].upper() for token in ("XAUUSD", "GOLD")):
            raise RuntimeError(f"V9.6 parity requires XAUUSD; got {detail['deployment_instrument']}")
        frame, source_meta = await _resolve_market_data_source(
            db, deployment_instrument=detail["deployment_instrument"],
            instrument_id_override=instrument_id, max_candles=max_candles,
        )
        return detail, source, params, frame, source_meta


def _as_row_frame(result: Any) -> pd.DataFrame:
    """Normalize the runtime's on_closed_bar() dict output into a one-row frame."""
    if isinstance(result, pd.DataFrame):
        return result
    if isinstance(result, Mapping):
        return pd.DataFrame([dict(result)])
    raise RuntimeError(f"on_closed_bar returned unsupported type: {type(result).__name__}")


def _gap_policy_check(active: Any, candle: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Fail-closed gap checks for strategies that declare native session-gap handling.

    Such a strategy must accept a market-session gap (Mode A treats stored rows
    as contiguous, so parity requires it), which means a *skipped stored candle*
    has to be rejected by the runner, the only layer that sees the DB.  Verify:
      1. the strategy rejects a backdated candle without mutating state;
      2. the strategy rejects a non-M5-aligned interval without mutating state;
      3. the runner cache refuses an advance whose DB predecessor is not the
         retained last candle (a stored candle was skipped) and invalidates;
      4. the runner cache accepts a gap whose DB predecessor IS the retained
         candle (genuine session/data gap).
    """
    from datetime import timedelta
    from app.services.live.retained_strategy_state import (
        RetainedEntry, RetainedStateCache, candle_fingerprint, utc,
    )

    detail: dict[str, Any] = {}
    last = pd.Timestamp(active.df.iloc[-1]["Date"])
    snapshot_before = json.dumps(active.snapshot(), sort_keys=True, allow_nan=False)
    for label, ts in (("backdated_candle_rejected", last - pd.Timedelta(minutes=5)),
                      ("misaligned_interval_rejected", last + pd.Timedelta(minutes=7))):
        bad = dict(candle)
        bad["Date"] = ts
        try:
            active.on_closed_bar(bad)
            detail[label] = False
        except ValueError:
            detail[label] = True
    detail["strategy_state_unchanged"] = (
        json.dumps(active.snapshot(), sort_keys=True, allow_nan=False) == snapshot_before)

    prev_time = utc(last.to_pydatetime())
    last_candle = {"Date": last, **{k: float(candle[k]) for k in ("Open", "High", "Low", "Close", "Volume")}}

    def _cache() -> RetainedStateCache:
        cache = RetainedStateCache()
        cache._entries["gap-check"] = RetainedEntry(
            "fp", prev_time, active, 80_000, candle_fingerprint(last_candle), {}, dict(last_candle))
        return cache

    skipped = dict(last_candle, Date=last + pd.Timedelta(minutes=5))
    cache = _cache()
    detail["runner_skipped_stored_candle_rejected"] = (cache.get_for_next_candle(
        "gap-check", fingerprint="fp", last_processed=prev_time,
        next_candle_time=prev_time + timedelta(minutes=10), timeframe_seconds=300,
        previous_candle=skipped) is None and "gap-check" not in cache._entries)
    cache = _cache()
    detail["runner_verified_session_gap_accepted"] = cache.get_for_next_candle(
        "gap-check", fingerprint="fp", last_processed=prev_time,
        next_candle_time=prev_time + timedelta(minutes=65), timeframe_seconds=300,
        previous_candle=last_candle) is not None
    return all(detail.values()), detail


def _one_window(strategy_class: type, strategy_kwargs: dict[str, Any], frame: pd.DataFrame,
                *, start: int, warmup_bars: int, steps: int, window_number: int) -> dict[str, Any]:
    """Run one parity window through the REAL V9.6 lifecycle.

    Lifecycle (strategies/XAUUSD_V9_6.py):
        generate() -> initialize(history, context) -> on_closed_bar(bar)
        -> snapshot() -> restore(snapshot, context) -> diagnostics()
    """
    warmup = frame.iloc[start - warmup_bars:start].copy().reset_index(drop=True)
    test = frame.iloc[start:start + steps].copy().reset_index(drop=True)
    combined = pd.concat([warmup, test], ignore_index=True)
    if len(warmup) != warmup_bars or len(test) != steps:
        raise RuntimeError("Selected parity window does not contain requested warmup/test bars")

    wall_started = time.perf_counter()
    reference = strategy_class(combined.copy(), **strategy_kwargs)
    expected_frame = reference.generate()
    if not isinstance(expected_frame, pd.DataFrame) or len(expected_frame) != len(combined):
        raise RuntimeError(f"Window {window_number}: full-history generate returned invalid rows")
    reference_seconds = time.perf_counter() - wall_started

    stream_started = time.perf_counter()
    warmup_started = time.perf_counter()
    stream = strategy_class(warmup.copy(), **strategy_kwargs)
    warmup_output = stream.generate()
    if not isinstance(warmup_output, pd.DataFrame) or len(warmup_output) != warmup_bars:
        raise RuntimeError(f"Window {window_number}: 80K warmup returned invalid rows")
    if stream.initialize(warmup.copy(), {"interface_version": 1, "generated": warmup_output}) is not True:
        raise RuntimeError(f"Window {window_number}: native warmup initialization rejected")
    cold_warmup_seconds = time.perf_counter() - warmup_started
    live_update_seconds = 0.0
    snapshot_restore_seconds = 0.0

    mismatches = []
    duplicate_ok = False
    gap_ok = False
    gap_details: list[dict[str, Any]] = []
    session_gaps_streamed = int((test["Date"].diff().dropna() > pd.Timedelta(minutes=5)).sum())
    restore_ok = False
    snapshot_size = 0
    active = stream
    midpoint = max(0, (steps // 2) - 1)
    for index, row in test.iterrows():
        candle = row.to_dict()
        update_started = time.perf_counter()
        incremental_frame = _as_row_frame(active.on_closed_bar(candle))
        live_update_seconds += time.perf_counter() - update_started
        if not isinstance(incremental_frame, pd.DataFrame) or len(incremental_frame) != 1:
            raise RuntimeError(f"Window {window_number}: on_closed_bar did not return exactly one row")
        actual = incremental_frame.iloc[-1]
        expected = expected_frame.iloc[warmup_bars + index]
        mismatches.extend(compare_signal_rows(
            expected, actual, window=window_number, candle_time=candle["Date"],
        ))

        if index == 0:
            # Exact duplicate must be idempotently ignored without state advance.
            before_rows = len(active.df)
            before_last = pd.Timestamp(active.df.iloc[-1]["Date"])
            duplicate_frame = _as_row_frame(active.on_closed_bar(candle))
            duplicate_status = str(duplicate_frame.iloc[-1].get("status", "")) if isinstance(duplicate_frame, pd.DataFrame) and not duplicate_frame.empty else ""
            duplicate_ok = (
                duplicate_status == "DUPLICATE_IGNORED"
                and len(active.df) == before_rows
                and pd.Timestamp(active.df.iloc[-1]["Date"]) == before_last
            )
            if not duplicate_ok:
                raise RuntimeError(f"Window {window_number}: exact duplicate was not idempotent")

            # A nonconsecutive candle must fail before mutating retained state.
            before_rows = len(active.df)
            before_last = pd.Timestamp(active.df.iloc[-1]["Date"])
            if bool(getattr(strategy_class, "LIVE_INCREMENTAL_GAP_TOLERANT", False)):
                gap_ok, gap_detail = _gap_policy_check(active, candle)
                gap_details.append(gap_detail)
            else:
                gap = dict(candle)
                gap["Date"] = pd.Timestamp(candle["Date"]) + pd.Timedelta(minutes=10)
                try:
                    active.on_closed_bar(gap)
                except Exception as exc:
                    gap_ok = "GAP_REQUIRES_RUNNER_COLD_REBASE" in str(exc)
                    if not gap_ok:
                        raise
            if not gap_ok or len(active.df) != before_rows or pd.Timestamp(active.df.iloc[-1]["Date"]) != before_last:
                raise RuntimeError(f"Window {window_number}: gap was not rejected without state mutation")

        if index == midpoint:
            restore_started = time.perf_counter()
            snapshot = active.snapshot()
            encoded = json.dumps(snapshot, sort_keys=True, allow_nan=False)
            snapshot_size = len(encoded.encode("utf-8"))
            restored = strategy_class(warmup.copy(), **strategy_kwargs)
            if restored.restore(json.loads(encoded), {"interface_version": 1, "extended_parity": True}) is not True:
                raise RuntimeError(f"Window {window_number}: snapshot restore returned false")
            diag = restored.diagnostics()
            if str(diag.get("last_timestamp")) != str(pd.Timestamp(candle["Date"])):
                # Normalize both to pandas timestamps for timezone formatting.
                if pd.Timestamp(diag.get("last_timestamp")) != pd.Timestamp(candle["Date"]):
                    raise RuntimeError(f"Window {window_number}: restored cursor mismatch")
            restore_ok = True
            active = restored
            snapshot_restore_seconds += time.perf_counter() - restore_started

    stream_seconds = time.perf_counter() - stream_started
    return {
        "window": window_number,
        "warmup_bars": warmup_bars,
        "tested_bars": steps,
        "warmup_start": str(warmup.iloc[0]["Date"]),
        "warmup_end": str(warmup.iloc[-1]["Date"]),
        "test_start": str(test.iloc[0]["Date"]),
        "test_end": str(test.iloc[-1]["Date"]),
        "mismatch_count": len(mismatches),
        "mismatches": [item.as_dict() for item in mismatches[:25]],
        "duplicate_idempotency_passed": duplicate_ok,
        "gap_rejected_without_state_mutation": gap_ok,
        "gap_policy": ("RUNNER_VERIFIED_SESSION_GAP_ACCEPTED_SKIPPED_STORED_CANDLE_REJECTED"
                       if getattr(strategy_class, "LIVE_INCREMENTAL_GAP_TOLERANT", False)
                       else "ANY_GAP_REJECTED_REQUIRES_COLD_REBASE"),
        "gap_checks": gap_details,
        "session_gaps_streamed_with_parity": session_gaps_streamed,
        "snapshot_restore_passed": restore_ok,
        "snapshot_json_bytes": snapshot_size,
        "batch_reference_seconds": round(reference_seconds, 3),
        "cold_warmup_seconds": round(cold_warmup_seconds, 3),
        "live_update_seconds": round(live_update_seconds, 3),
        "average_live_update_seconds": round(live_update_seconds / max(steps, 1), 6),
        "snapshot_restore_seconds": round(snapshot_restore_seconds, 3),
        "incremental_test_seconds": round(stream_seconds, 3),
        "average_incremental_bar_seconds": round(live_update_seconds / max(steps, 1), 6),
    }


async def _persist_approval(*, deployment_id: UUID | None, strategy_id: str,
                            source_sha256: str, report: dict[str, Any]) -> None:
    from app.db.models import Strategy, StrategyDeployment
    from app.db.session import async_session

    if report.get("approval_eligible") is not True or report.get("passed") is not True:
        raise RuntimeError("Parity report is not approval-eligible; database flags were NOT changed")
    if str(report.get("source_sha256") or "").lower() != source_sha256.lower():
        raise RuntimeError("Parity report SHA does not match requested source SHA")
    market_data = report.get("market_data_source")
    if not isinstance(market_data, dict) or len(str(market_data.get("data_sha256") or "")) != 64:
        raise RuntimeError("Parity report has no verified market-data fingerprint")
    async with async_session() as db:
        deployment = (await db.execute(
            select(StrategyDeployment).where(StrategyDeployment.id == deployment_id).with_for_update(of=StrategyDeployment)
        )).scalar_one_or_none() if deployment_id else None
        if deployment is None and deployment_id:
            raise RuntimeError("Deployment disappeared before approval write")
        if deployment is not None and str(deployment.strategy_id) != str(strategy_id):
            raise RuntimeError("Deployment strategy changed during parity; refusing approval")
        strategy = (await db.execute(
            select(Strategy).where(Strategy.id == strategy_id).with_for_update(of=Strategy)
        )).scalar_one_or_none()
        if strategy is None:
            raise RuntimeError("Strategy disappeared before approval write")
        params = deepcopy(strategy.parameters if isinstance(strategy.parameters, dict) else {})
        current_source = str(params.get("source_code") or "")
        if _sha(current_source) != source_sha256:
            raise RuntimeError("Saved DB source SHA changed during parity; refusing approval")
        if (str(deployment.mode or "").upper() not in {"DEMO", "PAPER"} if deployment is not None
                else await _linked_to_live(db, strategy_id)):
            raise RuntimeError("This workflow only writes native incremental approval for DEMO/PAPER deployments")
        final_report = deepcopy(report)
        final_report["approval_status"] = "APPROVED"
        final_report["approved_at"] = datetime.now(timezone.utc).isoformat()
        final_report["source_sha256"] = source_sha256
        final_report["orders_approved"] = False
        final_report["approval_write_performed"] = True
        params["live_incremental_enabled"] = True
        params["live_incremental_parity_verified"] = True
        params["live_incremental_extended_parity_verified"] = True
        params["live_incremental_approved_source_sha256"] = source_sha256
        params["live_incremental_extended_parity_report"] = final_report
        strategy.parameters = params
        flag_modified(strategy, "parameters")
        await db.commit()


async def _persist_report(*, deployment_id: UUID | None, strategy_id: str,
                          source_sha256: str, report: dict[str, Any]) -> None:
    """Persist the audit record without approving native execution.

    Failed/ineligible reports are stored for traceability, while all native
    approval flags and the approved SHA are explicitly cleared for this exact
    current source. No broker/order settings are touched.
    """
    from app.db.models import Strategy, StrategyDeployment
    from app.db.session import async_session

    async with async_session() as db:
        deployment = (await db.execute(
            select(StrategyDeployment).where(StrategyDeployment.id == deployment_id).with_for_update(of=StrategyDeployment)
        )).scalar_one_or_none() if deployment_id else None
        if deployment is None and deployment_id:
            raise RuntimeError("Deployment disappeared before parity report persistence")
        if deployment is not None and str(deployment.strategy_id) != str(strategy_id):
            raise RuntimeError("Deployment strategy changed during parity report; refusing persistence")
        if (str(deployment.mode or "").upper() not in {"DEMO", "PAPER"} if deployment is not None
                else await _linked_to_live(db, strategy_id)):
            raise RuntimeError("Parity report persistence is restricted to DEMO/PAPER deployments")
        strategy = (await db.execute(
            select(Strategy).where(Strategy.id == strategy_id).with_for_update(of=Strategy)
        )).scalar_one_or_none()
        if strategy is None:
            raise RuntimeError("Strategy disappeared before parity report persistence")
        params = deepcopy(strategy.parameters if isinstance(strategy.parameters, dict) else {})
        current_source = str(params.get("source_code") or "")
        if _sha(current_source) != source_sha256:
            raise RuntimeError("Saved DB source SHA changed during parity; refusing report persistence")
        final_report = deepcopy(report)
        final_report["approval_status"] = "NOT_APPROVED"
        final_report["approval_recorded_at"] = datetime.now(timezone.utc).isoformat()
        final_report["approval_write_performed"] = False
        final_report["orders_approved"] = False
        params["live_incremental_extended_parity_report"] = final_report
        params["live_incremental_enabled"] = False
        params["live_incremental_parity_verified"] = False
        params["live_incremental_extended_parity_verified"] = False
        params.pop("live_incremental_approved_source_sha256", None)
        strategy.parameters = params
        flag_modified(strategy, "parameters")
        await db.commit()


def _method_source(method: Any, source: str | None) -> str:
    """Source text of a method, also for a class defined in the DB source itself."""
    if getattr(method, "__module__", "") != "dynamic_strategy":
        return inspect.getsource(method)
    owner, _, name = method.__qualname__.rpartition(".")
    for node in ast.parse(source or "").body:
        if isinstance(node, ast.ClassDef) and node.name == owner:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == name:
                    return ast.get_source_segment(source, item) or ""
    raise RuntimeError(f"Source of {method.__qualname__} not found")


def _audit_parent_execution(strategy_class: type, source: str | None = None) -> dict[str, Any]:
    """Inspect the actual parent lifecycle method, not only its version label.

    The parent class is the one the runtime really uses (``PARENT_CLASS``).
    A parent counts as retained only if its per-candle path neither calls the
    frozen source's full-history ``generate()`` (legacy hybrid pattern) nor
    declares full replay, and - for a bounded-window parent - the retained
    candle buffer is provably capped at the declared window.
    """
    try:
        parent_class = getattr(strategy_class, "PARENT_CLASS", None)
        method = None
        method_name = None
        for name in ("on_closed_bar", "on_closed_candle"):
            method = getattr(parent_class, name, None) if parent_class else None
            if method is not None:
                method_name = name
                break
        if method is None:
            return {
                "available": False, "fully_retained": False,
                "reason": "V96 parent class/on_closed_bar|on_closed_candle method unavailable",
            }
        method_source = _method_source(method, source.strip() if source else source)
        normalized = " ".join(method_source.split())
        # The legacy V9.32 hybrid explicitly called the frozen parent's
        # generate() over its whole history on every new candle.
        full_history_replay = (
            "super().generate(" in normalized.replace(" ", "")
            or bool(getattr(parent_class, "PARENT_REPLAYS_FULL_HISTORY_ON_EACH_CANDLE", True))
        )
        scope = str(getattr(parent_class, "PARENT_EVALUATION_SCOPE", "UNKNOWN"))
        bounded: dict[str, Any] = {"declared": scope == "BOUNDED_WINDOW"}
        if bounded["declared"]:
            probe = parent_class()
            maxlen = getattr(getattr(probe, "candles", None), "maxlen", None)
            bounded.update(
                window_bars=int(getattr(probe, "window_bars", 0) or 0),
                candle_buffer_maxlen=maxlen,
                ledger_buffer_maxlen=getattr(getattr(probe, "ledger", None), "maxlen", None),
            )
            bounded["verified"] = bool(
                maxlen is not None and maxlen == bounded["window_bars"] > 0
                and bounded["ledger_buffer_maxlen"] == maxlen
            )
            if not bounded["verified"]:
                full_history_replay = True
        mode = str(getattr(strategy_class, "PARENT_ENGINE_MODE", "UNKNOWN"))
        fully_retained = bool(
            not full_history_replay
            and "HYBRID" not in mode.upper()
            and "REPLAY" not in mode.upper()
            and mode != "UNKNOWN"
        )
        return {
            "available": True,
            "parent_class": f"{parent_class.__module__}.{parent_class.__name__}",
            "parent_method": method_name,
            "parent_method_sha256": hashlib.sha256(method_source.encode("utf-8")).hexdigest(),
            "parent_engine_mode": mode,
            "parent_evaluation_scope": scope,
            "bounded_window": bounded,
            "full_history_generate_call_detected": full_history_replay,
            "fully_retained": fully_retained,
            "method_source_excerpt": method_source[:1200],
        }
    except Exception as exc:
        return {
            "available": False, "fully_retained": False,
            "reason": f"{type(exc).__name__}: {exc}",
        }


def _audit_bos_inference(strategy_class: type) -> dict[str, Any]:
    manifest = getattr(strategy_class, "BOS_INFERENCE_MANIFEST", None)
    if not isinstance(manifest, dict):
        return {"available": False, "manifest": None, "reason": "No validated future BOS inference manifest on runtime class"}
    required = (
        "model_sha256", "feature_schema_sha256", "training_data_sha256",
        "causal", "future_event_inference", "chronological_holdout_passed",
        "independent_holdout_passed", "user_accepted",
    )
    valid = all(key in manifest for key in required)
    return {
        "available": valid,
        "manifest": _safe(manifest),
        "reason": None if valid else "BOS inference manifest is incomplete",
    }


def _run_checks(source: str, params: dict[str, Any], frame: pd.DataFrame,
                *, warmup_bars: int, windows: int, steps_per_window: int) -> dict[str, Any]:
    source_sha = _sha(source)
    static = inspect_incremental_source(source)
    strategy_class = load_dynamic_strategy_class(source)
    strategy_version = str(getattr(strategy_class, "VERSION", "UNKNOWN"))
    if not strategy_version.upper().startswith("XAUUSD_M5_V9_6"):
        raise RuntimeError(f"Saved deployment source is not a V9.6 XAUUSD M5 runtime: {strategy_version}")
    strategy_kwargs = extract_dynamic_strategy_params(params)
    dynamic_native = bool(
        getattr(strategy_class, "LIVE_INCREMENTAL_NATIVE", False)
        and getattr(strategy_class, "LIVE_INCREMENTAL_VERSION", None) == 1
        and all(callable(getattr(strategy_class, name, None))
                for name in ("initialize", "on_closed_bar", "snapshot", "restore"))
    )
    starts = choose_contiguous_window_starts(
        frame, warmup_bars=warmup_bars, steps_per_window=steps_per_window,
        windows=windows, timeframe_minutes=5,
    )
    window_reports = []
    for window_number, start in enumerate(starts, start=1):
        LOG.info("V96_PARITY_WINDOW_START window=%s/%s warmup=%s steps=%s start_index=%s",
                 window_number, len(starts), warmup_bars, steps_per_window, start)
        window_report = _one_window(
            strategy_class, strategy_kwargs, frame, start=start,
            warmup_bars=warmup_bars, steps=steps_per_window,
            window_number=window_number,
        )
        window_reports.append(window_report)
        LOG.info(
            "V96_PARITY_WINDOW_DONE window=%s mismatches=%s cold_warmup_seconds=%s "
            "live_update_seconds=%s avg_live_update_seconds=%s snapshot_restore_seconds=%s "
            "end_to_end_seconds=%s",
            window_number, window_report["mismatch_count"],
            window_report["cold_warmup_seconds"], window_report["live_update_seconds"],
            window_report["average_live_update_seconds"], window_report["snapshot_restore_seconds"],
            window_report["incremental_test_seconds"],
        )

    parent_mode = str(getattr(strategy_class, "PARENT_ENGINE_MODE", "UNKNOWN"))
    bos_policy = str(getattr(strategy_class, "BOS_POLICY", "UNKNOWN"))
    parent_audit = _audit_parent_execution(strategy_class, source)
    bos_audit = _audit_bos_inference(strategy_class)
    if parent_audit.get("full_history_generate_call_detected") is True:
        parent_mode = parent_mode + "|SOURCE_REPLAY_DETECTED"
    gates = build_release_gates(
        source_sha256=source_sha,
        static_compatible=bool(static.get("compatible")),
        dynamic_native=dynamic_native,
        windows=window_reports,
        required_warmup_bars=warmup_bars,
        parent_engine_mode=parent_mode,
        parent_replay_detected=parent_audit.get("full_history_generate_call_detected") is True,
        bos_policy=bos_policy,
        bos_inference_manifest=bos_audit.get("manifest"),
    )
    return {
        **gates,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "strategy_version": str(getattr(strategy_class, "VERSION", "UNKNOWN")),
        "dynamic_class": strategy_class.__name__,
        "static_contract": static,
        "parent_engine_mode": parent_mode,
        "parent_execution_audit": parent_audit,
        "bos_policy": bos_policy,
        "bos_inference_audit": bos_audit,
        "market_data_rows": len(frame),
        "market_data_first_candle": str(frame.iloc[0]["Date"]),
        "market_data_last_candle": str(frame.iloc[-1]["Date"]),
        "source_bytes": len(source.encode("utf-8")),
        "windows_detail": window_reports,
        "approval_write_performed": False,
        "orders_approved": False,
    }


async def _async_main(args: argparse.Namespace) -> int:
    deployment_id = UUID(args.deployment_id) if args.deployment_id else None
    detail, source, params, frame, market_meta = await _load_deployment_and_market(
        deployment_id, strategy_id=args.strategy_id, instrument_id=args.instrument_id, max_candles=args.max_candles,
    )
    if args.warmup_bars != REQUIRED_WARMUP_BARS:
        raise RuntimeError(f"V9.6 approval requires exactly {REQUIRED_WARMUP_BARS} warmup bars")
    if args.approve_on_pass and (args.windows < 4 or args.steps_per_window < 24):
        raise RuntimeError("Approval requires at least 4 windows and 24 post-warmup candles per window (96 total)")
    if args.persist_report and args.approve_on_pass:
        raise RuntimeError("Use either --persist-report or --approve-on-pass, not both")
    report = _run_checks(
        source, params, frame, warmup_bars=args.warmup_bars,
        windows=args.windows, steps_per_window=args.steps_per_window,
    )
    report["deployment"] = detail
    report["market_data_source"] = market_meta
    report["requested_approval"] = bool(args.approve_on_pass)
    if args.approve_on_pass and report.get("approval_eligible") is True:
        await _persist_approval(
            deployment_id=deployment_id, strategy_id=detail["strategy_id"],
            source_sha256=report["source_sha256"], report=report,
        )
        report["approval_write_performed"] = True
        report["approval_status"] = "APPROVED"
    else:
        report["approval_status"] = "NOT_APPROVED"
        if args.approve_on_pass:
            report["approval_not_written_reason"] = "One or more release gates failed"
        if args.persist_report:
            await _persist_report(
                deployment_id=deployment_id, strategy_id=detail["strategy_id"],
                source_sha256=report["source_sha256"], report=report,
            )
            report["report_persisted_to_strategy_metadata"] = True
    if args.report_file:
        path = Path(args.report_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        report["report_file"] = str(path)
        path.write_text(json.dumps(_safe(report), indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps(_safe(report), indent=2, sort_keys=True, allow_nan=False))
    if args.approve_on_pass and report.get("approval_write_performed") is not True:
        return 2
    return 0 if report.get("passed") is True else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--deployment-id")
    target.add_argument("--strategy-id", help="Saved strategy that is not deployed yet")
    parser.add_argument("--instrument-id", type=int, default=None,
                        help="Optional market_data instrument ID if XAUUSD mapping is ambiguous")
    parser.add_argument("--max-candles", type=int, default=450_000)
    parser.add_argument("--warmup-bars", type=int, default=REQUIRED_WARMUP_BARS)
    parser.add_argument("--windows", type=int, default=4)
    parser.add_argument("--steps-per-window", type=int, default=24)
    parser.add_argument("--approve-on-pass", action="store_true",
                        help="Write V9.6 opt-in flags only if every extended release gate is eligible")
    parser.add_argument("--persist-report", action="store_true",
                        help="Persist the parity report only and keep all native approval flags false")
    parser.add_argument("--report-file", default=None)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    try:
        code = asyncio.run(_async_main(args))
    except Exception as exc:
        print(json.dumps({
            "schema": REPORT_SCHEMA,
            "passed": False,
            "approval_write_performed": False,
            "error": f"{type(exc).__name__}: {exc}",
        }, indent=2))
        code = 2
    raise SystemExit(code)


if __name__ == "__main__":
    main()

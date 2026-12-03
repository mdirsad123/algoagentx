"""Read-only XAUUSD V9.6 incremental/adapter diagnostic.

Reads the exact source stored in Strategy.parameters for one deployment, checks
AlgoAgentX's native incremental contract and registered-adapter selection using
current container settings, and reads recent persisted runner outcomes.

It does NOT edit the strategy/deployment, restart services, or submit orders.

Docker Compose (from repository root):
  docker compose --env-file .env.prod -f docker-compose.yml run --rm --no-deps api \
    python -m app.tools.diagnose_xauusd_v96_incremental --deployment-id UUID
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from hashlib import sha256
import json
from typing import Any
from uuid import UUID

from app.core.config import settings
from app.services.dynamic_strategy_loader import extract_dynamic_strategy_params, load_dynamic_strategy_class
from app.services.live.incremental_adapter_registry import (
    adapter_required_for_instrument,
    select_registered_adapter,
)
from app.services.live.retained_strategy_state import is_opted_in
from app.services.live.strategy_history_profile import resolve_live_strategy_profile
from app.services.live.universal_incremental import inspect_incremental_source


RUNNER_EVENTS = {
    "RUNNER_CANDLES_LOADED",
    "RUNNER_NATIVE_INCREMENTAL_SELECTED",
    "RUNNER_INCREMENTAL_PRIMED",
    "RUNNER_INCREMENTAL_DONE",
    "RUNNER_INCREMENTAL_ADAPTER_REQUIRED_HOLD",
    "RUNNER_NATIVE_INCREMENTAL_REQUIRED_HOLD",
    "RUNNER_INCREMENTAL_PRIME_FAILED",
    "RUNNER_INCREMENTAL_GENERATE_INVALID",
    "RUNNER_INCREMENTAL_UPDATE_FAILED",
    "RUNNER_RUNTIME_CONTRACT_MISMATCH",
}


def _sha(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest() if value else ""


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return str(value)


def _inspect(source: str, *, instrument: str, mode: str, timeframe: str,
             params: dict[str, Any], strategy_name: str, deployment_id: str,
             deployment_status: str, auto_trade_enabled: bool,
             last_processed_candle_time: Any) -> dict[str, Any]:
    # This is the same source loader / strategy profile used by the live runner.
    # The loader compiles the sandboxed source and resolves its Strategy class;
    # it does not call generate(), initialize(), or place orders.
    static = inspect_incremental_source(source)
    loaded = None
    load_error = None
    profile_bars: int | None = None
    strategy_kwargs = extract_dynamic_strategy_params(params)
    try:
        loaded = load_dynamic_strategy_class(source)
        profile_bars = resolve_live_strategy_profile(loaded, params).required_history_bars
    except Exception as exc:  # report a diagnostic failure rather than hiding it
        load_error = f"{type(exc).__name__}: {exc}"

    native_selected = bool(
        loaded is not None
        and is_opted_in(
            loaded,
            params,
            global_enabled=bool(getattr(settings, "live_incremental_enabled", False)),
        )
    )

    timeframe_seconds = 300 if str(timeframe).upper().strip() in {"M5", "5M"} else -1
    adapter_selection = select_registered_adapter(
        settings=settings,
        source_code=source,
        mode=str(mode).upper(),
        instrument=str(instrument),
        timeframe_seconds=timeframe_seconds,
        required_history_bars=profile_bars if profile_bars is not None else -1,
    )
    adapter_required = adapter_required_for_instrument(
        settings, mode=str(mode).upper(), instrument=str(instrument)
    )

    raw_sha = _sha(source)
    normalized_sha = _sha(source.strip())
    approved_sha = str(params.get("live_incremental_approved_source_sha256") or "").lower()
    parity_report = params.get("live_incremental_extended_parity_report")
    parity_report_is_dict = isinstance(parity_report, dict)
    parity_report_source_matches = bool(
        parity_report_is_dict
        and str(parity_report.get("source_sha256") or "").lower() == normalized_sha
    )
    parity_report_eligible = bool(
        parity_report_is_dict
        and parity_report.get("schema") == "V96_EXTENDED_INCREMENTAL_PARITY_V1"
        and parity_report.get("passed") is True
        and parity_report.get("approval_eligible") is True
        and parity_report_source_matches
    )
    adapter_selected = adapter_selection.strategy_class is not None
    any_incremental_selected = native_selected or adapter_selected
    raw_bos_flag = strategy_kwargs.get("v95_bos_enabled", getattr(loaded, "BOS_ENABLED_DEFAULT", False) if loaded else False)
    if isinstance(raw_bos_flag, str):
        bos_text = raw_bos_flag.strip().lower()
        bos_enabled_effective = bos_text in {"true", "1", "yes", "on"}
        bos_flag_valid = bos_text in {"true", "false", "1", "0", "yes", "no", "on", "off"}
    elif isinstance(raw_bos_flag, (bool, int)) and raw_bos_flag in (0, 1, False, True):
        bos_enabled_effective = bool(raw_bos_flag)
        bos_flag_valid = True
    else:
        bos_enabled_effective = False
        bos_flag_valid = False

    if not static.get("compatible", False):
        source_verdict = "NOT_NATIVE_INCREMENTAL_COMPATIBLE"
    elif native_selected:
        source_verdict = "NATIVE_INCREMENTAL_SELECTED_BY_CURRENT_FLAGS"
    else:
        source_verdict = "PROTOCOL_PRESENT_BUT_NOT_OPTED_IN_OR_NOT_APPROVED"

    return {
        "strategy_name": strategy_name,
        "deployment_id": deployment_id,
        "deployment_status": deployment_status,
        "auto_trade_enabled": auto_trade_enabled,
        "last_processed_candle_time": _json_safe(last_processed_candle_time),
        "instrument": instrument,
        "mode": str(mode).upper(),
        "timeframe": str(timeframe).upper(),
        "resolved_history_bars": profile_bars,
        "source_sha256": raw_sha,
        "normalized_source_sha256": normalized_sha,
        "static_incremental_check": static,
        "dynamic_loader_error": load_error,
        "dynamic_strategy_class": getattr(loaded, "__name__", None),
        "dynamic_class_live_incremental_version": getattr(loaded, "LIVE_INCREMENTAL_VERSION", None) if loaded else None,
        "dynamic_class_live_incremental_native": bool(getattr(loaded, "LIVE_INCREMENTAL_NATIVE", False)) if loaded else False,
        "strategy_version": getattr(loaded, "VERSION", None) if loaded else None,
        "v95_bos_enabled_effective": bos_enabled_effective,
        "v95_bos_flag_valid": bos_flag_valid,
        "v95_bos_policy": getattr(loaded, "BOS_POLICY_DISABLED", None) if not bos_enabled_effective and loaded else (getattr(loaded, "BOS_POLICY_ALLOWLIST", None) if loaded else None),
        "research_only": bool(getattr(loaded, "RESEARCH_ONLY", False)) if loaded else None,
        "live_approved": bool(getattr(loaded, "LIVE_APPROVED", False)) if loaded else None,
        "strategy_incremental_enabled_flag": params.get("live_incremental_enabled") is True,
        "strategy_parity_verified_flag": params.get("live_incremental_parity_verified") is True,
        "strategy_extended_parity_verified_flag": params.get("live_incremental_extended_parity_verified") is True,
        "approved_source_sha_matches": bool(approved_sha and approved_sha == normalized_sha),
        "extended_parity_report_present": parity_report_is_dict,
        "extended_parity_report_source_sha_matches": parity_report_source_matches,
        "extended_parity_report_eligible": parity_report_eligible,
        "extended_parity_report_approval_status": parity_report.get("approval_status") if parity_report_is_dict else None,
        "extended_parity_report_windows": parity_report.get("windows") if parity_report_is_dict else None,
        "extended_parity_report_tested_bars": parity_report.get("tested_bars") if parity_report_is_dict else None,
        "extended_parity_report_mismatch_count": parity_report.get("mismatch_count") if parity_report_is_dict else None,
        "extended_parity_report_parent_engine_mode": parity_report.get("parent_engine_mode") if parity_report_is_dict else None,
        "extended_parity_report_bos_policy": parity_report.get("bos_policy") if parity_report_is_dict else None,
        "extended_parity_report_failed_gates": (parity_report.get("failed_gates") or []) if parity_report_is_dict else [],
        "global_incremental_enabled": bool(getattr(settings, "live_incremental_enabled", False)),
        "global_adapter_enabled": bool(getattr(settings, "live_incremental_adapter_enabled", False)),
        "global_monitor_only": bool(getattr(settings, "live_incremental_monitor_only", True)),
        "no_live_full_history_fallback": bool(getattr(settings, "live_incremental_no_live_full_history", False)),
        "adapter_required_for_this_instrument": adapter_required,
        "registered_adapter_id": adapter_selection.adapter_id,
        "registered_adapter_selected": adapter_selected,
        "registered_adapter_reason": adapter_selection.reason,
        "native_incremental_selected_by_current_flags": native_selected,
        "any_incremental_path_selected_by_current_flags": any_incremental_selected,
        "source_verdict": source_verdict,
        "orders_approved_by_this_diagnostic": False,
    }


async def _read_deployment(deployment_id: UUID) -> tuple[dict[str, Any], str, dict[str, Any], list[dict[str, Any]]]:
    from sqlalchemy import desc, select, text
    from app.db.models import LiveTradeLog, Strategy, StrategyDeployment
    from app.db.session import async_session

    async with async_session() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        row = (await db.execute(
            select(StrategyDeployment, Strategy.name, Strategy.parameters)
            .join(Strategy, Strategy.id == StrategyDeployment.strategy_id)
            .where(StrategyDeployment.id == deployment_id)
        )).first()
        if row is None:
            raise ValueError(f"Deployment not found: {deployment_id}")

        deployment, strategy_name, raw_params = row
        params = raw_params if isinstance(raw_params, dict) else {}
        source = str(params.get("source_code") or "")
        if not source.strip():
            raise ValueError("The linked strategy has no source_code in Strategy.parameters")

        logs = (await db.execute(
            select(LiveTradeLog)
            .where(LiveTradeLog.deployment_id == deployment_id)
            .order_by(desc(LiveTradeLog.created_at))
            .limit(250)
        )).scalars().all()

        recent_runner_events: list[dict[str, Any]] = []
        for entry in logs:
            event_type = str(entry.event_type or "")
            metadata = entry.metadata_json if isinstance(entry.metadata_json, dict) else {}
            if event_type not in RUNNER_EVENTS and not event_type.startswith("RUNNER_INCREMENTAL_"):
                continue
            item = {
                "created_at": _json_safe(entry.created_at),
                "event_type": event_type,
                "level": str(entry.level or ""),
                "message": str(entry.message or "")[:300],
            }
            if event_type in {"RUNNER_CANDLES_LOADED", "RUNNER_NATIVE_INCREMENTAL_SELECTED",
                              "RUNNER_INCREMENTAL_PRIMED", "RUNNER_INCREMENTAL_DONE"}:
                item.update({
                    "runner_mode": metadata.get("runner_mode"),
                    "latest_candle_time": metadata.get("latest_candle_time"),
                    "loaded_history_bars": metadata.get("loaded_history_bars"),
                    "required_history_bars": metadata.get("required_history_bars"),
                    "processed_bars": metadata.get("processed_bars"),
                    "cursor_time": metadata.get("cursor_time"),
                })
            recent_runner_events.append(item)
            if len(recent_runner_events) >= 30:
                break

        detail = {
            "deployment_id": str(deployment.id),
            "strategy_name": str(strategy_name),
            "instrument": str(deployment.instrument),
            "mode": str(deployment.mode or "").upper(),
            "timeframe": str(deployment.timeframe or "").upper(),
            "deployment_status": str(deployment.status or ""),
            "auto_trade_enabled": bool(deployment.auto_trade_enabled),
            "last_processed_candle_time": deployment.last_processed_candle_time,
        }
        return detail, source, params, recent_runner_events


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment-id", required=True, type=UUID,
                        help="StrategyDeployment UUID; reads the saved source from PostgreSQL")
    args = parser.parse_args()

    detail, source, params, events = asyncio.run(_read_deployment(args.deployment_id))
    report = _inspect(
        source,
        instrument=detail["instrument"],
        mode=detail["mode"],
        timeframe=detail["timeframe"],
        params=params,
        strategy_name=detail["strategy_name"],
        deployment_id=detail["deployment_id"],
        deployment_status=detail["deployment_status"],
        auto_trade_enabled=detail["auto_trade_enabled"],
        last_processed_candle_time=detail["last_processed_candle_time"],
    )

    last_evaluation = next((x for x in events if x.get("event_type") == "RUNNER_CANDLES_LOADED"), None)
    latest_failure = next((x for x in events if x.get("event_type") in {
        "RUNNER_INCREMENTAL_ADAPTER_REQUIRED_HOLD",
        "RUNNER_NATIVE_INCREMENTAL_REQUIRED_HOLD",
        "RUNNER_INCREMENTAL_PRIME_FAILED",
        "RUNNER_INCREMENTAL_GENERATE_INVALID",
        "RUNNER_RUNTIME_CONTRACT_MISMATCH",
    }), None)
    failure_is_newer = bool(
        latest_failure is not None
        and (last_evaluation is None or str(latest_failure.get("created_at", "")) > str(last_evaluation.get("created_at", "")))
    )
    if failure_is_newer:
        runtime_verdict = "LATEST_INCREMENTAL_OR_RUNTIME_ATTEMPT_FAILED"
    elif last_evaluation is None:
        runtime_verdict = "NO_PERSISTED_STRATEGY_EVALUATION_FOUND"
    elif last_evaluation.get("runner_mode") == "RETAINED_INCREMENTAL":
        runtime_verdict = "LAST_PERSISTED_EVALUATION_USED_RETAINED_INCREMENTAL"
    elif last_evaluation.get("runner_mode") == "FULL_HISTORY":
        runtime_verdict = "LAST_PERSISTED_EVALUATION_USED_FULL_HISTORY"
    else:
        runtime_verdict = "LAST_PERSISTED_EVALUATION_MODE_UNKNOWN"

    output = {
        **detail,
        **report,
        "runtime_verdict": runtime_verdict,
        "last_successful_strategy_evaluation": last_evaluation,
        "latest_incremental_or_runtime_failure": latest_failure if failure_is_newer else None,
        "recent_incremental_runner_events": events,
        "interpretation": (
            "RETAINED_INCREMENTAL is direct persisted evidence that the last successful runner evaluation used the incremental retained-state path. "
            "FULL_HISTORY means that evaluation used the batch path (it may be the first prime run). "
            "No persisted evaluation means current runtime execution cannot be confirmed from database logs."
        ),
        "safety_note": "Read-only diagnostic: no deployment/source writes, no container restart, no broker requests, and no order submission.",
    }
    print(json.dumps(output, indent=2, sort_keys=True, default=_json_safe))


if __name__ == "__main__":
    main()

from __future__ import annotations

import asyncio
import logging
import os
import time as time_module

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Dict, Optional, Tuple

import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import Instrument, MarketData, Strategy, StrategyRuntimePreset, Timeframe
from ..services.strategy_registry import resolve_strategy
from ..services.dynamic_strategy_loader import build_dynamic_strategy_entry, DynamicStrategyLoadError, DynamicStrategySecurityError
from ..services.backtest_advanced_filters import apply_advanced_filters, build_filter_summary, calculate_filter_impact
from engine.backtest_engine import BacktestParams, BacktestResult, run_backtest_engine
from .trading.runtime_config_service import resolve_runtime_config, validate_runtime_config
from .trading.guardrails import validate_backtest_guardrails, RISK_ENGINE_VERSION, PNL_ENGINE_VERSION
from .trading.cost_model import CostModelError
from .trading.cost_settings import (
    COST_MODEL_VERSION,
    PREVIEW_FINGERPRINT_KEY,
    PREVIEW_STALE_CODE,
    normalize_costs_section,
    resolve_cost_settings,
    validate_costs_for_execution,
    validate_costs_section,
)
from .market_data.price_basis import resolve_dataset_price_basis
from ..core.logging_config import get_activity_logger

logger = logging.getLogger(__name__)
activity_logger = get_activity_logger()


class BacktestError(Exception):
    pass


class MarketDataNotFoundError(BacktestError):
    pass


class InvalidDateRangeError(BacktestError):
    pass


class StrategyNotFoundError(BacktestError):
    pass


@dataclass(frozen=True)
class PinnedStrategyView:
    """Read-only view of one verified version of a user-authored strategy.

    Returned instead of the live Strategy row so nothing downstream (runtime config
    resolution) can read content that changed after the version was pinned.
    """
    id: str
    name: str
    default_runtime_config: dict[str, Any] | None
    creation_method: str | None
    strategy_version: dict[str, Any]


@dataclass
class BacktestServiceResponse:
    result: BacktestResult
    strategy_name: str
    instrument_symbol: str
    timeframe: str
    start_date: date
    end_date: date
    initial_capital: Decimal
    advanced_filter_impact: dict[str, Any] | None = None
    runtime_config: dict[str, Any] | None = None
    instrument_spec: dict[str, Any] | None = None
    warnings: list[str] | None = None
    rejected_trade_count: int = 0
    rejection_reasons: dict[str, int] | None = None

    @property
    def final_capital(self) -> Decimal:
        return Decimal(str(self.result.final_capital))

    @property
    def net_profit(self) -> Decimal:
        return self.final_capital - self.initial_capital

    @property
    def max_drawdown(self) -> Decimal:
        return Decimal(str(self.result.max_drawdown))

    @property
    def sharpe_ratio(self) -> Decimal:
        return Decimal(str(self.result.sharpe_ratio))

    @property
    def win_rate(self) -> Decimal:
        return Decimal(str(self.result.win_rate))

    @property
    def total_trades(self) -> int:
        return int(self.result.total_trades)


class BacktestService:
    # Shared by Standard and Funded Backtest; edit this one value to change both.
    HISTORICAL_WARMUP_CANDLES = 80_000

    @staticmethod
    def resolve_required_warmup_candles(source_code: str, timeframe: str) -> int:
        """Return the V9.6 native runtime warmup only for its exact DB entrypoint.

        Admin sandbox backtests historically used selected-window candles only.
        The V9.6 runtime rejects histories shorter than 80K M5 bars, so its
        sandbox path must fetch up to 80K strictly preceding M5 bars. This is
        narrowly keyed to the trusted entrypoint; unrelated user strategies
        keep the prior zero-warmup sandbox behavior.
        """
        source = str(source_code or "")
        normalized_timeframe = str(timeframe or "").upper().replace(" ", "").replace("_", "")
        exact_import = (
            "from strategies.v96_native_runtime import V96NativeIncrementalStrategy"
            in source
        )
        is_m5 = normalized_timeframe in {"M5", "5M", "5MIN", "5MINUTE"}
        return BacktestService.HISTORICAL_WARMUP_CANDLES if exact_import and is_m5 else 0

    @staticmethod
    async def run_backtest(
        db: AsyncSession,
        strategy_id: str,
        instrument_id: int,
        timeframe: str,
        start_date: date,
        end_date: date,
        initial_capital: Decimal = Decimal("100000"),
        advanced_filters: Any | None = None,
        runtime_config: dict[str, Any] | None = None,
        strategy_preset_id: str | None = None,
        timeframe_id: int | None = None,
        opportunity_mode: bool = False,
        progress_callback=None,
        activity_label: str = "BACKTEST",
        warmup_candles: int = 0,
        strategy_pin: dict[str, Any] | None = None,
    ) -> BacktestServiceResponse:
        if start_date > end_date:
            raise InvalidDateRangeError(f"Start date {start_date} must not be after end date {end_date}")

        async def emit_progress(progress: int, message: str) -> None:
            if progress_callback is None:
                return
            try:
                await progress_callback(int(progress), str(message))
            except Exception:
                # Progress visibility must never make a valid backtest fail.
                logger.exception("Backtest progress callback failed")

        run_started = time_module.perf_counter()
        resolved_timeframe = await BacktestService._resolve_timeframe(db, timeframe_id, timeframe)
        # Both Standard and Funded Backtest call this service. Load up to 80K
        # preceding candles for causal strategy/engine state, but never expose
        # them as selected-period trades or billable selected-period candles.
        # Explicit opt-in: other legacy/admin callers keep their old scope.
        warmup_requested = max(0, min(BacktestService.HISTORICAL_WARMUP_CANDLES, int(warmup_candles)))
        await emit_progress(35, f"Loading selected candles and up to {warmup_requested:,} historical warmup candles.")
        fetch_started = time_module.perf_counter()
        from .backtest_control import checkpoint
        checkpoint("candle_loading")
        market_data_df, selected_count, warmup_count = await BacktestService._fetch_market_data_with_warmup(
            db, instrument_id, resolved_timeframe, start_date, end_date,
            warmup_candles=warmup_requested,
        )
        fetch_seconds = time_module.perf_counter() - fetch_started
        await emit_progress(45, f"Loaded {warmup_count:,} warmup + {selected_count:,} selected candles. Preparing strategy.")
        activity_logger.info(
            "%s | warmup=%s/%s | selected=%s | timeframe=%s | range=%s..%s | %.2fs",
            activity_label, warmup_count, warmup_requested, selected_count,
            resolved_timeframe, start_date, end_date, fetch_seconds,
        )
        if selected_count == 0:
            raise MarketDataNotFoundError(
                f"No market data found for instrument {instrument_id}, timeframe {resolved_timeframe}, selected period {start_date} to {end_date}"
            )

        instrument = await BacktestService._get_instrument(db, instrument_id)
        instrument_symbol = str(getattr(instrument, "symbol", f"Instrument_{instrument_id}")) if instrument else f"Instrument_{instrument_id}"
        instrument_market = getattr(instrument, "market", None) if instrument else None
        instrument_spec = BacktestService._instrument_to_spec(instrument)

        market_data_df, advanced_filter_impact = apply_advanced_filters(
            market_data_df,
            advanced_filters,
            timeframe=resolved_timeframe,
            instrument_symbol=instrument_symbol,
            instrument_market=instrument_market,
        )
        selected_after_filters = int((pd.to_datetime(market_data_df["Date"]).dt.date >= start_date).sum()) if not market_data_df.empty else 0
        # UI filter impact and credit preview concern the user-selected period;
        # never include free historical context in those advertised counts.
        if advanced_filter_impact is not None:
            advanced_filter_impact.update(calculate_filter_impact(selected_count, selected_after_filters))
            advanced_filter_impact["summary"] = build_filter_summary(advanced_filters)
            advanced_filter_impact["historical_context_candles"] = int(len(market_data_df) - selected_after_filters)
        if selected_after_filters == 0:
            raise MarketDataNotFoundError(
                "No selected-period candles remain after applying advanced filters. Please widen the selected period or filters."
            )

        strategy, strategy_class, strategy_params, strategy_name = await BacktestService._get_strategy_details(
            db, strategy_id, strategy_pin=strategy_pin,
        )
        strategy_preset = await BacktestService._get_strategy_preset(db, strategy_preset_id, strategy_id)
        resolved_runtime_config = resolve_runtime_config(
            strategy=strategy,
            instrument=instrument,
            user_override=runtime_config,
            strategy_preset=strategy_preset,
        )
        # Capital in the payload remains source of truth for old API compatibility.
        resolved_runtime_config.setdefault("risk", {})["initial_capital"] = float(initial_capital)

        config_validation = validate_runtime_config(resolved_runtime_config)
        if not config_validation.get("valid"):
            raise BacktestError("Runtime config is invalid: " + "; ".join(config_validation.get("errors") or []))

        guardrail_result = validate_backtest_guardrails(
            resolved_runtime_config,
            instrument_spec,
            capital=float(initial_capital),
            candle_count=len(market_data_df),
        )
        if not guardrail_result.get("valid"):
            raise BacktestError(" ".join(guardrail_result.get("errors") or []))
        guardrail_warnings = list(guardrail_result.get("warnings") or [])
        if warmup_count < warmup_requested:
            guardrail_warnings.append(
                f"Only {warmup_count:,} of {warmup_requested:,} requested warmup candles were available. "
                "Historical context may differ from a full-history replay."
            )
        if isinstance(resolved_runtime_config.get("costs"), dict):
            # Resolve once, validate before execution, and persist the exact settings.
            resolved_costs = await BacktestService._resolve_costs(
                db, resolved_runtime_config["costs"], instrument, instrument_spec,
                timeframe=resolved_timeframe, start_date=start_date, end_date=end_date,
            )
            guardrail_warnings.extend(resolved_costs.get("warnings") or [])
            resolved_runtime_config["costs"] = resolved_costs
        merged_strategy_params = dict(strategy_params or {})
        if isinstance(resolved_runtime_config.get("strategy_params"), dict):
            merged_strategy_params.update(resolved_runtime_config.get("strategy_params") or {})

        backtest_params = BacktestParams(
            initial_capital=float(initial_capital),
            market=BacktestService._infer_market(instrument_market, instrument_symbol),
            trade_mode=BacktestService._infer_trade_mode(resolved_timeframe),
            rr_ratio=float((resolved_runtime_config.get("sl_tp") or {}).get("rr_ratio") or 2.0),
            capital_risk_pct=float((resolved_runtime_config.get("risk") or {}).get("risk_percent") or 0.01),
            price_risk_pct=float((resolved_runtime_config.get("sl_tp") or {}).get("fixed_price_risk_pct") or 0.002),
            use_strategy_sl_tp=bool((resolved_runtime_config.get("sl_tp") or {}).get("use_strategy_suggested_sl", False)),
            runtime_config=resolved_runtime_config,
            instrument_spec=instrument_spec,
            opportunity_mode=opportunity_mode,
            report_start_date=start_date,
        )

        await emit_progress(55, f"Executing {strategy_name} on {len(market_data_df):,} candles.")
        engine_started = time_module.perf_counter()
        heartbeat_seconds = max(30, int(os.getenv("BACKTEST_HEARTBEAT_LOG_SECONDS", "60") or 60))

        async def engine_heartbeat() -> None:
            while True:
                await asyncio.sleep(heartbeat_seconds)
                elapsed = time_module.perf_counter() - engine_started
                activity_logger.info(
                    "%s | strategy still running | strategy=%s | candles=%s | elapsed=%.0fs",
                    activity_label, strategy_name, len(market_data_df), elapsed,
                )

        heartbeat_task = asyncio.create_task(engine_heartbeat())
        try:
            # Strategy generation and candle-by-candle execution are CPU-bound.
            # Offloading them keeps the async worker responsive so progress/status
            # polling, timers and other API work do not look frozen.
            result = await asyncio.to_thread(
                run_backtest_engine,
                market_data_df,
                strategy_class,
                merged_strategy_params,
                backtest_params,
            )
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass

        engine_seconds = time_module.perf_counter() - engine_started
        await emit_progress(75, f"Strategy execution finished in {engine_seconds:.1f}s. Calculating metrics.")
        activity_logger.info(
            "%s | strategy finished | strategy=%s | candles=%s | trades=%s | engine=%.2fs | total=%.2fs",
            activity_label, strategy_name, len(market_data_df), int(getattr(result, "total_trades", 0) or 0),
            engine_seconds, time_module.perf_counter() - run_started,
        )
        result.warnings = list(dict.fromkeys([*(getattr(result, "warnings", []) or []), *guardrail_warnings]))
        result.summary = getattr(result, "summary", {}) or {}
        result.summary.update({
            "warmup_context": {
                "mode": "FIXED_PRECEDING_CANDLES",
                "requested_candles": warmup_requested,
                "loaded_candles": warmup_count,
                "processed_before_selected_start": max(0, len(market_data_df) - selected_after_filters),
                "selected_candles_after_filters": selected_after_filters,
                "report_start_date": start_date.isoformat(),
                "report_end_date": end_date.isoformat(),
                "signals_scope": "SELECTED_ENTRY_DATES",
                "strategy_diagnostics_scope": "FULL_WARMUP_PLUS_SELECTED_HISTORY",
            },
            "risk_engine_version": RISK_ENGINE_VERSION,
            "pnl_engine_version": PNL_ENGINE_VERSION,
            "warnings": result.warnings,
            "rejected_trade_count": int(getattr(result, "rejected_trade_count", 0) or 0),
            "rejection_reasons": getattr(result, "rejection_reasons", {}) or {},
        })
        result.summary.setdefault("cost_model", resolved_runtime_config.get("costs") or {"enabled": False, "model_version": COST_MODEL_VERSION})
        strategy_version = getattr(strategy, "strategy_version", None)
        if isinstance(strategy_version, dict):
            # Persisted with the report (professional_summary): which exact verified
            # version produced these trades. Reproducible from the verification snapshot.
            result.summary["strategy_version"] = dict(strategy_version)

        return BacktestServiceResponse(
            result=result,
            strategy_name=strategy_name,
            instrument_symbol=instrument_symbol,
            timeframe=resolved_timeframe,
            start_date=start_date,
            end_date=end_date,
            initial_capital=Decimal(str(initial_capital)),
            advanced_filter_impact=advanced_filter_impact,
            runtime_config=resolved_runtime_config,
            instrument_spec=instrument_spec,
            warnings=list(getattr(result, "warnings", []) or []),
            rejected_trade_count=int(getattr(result, "rejected_trade_count", 0) or 0),
            rejection_reasons=getattr(result, "rejection_reasons", {}) or {},
        )

    @staticmethod
    async def _resolve_costs(
        db: AsyncSession,
        costs_section: dict[str, Any],
        instrument: Instrument | None,
        instrument_spec: dict[str, Any],
        *,
        timeframe: str,
        start_date: date,
        end_date: date,
    ) -> dict[str, Any]:
        check = await BacktestService.check_trading_costs(
            db, costs_section, instrument, instrument_spec,
            timeframe=timeframe, start_date=start_date, end_date=end_date,
        )
        if not check["valid"]:
            raise BacktestError(check["errors"][0])
        return check["resolved"]

    @staticmethod
    def trading_costs_fingerprint(
        resolved: dict[str, Any],
        instrument: Any,
        *,
        timeframe: str,
        start_date: date,
        end_date: date,
        provenance: dict[str, Any] | None,
    ) -> str:
        """Hash of everything that decides the executed cost settings.

        Covers the resolved values (including any instrument default applied) and their
        sources, slippage policy, model version, the effective price basis, the instrument's
        declared basis, the request scope and the dataset's per-feed provenance. Computed
        only by the backend.
        """
        import hashlib
        import json

        def num(value: Any) -> Any:
            return None if value is None else str(Decimal(str(value)).normalize())

        material = {
            "model_version": resolved.get("model_version"),
            "price_basis": resolved.get("price_basis"),
            "spread_price": num(resolved.get("spread_price")),
            "commission_per_lot_round_turn": num(resolved.get("commission_per_lot_round_turn")),
            "slippage_price": num(resolved.get("slippage_price")),
            "slippage_on": resolved.get("slippage_on"),
            "sources": dict(sorted((resolved.get("sources") or {}).items())),
            "candle_counts_by_basis": dict(sorted((resolved.get("candle_counts_by_basis") or {}).items())),
            "provenance": {key: dict(value) for key, value in sorted((provenance or {}).items())},
            # Instrument defaults that are applied appear above as resolved values with source
            # INSTRUMENT_DEFAULT; defaults the user overrode cannot change the run, so they are
            # deliberately not part of the fingerprint.
            "instrument": {
                "id": getattr(instrument, "id", None),
                "historical_price_basis": getattr(instrument, "historical_price_basis", None),
            },
            "scope": {"timeframe": str(timeframe or "").strip().lower(), "start": str(start_date), "end": str(end_date)},
        }
        return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    @staticmethod
    async def check_trading_costs(
        db: AsyncSession,
        costs_section: Any,
        instrument: Instrument | None,
        instrument_spec: dict[str, Any] | None,
        *,
        timeframe: str,
        start_date: date,
        end_date: date,
    ) -> dict[str, Any]:
        """Resolve and validate a runtime ``costs`` section exactly as execution does, without raising.

        Shared by Run (through ``_resolve_costs``), the Standard/Funded previews and the
        pre-queue gates, so a preview can never disagree with the run it quotes.
        Returns ``{"valid", "errors", "resolved"}``; ``resolved`` carries the effective
        dataset price basis and the settings that would be executed.
        """
        if not isinstance(costs_section, dict):
            return {"valid": True, "errors": [], "resolved": None}
        section = normalize_costs_section(costs_section)
        if not section.get("enabled"):
            return {"valid": True, "errors": [], "resolved": resolve_cost_settings(section, instrument, price_basis=None)}
        shape_errors = validate_costs_section(section)
        if shape_errors:
            return {"valid": False, "errors": [f"Trading costs cannot be applied: {'; '.join(shape_errors)}"], "resolved": None}
        if instrument is None:
            return {"valid": False, "errors": ["Trading costs cannot be applied: instrument not found."], "resolved": None}
        basis = await resolve_dataset_price_basis(
            db, instrument=instrument, timeframe=timeframe,
            start=datetime.combine(start_date, time.min), end=datetime.combine(end_date, time.max),
        )
        expected = section.pop(PREVIEW_FINGERPRINT_KEY, None)
        resolved = resolve_cost_settings(section, instrument, price_basis=basis["price_basis"])
        resolved["candle_counts_by_basis"] = basis["candle_counts_by_basis"]
        resolved["fingerprint"] = BacktestService.trading_costs_fingerprint(
            resolved, instrument, timeframe=timeframe, start_date=start_date, end_date=end_date,
            provenance=basis.get("provenance"),
        )
        if expected is not None and expected != resolved["fingerprint"]:
            # Settings, price basis or data provenance changed since Preview: never run on them.
            return {
                "valid": False,
                "stale": True,
                "errors": [
                    "PREVIEW_STALE: trading-cost settings, the candle price basis or the market data changed "
                    "since Preview. Run Preview again before running."
                ],
                "resolved": resolved,
            }
        try:
            validate_costs_for_execution(resolved, instrument_spec or BacktestService._instrument_to_spec(instrument))
        except CostModelError as exc:
            return {"valid": False, "errors": [f"Trading costs cannot be applied: {exc}"], "resolved": resolved}
        return {"valid": True, "errors": [], "resolved": resolved}

    @staticmethod
    def preview_gate_error(costs_section: Any, check: dict[str, Any] | None) -> tuple[int, dict[str, Any]] | None:
        """HTTP status and detail that must block Run, or None.

        Enabled costs require the fingerprint of a current Preview; a mismatch is 409
        PREVIEW_STALE, invalid settings stay 422 TRADING_COSTS_INVALID.
        """
        if check is None or not isinstance(costs_section, dict):
            return None
        if check.get("stale"):
            return 409, {"code": PREVIEW_STALE_CODE, "message": check["errors"][0]}
        if not check.get("valid", True):
            return 422, {"code": "TRADING_COSTS_INVALID", "message": check["errors"][0]}
        enabled = bool((check.get("resolved") or {}).get("enabled"))
        if enabled and not str(costs_section.get(PREVIEW_FINGERPRINT_KEY) or "").strip():
            return 409, {
                "code": PREVIEW_STALE_CODE,
                "message": "PREVIEW_STALE: trading costs need a current Preview. Run Preview again before running.",
            }
        return None

    @staticmethod
    async def dataset_price_basis_preview(
        db: AsyncSession,
        instrument: Instrument | None,
        *,
        timeframe: str,
        start_date: date,
        end_date: date,
    ) -> dict[str, Any] | None:
        """Effective candle price basis for a request that sends no costs section.

        Lets the Studio show the verified basis (and only then offer instrument defaults)
        without enabling costs. Uses the same resolver as Run. None for non lot-based
        instruments, which never carry a cost model.
        """
        if instrument is None or str(getattr(instrument, "quantity_mode", "") or "").strip().upper() != "LOTS":
            return None
        basis = await resolve_dataset_price_basis(
            db, instrument=instrument, timeframe=timeframe,
            start=datetime.combine(start_date, time.min), end=datetime.combine(end_date, time.max),
        )
        return {
            "enabled": False,
            "valid": True,
            "errors": [],
            "warnings": [],
            "price_basis": basis["price_basis"],
            "candle_counts_by_basis": basis["candle_counts_by_basis"],
            "spread_price": None,
            "commission_per_lot_round_turn": None,
            "slippage_price": None,
            "slippage_on": None,
            "sources": {},
            "model_version": COST_MODEL_VERSION,
        }

    @staticmethod
    def trading_costs_preview(check: dict[str, Any]) -> dict[str, Any]:
        """Client-facing summary of ``check_trading_costs`` for preview responses."""
        resolved = check.get("resolved") or {}
        return {
            "enabled": bool(resolved.get("enabled")) or not check.get("valid", True),
            "valid": bool(check.get("valid", True)),
            "errors": list(check.get("errors") or []),
            "warnings": list(resolved.get("warnings") or []),
            "price_basis": resolved.get("price_basis"),
            "candle_counts_by_basis": resolved.get("candle_counts_by_basis") or {},
            "spread_price": resolved.get("spread_price"),
            "commission_per_lot_round_turn": resolved.get("commission_per_lot_round_turn"),
            "slippage_price": resolved.get("slippage_price"),
            "slippage_on": resolved.get("slippage_on"),
            "sources": resolved.get("sources") or {},
            "model_version": resolved.get("model_version") or COST_MODEL_VERSION,
            # Send back unchanged as runtime_config.costs.preview_fingerprint when running.
            "fingerprint": resolved.get("fingerprint") if check.get("valid", True) else None,
        }

    @staticmethod
    async def _fetch_market_data(
        db: AsyncSession,
        instrument_id: int,
        timeframe: str,
        start_date: date,
        end_date: date,
    ) -> pd.DataFrame:
        start_dt = datetime.combine(start_date, time.min)
        end_dt = datetime.combine(end_date, time.max)
        # Select raw scalar columns instead of materializing 1M+ SQLAlchemy ORM
        # MarketData objects. This substantially reduces memory and Python object
        # overhead for multi-year intraday backtests while preserving the exact
        # same candle values and chronological order.
        statement = (
                select(
                    MarketData.timestamp,
                    MarketData.open,
                    MarketData.high,
                    MarketData.low,
                    MarketData.close,
                    MarketData.volume,
                )
                .where(
                    MarketData.instrument_id == instrument_id,
                    MarketData.timeframe == timeframe,
                    MarketData.timestamp >= start_dt,
                    MarketData.timestamp <= end_dt,
                )
                .order_by(MarketData.timestamp.asc())
        )
        # Server-side cursor bounds temporary Row/Decimal allocations. Keep the
        # same conversion, ordering and every candle; warmup stays unchanged.
        frames = []
        stream = await db.stream(statement.execution_options(yield_per=10000))
        try:
            async for rows in stream.partitions(10000):
                frame = pd.DataFrame.from_records(rows, columns=["Date", "Open", "High", "Low", "Close", "Volume"])
                frame["Date"] = pd.to_datetime(frame["Date"])
                for column in ("Open", "High", "Low", "Close", "Volume"):
                    frame[column] = pd.to_numeric(frame[column], errors="coerce").fillna(0.0).astype(float)
                frames.append(frame)
        finally:
            await stream.close()
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    @staticmethod
    async def _fetch_market_data_with_warmup(
        db: AsyncSession,
        instrument_id: int,
        timeframe: str,
        start_date: date,
        end_date: date,
        *,
        warmup_candles: int = HISTORICAL_WARMUP_CANDLES,
    ) -> tuple[pd.DataFrame, int, int]:
        """Fetch exactly N available *preceding* DB bars, not N calendar minutes.

        Warmup is strictly before the selected start (never future data).
        The original _fetch_market_data API remains unchanged for billing,
        preview, chart lookups and other callers that need selected bars only.
        """
        selected = await BacktestService._fetch_market_data(
            db, instrument_id, timeframe, start_date, end_date
        )
        selected_count = len(selected)
        if selected.empty or warmup_candles <= 0:
            return selected, selected_count, 0

        start_dt = datetime.combine(start_date, time.min)
        rows = (
            await db.execute(
                select(
                    MarketData.timestamp,
                    MarketData.open,
                    MarketData.high,
                    MarketData.low,
                    MarketData.close,
                    MarketData.volume,
                )
                .where(
                    MarketData.instrument_id == instrument_id,
                    MarketData.timeframe == timeframe,
                    MarketData.timestamp < start_dt,
                )
                .order_by(MarketData.timestamp.desc())
                .limit(int(warmup_candles))
            )
        ).all()
        if not rows:
            return selected, selected_count, 0

        warmup = pd.DataFrame.from_records(
            reversed(rows), columns=["Date", "Open", "High", "Low", "Close", "Volume"]
        )
        warmup["Date"] = pd.to_datetime(warmup["Date"])
        for column in ("Open", "High", "Low", "Close", "Volume"):
            warmup[column] = pd.to_numeric(warmup[column], errors="coerce").fillna(0.0).astype(float)

        combined = pd.concat([warmup, selected], ignore_index=True)
        return combined, selected_count, len(warmup)

    @staticmethod
    async def _get_strategy_details(
        db: AsyncSession, strategy_id: str, strategy_pin: dict[str, Any] | None = None,
    ) -> Tuple[Strategy, Any, Dict[str, Any], str]:
        strategy = await db.get(Strategy, strategy_id)
        if not strategy:
            raise StrategyNotFoundError(f"Strategy with id {strategy_id} not found")
        params = strategy.parameters if isinstance(strategy.parameters, dict) else None
        if (isinstance(params, dict) and str(params.get("engine_mode") or "").upper() == "USER_SANDBOX") or getattr(strategy, "creation_method", None):
            # User-authored code: the exact pinned, verified version, executed only inside
            # the isolated sandbox child process. Never the live row's current content.
            from .strategy_sandbox.isolated import make_sandboxed_strategy_class
            from . import user_strategy_service as user_strategies

            try:
                pin = strategy_pin if strategy_pin is not None else await user_strategies.current_backtest_pin(db, strategy)
                snapshot = await user_strategies.resolve_pinned_content(db, strategy, pin)
            except user_strategies.StrategyVersionError as exc:
                raise StrategyNotFoundError(str(exc)) from exc
            strategy_class = make_sandboxed_strategy_class(snapshot["source_code"], str(strategy.name))
            # Runtime defaults come from the pinned version too (resolve_runtime_config
            # reads only default_runtime_config from this object).
            pinned_view = PinnedStrategyView(
                id=str(strategy.id),
                name=str(strategy.name),
                default_runtime_config=snapshot.get("default_runtime_config"),
                creation_method=snapshot.get("creation_method"),
                strategy_version=dict(pin),
            )
            return pinned_view, strategy_class, dict(snapshot.get("strategy_params") or {}), str(strategy.name)

        dynamic_requested = bool(
            isinstance(params, dict)
            and str(params.get("source_code") or "").strip()
            and str(params.get("engine_mode") or "").upper() == "DYNAMIC_DB"
        )

        if dynamic_requested:
            try:
                strategy_class, strategy_params, strategy_name = build_dynamic_strategy_entry(
                    strategy_id=str(strategy.id),
                    strategy_name=str(strategy.name),
                    db_parameters=params,
                )
                return strategy, strategy_class, strategy_params, strategy_name
            except (DynamicStrategyLoadError, DynamicStrategySecurityError, ValueError) as dynamic_exc:
                raise StrategyNotFoundError(f"Dynamic strategy load failed: {dynamic_exc}") from dynamic_exc

        try:
            strategy_class, strategy_params, strategy_name = resolve_strategy(
                strategy_id=str(strategy.id),
                strategy_name=str(strategy.name),
                db_parameters=params,
            )
        except ValueError as static_exc:
            if isinstance(params, dict) and str(params.get("source_code") or "").strip():
                try:
                    strategy_class, strategy_params, strategy_name = build_dynamic_strategy_entry(
                        strategy_id=str(strategy.id),
                        strategy_name=str(strategy.name),
                        db_parameters=params,
                    )
                except (DynamicStrategyLoadError, DynamicStrategySecurityError, ValueError) as dynamic_exc:
                    raise StrategyNotFoundError(
                        f"No static mapping found and dynamic strategy load failed: {dynamic_exc}"
                    ) from dynamic_exc
            else:
                raise StrategyNotFoundError(str(static_exc)) from static_exc
        return strategy, strategy_class, strategy_params, strategy_name

    @staticmethod
    async def _get_strategy_preset(db: AsyncSession, preset_id: str | None, strategy_id: str) -> StrategyRuntimePreset | None:
        if preset_id:
            preset = await db.get(StrategyRuntimePreset, str(preset_id))
            if preset and str(preset.strategy_id) == str(strategy_id) and bool(getattr(preset, "is_active", True)):
                return preset
            return None
        rows = (
            await db.execute(
                select(StrategyRuntimePreset).where(
                    StrategyRuntimePreset.strategy_id == str(strategy_id),
                    StrategyRuntimePreset.is_default == True,
                    StrategyRuntimePreset.is_active == True,
                )
            )
        ).scalars().all()
        return rows[0] if rows else None

    @staticmethod
    async def _get_instrument(db: AsyncSession, instrument_id: int) -> Instrument | None:
        return await db.get(Instrument, instrument_id)

    @staticmethod
    async def _get_instrument_details(db: AsyncSession, instrument_id: int | None) -> tuple[str, str | None]:
        """Return instrument symbol and market for preview/filter helpers.

        Some API preview paths historically called this helper directly while
        the service later consolidated instrument loading into _get_instrument.
        Keeping this compatibility method prevents advanced-filter cost preview
        from failing and keeps run_backtest behaviour unchanged.
        """
        if instrument_id is None:
            return "", None
        instrument = await BacktestService._get_instrument(db, instrument_id)
        if instrument is None:
            return f"Instrument_{instrument_id}", None
        return (
            str(getattr(instrument, "symbol", None) or f"Instrument_{instrument_id}"),
            getattr(instrument, "market", None),
        )

    @staticmethod
    def _instrument_to_spec(instrument: Instrument | None) -> dict[str, Any]:
        if instrument is None:
            return {}
        fields = [
            "id", "symbol", "name", "market", "asset_class", "base_currency", "quote_currency",
            "account_currency", "currency_symbol", "price_unit_name", "quantity_mode", "contract_size",
            "tick_size", "tick_value_per_lot", "pip_size", "min_quantity", "max_quantity",
            "quantity_step", "min_lot", "max_lot", "lot_step", "price_precision",
            "quantity_precision", "broker_symbol", "is_tradeable_backtest", "is_tradeable_live",
        ]
        spec: dict[str, Any] = {}
        for field in fields:
            value = getattr(instrument, field, None)
            if isinstance(value, Decimal):
                value = float(value)
            spec[field] = value
        spec["quantity_mode"] = str(spec.get("quantity_mode") or "SHARES").upper()
        spec["account_currency"] = spec.get("account_currency")
        spec["currency_symbol"] = spec.get("currency_symbol") or ("₹" if spec.get("account_currency") == "INR" else "$" if spec.get("account_currency") == "USD" else None)
        spec["tick_size"] = float(spec.get("tick_size")) if spec.get("tick_size") is not None else None
        spec["pip_size"] = float(spec.get("pip_size") or spec.get("tick_size")) if (spec.get("pip_size") is not None or spec.get("tick_size") is not None) else None
        return spec

    @staticmethod
    async def _resolve_timeframe(db: AsyncSession, timeframe_id: int | None, fallback: str) -> str:
        if timeframe_id is None:
            return fallback
        timeframe = await db.get(Timeframe, timeframe_id)
        return str(getattr(timeframe, "code", None) or fallback)

    @staticmethod
    def _infer_trade_mode(timeframe: str) -> str:
        tf = str(timeframe or '').lower()
        if tf in {'1m', '3m', '5m'}:
            return 'scalp'
        if tf in {'10m', '15m', '30m'}:
            return 'intraday'
        return 'swing'

    @staticmethod
    def _infer_market(instrument_market: Optional[str], symbol: str) -> str:
        market = str(instrument_market or '').upper()
        symbol_upper = str(symbol or '').upper()
        if market in {'CRYPTO', 'FOREX', 'INDIA'}:
            return market
        if any(token in symbol_upper for token in ['BTC', 'ETH', 'USDT']):
            return 'CRYPTO'
        if any(token in symbol_upper for token in ['XAU', 'EUR', 'GBP', 'JPY', 'USD']):
            return 'FOREX'
        return 'INDIA'

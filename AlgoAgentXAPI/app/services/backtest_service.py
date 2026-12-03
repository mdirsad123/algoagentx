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

        strategy, strategy_class, strategy_params, strategy_name = await BacktestService._get_strategy_details(db, strategy_id)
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
    async def _get_strategy_details(db: AsyncSession, strategy_id: str) -> Tuple[Strategy, Any, Dict[str, Any], str]:
        strategy = await db.get(Strategy, strategy_id)
        if not strategy:
            raise StrategyNotFoundError(f"Strategy with id {strategy_id} not found")
        params = strategy.parameters if isinstance(strategy.parameters, dict) else None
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

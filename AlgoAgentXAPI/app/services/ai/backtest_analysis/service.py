"""Backtest AI analysis service (Phase 4).

Flow for ``generate``:

1. Load the backtest *owned by the caller* (404 otherwise) and its saved closed trades.
2. Eligibility: status ``completed`` and at least ``MIN_TRADES_FOR_ANALYSIS`` closed trades (422).
3. Build the deterministic payload and its fingerprint (``payload.build_analysis_input``).
4. Cache: unless ``regenerate`` is requested, a completed analysis with the same fingerprint and
   prompt version is returned as-is: no provider call, no quota, no credits.
5. Concurrency: a ``pending`` row is inserted first; a partial unique index allows one pending
   analysis per backtest, so a simultaneous request gets 409 ``AI_ANALYSIS_IN_PROGRESS``.
6. The shared ``AIGateway`` enforces the kill switch, the plan entitlement, the daily limit and the
   admin-configured credit rule (no price is hard-coded), and logs content-free usage.
7. One provider call through the shared ``ProviderRouter`` (primary + optional fallback).
8. The reply is validated (Pydantic) and every finding's evidence is checked against the facts.
   Invalid output and provider failures are refunded and do not count toward the daily limit.

Nothing here writes to ``performance_metrics``, ``trades`` or ``strategies``.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.db.models import Instrument, PerformanceMetric, Strategy, Trade
from app.db.models.backtest_ai_analysis import BacktestAIAnalysis, BacktestAIAnalysisStatus as S
from app.services.ai.backtest_analysis.output import AnalysisOutputError, validate_analysis
from app.services.ai.backtest_analysis.payload import (
    MAX_TRADES_LOADED,
    MIN_TRADES_FOR_ANALYSIS,
    PROMPT_VERSION,
    AnalysisInput,
    BacktestContext,
    build_analysis_input,
)
from app.services.ai.backtest_analysis.prompt import SYSTEM_PROMPT, build_request
from app.services.ai.gateway import FEATURE_BACKTEST_AI_ANALYSIS, AI_FEATURES, AIGateway, user_ref
from app.core import rate_limit
from app.services.ai.providers import AIRequestRejected, AllProvidersFailed, ProviderRouter

logger = logging.getLogger("app.ai.backtest_analysis")

COMPLETED_STATUS = "completed"
# Abuse guard on new (non-cached) generation attempts, including ones that later fail. Separate
# from the plan's monthly allowance, which only counts pending + successful analyses.
GENERATION_ATTEMPTS = rate_limit.Limit("bt_ai_analysis_attempt", 20, 60 * 60)
# A pending row older than this is a crashed/abandoned request and no longer blocks new ones.
PENDING_STALE_AFTER = timedelta(minutes=5)
_TRADE_FIELDS = ("side", "pnl", "r_multiple", "risk_amount", "exit_type", "entry_time", "exit_time")
_PM_FIELDS = (
    "id", "user_id", "strategy_id", "instrument_id", "timeframe", "start_date", "end_date", "status",
    "initial_capital", "final_capital", "net_profit", "return_pct", "max_drawdown", "sharpe_ratio",
    "sortino_ratio", "calmar_ratio", "win_rate", "profit_factor", "expectancy", "avg_win", "avg_loss",
    "total_trades", "winning_trades", "losing_trades", "runtime_config_snapshot", "instrument_spec_snapshot",
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _error(status_code: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message, **extra})


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime) and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _is_postgres(db: AsyncSession) -> bool:
    try:
        return db.get_bind().dialect.name == "postgresql"
    except Exception:
        return False


def serialize_analysis(row: BacktestAIAnalysis, *, cached: bool = False, current_fingerprint: Optional[str] = None) -> dict[str, Any]:
    """API shape. Never includes the prompt, the raw reply, keys or other users' data."""
    data = {
        "id": str(row.id),
        "backtest_id": row.backtest_id,
        "status": row.status,
        "cached": cached,
        "regenerated": bool(row.regenerated),
        "prompt_version": row.prompt_version,
        "input_fingerprint": row.input_fingerprint,
        "provider": row.provider,
        "model": row.model,
        "trade_count": row.trade_count,
        "sample_size_level": row.sample_size_level,
        "credits_charged": int(row.credits_charged or 0),
        "created_at": _iso(row.created_at),
        "completed_at": _iso(row.completed_at),
        "analysis": row.analysis,
    }
    if current_fingerprint is not None:
        data["is_current"] = row.input_fingerprint == current_fingerprint and row.prompt_version == PROMPT_VERSION
    return data


class BacktestAIAnalysisService:
    def __init__(self, db: AsyncSession, router: ProviderRouter, *, gateway: Optional[AIGateway] = None, config: Any = None):
        if config is None:
            from app.core.config import settings as config
        self.db = db
        self.router = router
        self.cfg = config
        self.gateway = gateway or AIGateway(db, router, config=config)
        self.spec = AI_FEATURES[FEATURE_BACKTEST_AI_ANALYSIS]

    # ------------------------------------------------------------------ loading

    async def load_context(self, user_id: str, backtest_id: str) -> BacktestContext:
        """The caller's own backtest, or 404 (never reveals whether another user's backtest exists)."""
        not_found = _error(404, "BACKTEST_NOT_FOUND", "Backtest not found")
        if not backtest_id or len(backtest_id) > 64:
            raise not_found
        columns = [getattr(PerformanceMetric, name) for name in _PM_FIELDS]
        row = (
            await self.db.execute(select(PerformanceMetric).options(load_only(*columns)).where(PerformanceMetric.id == backtest_id))
        ).scalars().first()
        if row is None or str(row.user_id) != str(user_id):
            raise not_found

        from app.api.v1.backtest_history_analytics import resolve_run_currency
        from app.api.v1.backtests import _jsonish

        instrument = None
        if row.instrument_id is not None:
            instrument = (
                await self.db.execute(
                    select(Instrument.symbol, Instrument.asset_class, Instrument.account_currency, Instrument.currency_symbol)
                    .where(Instrument.id == row.instrument_id)
                )
            ).first()
        strategy_name = None
        if row.strategy_id:
            strategy_name = (await self.db.execute(select(Strategy.name).where(Strategy.id == row.strategy_id))).scalar()

        currency, _symbol = resolve_run_currency(
            instrument_spec_snapshot=row.instrument_spec_snapshot,
            instrument_symbol=getattr(instrument, "symbol", None),
            instrument_asset_class=getattr(instrument, "asset_class", None),
            instrument_account_currency=getattr(instrument, "account_currency", None),
            instrument_currency_symbol=getattr(instrument, "currency_symbol", None),
        )
        trades, truncated = await self._load_trades(str(row.id))
        runtime = _jsonish(row.runtime_config_snapshot)
        return BacktestContext(
            backtest_id=str(row.id),
            status=str(row.status or ""),
            currency=currency,
            strategy_name=strategy_name,
            instrument=getattr(instrument, "symbol", None),
            timeframe=row.timeframe,
            start_date=_iso(row.start_date),
            end_date=_iso(row.end_date),
            metrics={name: getattr(row, name, None) for name in _PM_FIELDS},
            runtime_config=runtime if isinstance(runtime, dict) else None,
            trades=trades,
            trades_truncated=truncated,
        )

    async def _load_trades(self, backtest_id: str) -> tuple[list[dict[str, Any]], bool]:
        """Saved closed-trade fields only (no prices, no free-text reasons, no candles)."""
        rows: list[dict[str, Any]] = []
        if _is_postgres(self.db):
            from app.api.v1.backtests import _table_columns_meta

            meta = {m["column_name"]: str(m.get("udt_name") or "").lower() for m in await _table_columns_meta(self.db, "trades")}
            fields = [name for name in _TRADE_FIELDS if name in meta]
            if "backtest_id" in meta and "pnl" in fields:
                condition = "backtest_id = :bid"
                if meta["backtest_id"] == "uuid":
                    try:
                        uuid.UUID(backtest_id)
                    except ValueError:
                        return [], False
                    condition = "backtest_id = CAST(:bid AS uuid)"
                order = "entry_time" if "entry_time" in fields else "pnl"
                result = await self.db.execute(
                    text(f"SELECT {', '.join(fields)} FROM trades WHERE {condition} ORDER BY {order} LIMIT :lim"),
                    {"bid": backtest_id, "lim": MAX_TRADES_LOADED + 1},
                )
                rows = [dict(r) for r in result.mappings().all()]
        else:
            try:
                bid = uuid.UUID(backtest_id)
            except ValueError:
                bid = None
            if bid is not None:
                result = await self.db.execute(
                    select(*[getattr(Trade, name) for name in _TRADE_FIELDS])
                    .where(Trade.backtest_id == bid)
                    .order_by(Trade.entry_time)
                    .limit(MAX_TRADES_LOADED + 1)
                )
                rows = [dict(r) for r in result.mappings().all()]
        if not rows:
            rows = await self._legacy_trade_details(backtest_id)
        truncated = len(rows) > MAX_TRADES_LOADED
        return [{k: r.get(k) for k in _TRADE_FIELDS} for r in rows[:MAX_TRADES_LOADED]], truncated

    async def _legacy_trade_details(self, backtest_id: str) -> list[dict[str, Any]]:
        """Older runs keep trades only in ``performance_metrics.trade_details`` (when that column exists)."""
        from app.api.v1.backtests import _normalise_trade_detail_rows, _table_columns_meta

        columns = {m["column_name"] for m in await _table_columns_meta(self.db, "performance_metrics")}
        if "trade_details" not in columns:
            return []
        value = (
            await self.db.execute(text("SELECT trade_details FROM performance_metrics WHERE id = :id"), {"id": backtest_id})
        ).scalar()
        return _normalise_trade_detail_rows(value)[: MAX_TRADES_LOADED + 1]

    def _input_budget(self) -> Optional[int]:
        limit = int(getattr(self.router, "max_input_chars", 0) or getattr(self.cfg, "ai_max_input_chars", 0) or 0)
        return max(limit - len(SYSTEM_PROMPT) - 200, 2000) if limit else None

    async def prepare(self, user_id: str, backtest_id: str) -> tuple[BacktestContext, AnalysisInput, Optional[dict[str, Any]]]:
        """Owned context + deterministic input + ineligibility reason (None when eligible)."""
        ctx = await self.load_context(user_id, backtest_id)
        analysis_input = build_analysis_input(ctx, max_chars=self._input_budget())
        reason = None
        if ctx.status.strip().lower() != COMPLETED_STATUS:
            reason = {"code": "BACKTEST_NOT_COMPLETED", "message": "AI analysis is available only for completed backtests."}
        elif analysis_input.trade_count < MIN_TRADES_FOR_ANALYSIS:
            reason = {
                "code": "INSUFFICIENT_TRADES",
                "message": (
                    f"This backtest has {analysis_input.trade_count} closed trades. At least {MIN_TRADES_FOR_ANALYSIS} are "
                    "needed for an AI analysis, and fewer than 30 is an insufficient sample for reliable conclusions."
                ),
            }
        return ctx, analysis_input, reason

    # ------------------------------------------------------------------ queries

    async def _latest(self, user_id: str, backtest_id: str, *, fingerprint: Optional[str] = None) -> Optional[BacktestAIAnalysis]:
        query = select(BacktestAIAnalysis).where(
            BacktestAIAnalysis.user_id == uuid.UUID(str(user_id)),
            BacktestAIAnalysis.backtest_id == backtest_id,
            BacktestAIAnalysis.status == S.COMPLETED,
        )
        if fingerprint is not None:
            query = query.where(
                BacktestAIAnalysis.input_fingerprint == fingerprint, BacktestAIAnalysis.prompt_version == PROMPT_VERSION
            )
        return (await self.db.execute(query.order_by(BacktestAIAnalysis.completed_at.desc()).limit(1))).scalars().first()

    async def _pending(self, backtest_id: str) -> Optional[BacktestAIAnalysis]:
        return (
            await self.db.execute(
                select(BacktestAIAnalysis).where(BacktestAIAnalysis.backtest_id == backtest_id, BacktestAIAnalysis.status == S.PENDING)
            )
        ).scalars().first()

    async def _expire_stale_pending(self, backtest_id: str) -> None:
        await self.db.execute(
            update(BacktestAIAnalysis)
            .where(
                BacktestAIAnalysis.backtest_id == backtest_id,
                BacktestAIAnalysis.status == S.PENDING,
                BacktestAIAnalysis.created_at < _utcnow() - PENDING_STALE_AFTER,
            )
            .values(status=S.FAILED, error_code="stale_pending", completed_at=_utcnow())
        )
        await self.db.commit()

    # ------------------------------------------------------------------ endpoints

    async def get(self, user_id: str, backtest_id: str) -> dict[str, Any]:
        ctx, analysis_input, reason = await self.prepare(user_id, backtest_id)
        latest = await self._latest(user_id, backtest_id)
        pending = await self._pending(backtest_id)
        in_progress = pending is not None and pending.created_at is not None and (
            (pending.created_at if pending.created_at.tzinfo else pending.created_at.replace(tzinfo=timezone.utc))
            > _utcnow() - PENDING_STALE_AFTER
        )
        return {
            "backtest_id": ctx.backtest_id,
            "analysis": serialize_analysis(latest, current_fingerprint=analysis_input.fingerprint) if latest else None,
            "in_progress": bool(in_progress),
            "eligibility": {
                "eligible": reason is None,
                "reason": reason,
                "sample_size": {k: analysis_input.sample[k] for k in ("level", "trade_count", "warnings")},
            },
            "feature": await self.gateway.status(FEATURE_BACKTEST_AI_ANALYSIS, user_id),
            # Allowance per plan from Admin Pricing Master (drives the upgrade modal; never trusted back).
            "plans": await self.gateway.allowances(self.spec),
        }

    async def generate(self, user_id: str, backtest_id: str, *, regenerate: bool = False) -> tuple[dict[str, Any], bool]:
        """Returns ``(analysis, created)``; ``created`` is False for a cache hit."""
        ctx, analysis_input, reason = await self.prepare(user_id, backtest_id)
        if reason is not None:
            raise _error(422, "AI_ANALYSIS_NOT_ELIGIBLE", reason["message"], reason=reason["code"],
                         sample_size={k: analysis_input.sample[k] for k in ("level", "trade_count", "warnings")})

        if not regenerate:
            cached = await self._latest(user_id, ctx.backtest_id, fingerprint=analysis_input.fingerprint)
            if cached is not None:
                return serialize_analysis(cached, cached=True, current_fingerprint=analysis_input.fingerprint), False

        # Cheap checks before any row is written (the gateway repeats them under its lock).
        await self.gateway.ensure_runtime_enabled(self.spec)
        if not self.router.available:
            raise _error(503, "AI_UNAVAILABLE", "Backtest AI analysis is temporarily unavailable.")
        await self.gateway.usage_limit(self.spec, user_id)
        if await rate_limit.hit(GENERATION_ATTEMPTS, f"user:{user_id}") > GENERATION_ATTEMPTS.max_hits:
            raise _error(429, "AI_RATE_LIMITED", "Too many AI analysis attempts. Please wait a while and try again.",
                         retry_after_seconds=GENERATION_ATTEMPTS.window_seconds)

        await self._expire_stale_pending(ctx.backtest_id)
        analysis_id = uuid.uuid4()
        self.db.add(BacktestAIAnalysis(
            id=analysis_id, user_id=uuid.UUID(str(user_id)), backtest_id=ctx.backtest_id, status=S.PENDING,
            prompt_version=PROMPT_VERSION, input_fingerprint=analysis_input.fingerprint, regenerated=bool(regenerate),
            trade_count=analysis_input.trade_count, sample_size_level=analysis_input.sample["level"], created_at=_utcnow(),
        ))
        try:
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            raise _error(409, "AI_ANALYSIS_IN_PROGRESS", "An analysis for this backtest is already running. Please wait for it to finish.") from None

        max_tokens = int(getattr(self.cfg, self.spec.max_output_tokens_setting, 0) or 1200)
        request = build_request(analysis_input.payload, max_output_tokens=max_tokens)
        input_chars = len(request.system) + sum(len(m.content) for m in request.messages)
        try:
            reservation = await self.gateway.reserve(
                FEATURE_BACKTEST_AI_ANALYSIS, user_id, idempotency_key=f"analysis:{analysis_id}", input_chars=input_chars
            )
        except HTTPException:
            # Refused by quota/credits/limits before any AI call: no analysis attempt to keep.
            await self.db.execute(delete(BacktestAIAnalysis).where(BacktestAIAnalysis.id == analysis_id))
            await self.db.commit()
            raise

        try:
            result = await self.gateway.call(reservation, request)  # AC-2 routed provider + token limits
        except AIRequestRejected as exc:
            await self.gateway.fail(reservation, exc.code.lower())
            await self._finish(analysis_id, S.FAILED, error_code=exc.code.lower())
            raise _error(413 if exc.code == "AI_INPUT_TOO_LARGE" else 503, exc.code, str(exc)) from None
        except AllProvidersFailed as exc:
            await self.gateway.fail(reservation, exc.error_kind, attempts=len(exc.errors))
            await self._finish(analysis_id, S.FAILED, error_code=f"provider_{exc.error_kind}"[:60])
            raise _error(503, "AI_PROVIDER_UNAVAILABLE", "Backtest AI analysis is temporarily unavailable. You were not charged.") from None
        except BaseException:
            await self.gateway.fail(reservation, "internal_error")
            await self._finish(analysis_id, S.FAILED, error_code="internal_error")
            raise

        try:
            analysis = validate_analysis(result.text, analysis_input.facts, analysis_input.sample)
        except AnalysisOutputError as exc:
            await self.gateway.fail(reservation, f"invalid_output:{exc}"[:60], attempts=result.attempts)
            await self._finish(analysis_id, S.FAILED, error_code=f"invalid_output_{exc}"[:60], provider=result.provider, model=result.model)
            raise _error(502, "AI_ANALYSIS_INVALID_OUTPUT",
                         "The AI response could not be verified against your backtest data. You were not charged; please try again.") from None

        usage = result.usage()
        row = await self.db.get(BacktestAIAnalysis, analysis_id)
        row.status = S.COMPLETED
        row.provider = usage["provider"]
        row.model = (usage["model"] or "")[:120]
        row.analysis = analysis
        row.credits_charged = reservation.credits_charged
        row.usage_log_id = reservation.usage_id
        row.input_tokens = usage["input_tokens"]
        row.output_tokens = usage["output_tokens"]
        row.latency_ms = usage["latency_ms"]
        row.completed_at = _utcnow()
        await self.gateway.complete(reservation, result)  # commits the analysis row together with the usage row
        logger.info(
            "ai.backtest_analysis user=%s analysis=%s trades=%d sample=%s dropped=%d",
            user_ref(user_id), analysis_id, analysis_input.trade_count, analysis_input.sample["level"],
            analysis["verification"]["items_dropped_unverified"],
        )
        return serialize_analysis(row, cached=False, current_fingerprint=analysis_input.fingerprint), True

    async def _finish(self, analysis_id: uuid.UUID, status: str, *, error_code: Optional[str] = None,
                      provider: Optional[str] = None, model: Optional[str] = None) -> None:
        row = await self.db.get(BacktestAIAnalysis, analysis_id)
        if row is None:
            return
        row.status = status
        row.error_code = error_code
        row.provider = provider or row.provider
        row.model = (model or row.model or None)
        row.completed_at = _utcnow()
        await self.db.commit()

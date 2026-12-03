from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.config import settings
from ...db.models import BrokerAccount, LiveMarketCandle, LiveTradeLog, StrategyDeployment
from ..brokers.factory import get_broker_adapter, get_broker_code


def _decimal(value: Any, default: str = "0") -> Decimal:
    try:
        if value is None or value == "":
            return Decimal(default)
        return Decimal(str(value))
    except Exception:
        return Decimal(default)


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        timestamp = float(value)
        return datetime.fromtimestamp(timestamp / 1000 if abs(timestamp) > 10_000_000_000 else timestamp, tz=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return datetime.now(timezone.utc)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)



def _timeframe_minutes(timeframe: str) -> int:
    tf = str(timeframe or "").strip().lower()
    aliases = {"m1": 1, "1m": 1, "m5": 5, "5m": 5, "m15": 15, "15m": 15, "m30": 30, "30m": 30, "h1": 60, "1h": 60, "h4": 240, "4h": 240, "d1": 1440, "1d": 1440}
    if tf in aliases:
        return aliases[tf]
    import re
    match = re.match(r"^(\d+)\s*([mhd])", tf)
    if match:
        n = max(1, int(match.group(1)))
        unit = match.group(2)
        return n if unit == "m" else n * 60 if unit == "h" else n * 1440
    return 1


def _is_candle_closed(candle_time: datetime, timeframe: str, *, now: datetime | None = None, grace_seconds: int = 2) -> bool:
    if candle_time.tzinfo is None:
        candle_time = candle_time.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    close_time = candle_time + timedelta(minutes=_timeframe_minutes(timeframe))
    return now >= close_time + timedelta(seconds=max(0, int(grace_seconds or 0)))

def _candle_payload(row: LiveMarketCandle) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "deployment_id": str(row.deployment_id) if row.deployment_id else None,
        "broker_account_id": str(row.broker_account_id) if row.broker_account_id else None,
        "symbol": row.symbol,
        "timeframe": row.timeframe,
        "candle_time": row.candle_time,
        "open": row.open,
        "high": row.high,
        "low": row.low,
        "close": row.close,
        "volume": row.volume,
        "source": row.source,
        "is_closed": row.is_closed,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def _write_log(db: AsyncSession, deployment: StrategyDeployment, event_type: str, message: str, level: str = "INFO", metadata: dict | None = None) -> None:
    db.add(LiveTradeLog(
        deployment_id=deployment.id,
        user_id=deployment.user_id,
        event_type=event_type,
        level=level,
        message=message,
        metadata_json=metadata or {},
    ))


def _broker_source(broker: BrokerAccount) -> str:
    return get_broker_code(broker)


def _resolve_symbol(deployment: StrategyDeployment, broker: BrokerAccount) -> str:
    source = _broker_source(broker)
    if source == "UPSTOX":
        return str(getattr(deployment, "instrument_key", None) or getattr(deployment, "broker_symbol", None) or deployment.instrument).strip()
    return str(getattr(deployment, "broker_symbol", None) or deployment.instrument).strip()


async def _get_deployment_and_broker(db: AsyncSession, deployment_id: UUID) -> tuple[StrategyDeployment, BrokerAccount, str]:
    deployment = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == deployment_id))).scalar_one_or_none()
    if deployment is None:
        raise HTTPException(status_code=404, detail="Deployment not found")
    if not deployment.broker_account_id:
        raise HTTPException(status_code=400, detail="Candle snapshot requires a linked broker account")
    broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
    if broker is None:
        raise HTTPException(status_code=404, detail="Broker account not found")
    source = _broker_source(broker)
    if source not in {"MT5", "UPSTOX", "CTRADER", "CTRADER_API", "TRADELOCKER"}:
        raise HTTPException(status_code=400, detail=f"Unsupported candle broker provider: {source}")
    if broker.status != "CONNECTED":
        raise HTTPException(status_code=400, detail=f"{source} broker account must be CONNECTED before refreshing candles")
    if source == "UPSTOX" and not _resolve_symbol(deployment, broker):
        raise HTTPException(status_code=400, detail="Upstox deployment requires instrument_key or broker_symbol")
    return deployment, broker, source


# Process-local de-duplication of identical TradeLocker history reads. Several
# deployments on the same broker account/symbol/timeframe previously issued
# one REST request each for the very same closed candle. Concurrent callers now
# share one in-flight request, and a just-completed response is reused for a
# short window. Only broker OHLCV is shared: every deployment still persists
# its own rows, and nothing is synthesized.
_RATES_INFLIGHT: dict[tuple[str, str, str], tuple[asyncio.Future, int, int, datetime]] = {}
_RATES_RECENT: dict[tuple[str, str, str], tuple[float, int, list, int, datetime]] = {}
_RATES_SHARE_SOURCES = {"TRADELOCKER"}
CLOSE_GRACE_SECONDS = 2


def _rates_reuse_seconds() -> float:
    return max(0.0, float(getattr(settings, "live_tradelocker_rates_reuse_seconds", 2.0) or 0.0))


def closed_bucket(moment: datetime, timeframe: str) -> int:
    """Index of the newest candle that is CLOSED (+grace) at ``moment``.

    Two reads share a response only when they agree on this index: a response
    requested before a candle's close (+grace) can never stand in for a read
    made after it, so a just-closed candle is never missed or mislabelled.
    """
    seconds = _timeframe_minutes(timeframe) * 60
    return int((moment.timestamp() - CLOSE_GRACE_SECONDS) // seconds)


def reset_shared_rates_cache() -> None:
    """Test helper; never required in production."""
    _RATES_INFLIGHT.clear()
    _RATES_RECENT.clear()


async def fetch_rates_shared(adapter: Any, *, source: str, broker_account_id: Any, symbol: str,
                             timeframe: str, count: int) -> tuple[list, bool, datetime]:
    """Return (rates, shared, requested_at).

    requested_at is when the broker request that produced ``rates`` was sent;
    candle closedness must be judged against it, never against persist time.
    Identical concurrent requests in the same closed-candle bucket hit the
    broker once.
    """
    requested_at = datetime.now(timezone.utc)
    if source not in _RATES_SHARE_SOURCES:
        return await adapter.get_rates(symbol, timeframe, count), False, requested_at
    key = (str(broker_account_id), str(symbol).strip().upper(), str(timeframe).strip().upper())
    bucket = closed_bucket(requested_at, timeframe)
    reuse = _rates_reuse_seconds()
    recent = _RATES_RECENT.get(key)
    if (recent and reuse > 0 and time.monotonic() - recent[0] <= reuse and recent[1] >= count
            and recent[3] == bucket):
        return recent[2], True, recent[4]
    inflight = _RATES_INFLIGHT.get(key)
    if (inflight is not None and not inflight[0].done() and inflight[1] >= count
            and inflight[2] == bucket):
        # Shield: a caller timing out must not cancel another caller's request.
        return await asyncio.shield(inflight[0]), True, inflight[3]

    async def _request() -> list:
        rates = await adapter.get_rates(symbol, timeframe, count)
        _RATES_RECENT[key] = (time.monotonic(), count, rates, bucket, requested_at)
        return rates

    future = asyncio.ensure_future(_request())
    _RATES_INFLIGHT[key] = (future, count, bucket, requested_at)

    def _release(done: asyncio.Future, key=key) -> None:
        current = _RATES_INFLIGHT.get(key)
        if current is not None and current[0] is done:
            _RATES_INFLIGHT.pop(key, None)
        if not done.cancelled():
            done.exception()  # mark retrieved; callers receive it via await

    future.add_done_callback(_release)
    return await asyncio.shield(future), False, requested_at


async def refresh_deployment_candles(db: AsyncSession, deployment_id: UUID, count: int = 300, *, allow_empty: bool = False,
                                     lightweight: bool = False, before: datetime | None = None) -> dict[str, Any]:
    """Fetch and persist closed broker candles.

    lightweight=True is the hot polling path: no per-poll STARTED/NO_NEW log
    rows, one batched upsert, and no full-table candle count. Interactive and
    backfill callers keep the original diagnostics.
    """
    started = time.perf_counter()
    deployment, broker, source = await _get_deployment_and_broker(db, deployment_id)
    # ``before`` = bounded, paginated broker history older than that open time
    # (missing-candle recovery beyond a single short window). Never synthesized.
    max_count = 2000
    if before is not None:
        max_count = max(120, int(getattr(settings, "live_tradelocker_gap_backfill_max_bars", 6000)))
    safe_count = max(1, min(int(count or 300), max_count))
    resolved_symbol = _resolve_symbol(deployment, broker)
    if not lightweight:
        await _write_log(db, deployment, "CANDLE_REFRESH_STARTED", f"{source} candle refresh started for {resolved_symbol} {deployment.timeframe}", metadata={"count": safe_count, "source": source})

    adapter = get_broker_adapter(broker, db)
    timings: dict[str, float] = {"db_load_ms": round((time.perf_counter() - started) * 1000, 1)}
    rest_started = time.perf_counter()
    shared = False
    try:
        if before is not None and source == "TRADELOCKER" and hasattr(adapter, "get_rates_history"):
            requested_at = datetime.now(timezone.utc)
            rates = await adapter.get_rates_history(resolved_symbol, deployment.timeframe, safe_count,
                                                    before=before if before.tzinfo else before.replace(tzinfo=timezone.utc))
        else:
            rates, shared, requested_at = await fetch_rates_shared(
                adapter, source=source, broker_account_id=broker.id, symbol=resolved_symbol,
                timeframe=deployment.timeframe, count=safe_count,
            )
    except Exception as exc:
        message = str(exc)
        await _write_log(db, deployment, "CANDLE_REFRESH_FAILED", message, "ERROR", {"source": source, "symbol": resolved_symbol})
        await db.commit()
        raise HTTPException(status_code=400, detail=message)

    if rates and rates[0].get("success") is False:
        message = str(rates[0].get("message") or f"{source} candle refresh failed")
        await _write_log(db, deployment, "CANDLE_REFRESH_FAILED", message, "ERROR", {"response": rates[0], "source": source})
        await db.commit()
        raise HTTPException(status_code=400, detail=message)

    if not rates:
        # A successful TradeLocker REST response can contain no published bars
        # during a weekend/session pause or a temporarily delayed data feed.
        # The independent live poller opts into this non-error result so its
        # M5-boundary backoff runs. Other callers preserve their prior behavior.
        if source == "TRADELOCKER" and allow_empty:
            timings["rest_ms"] = round((time.perf_counter() - rest_started) * 1000, 1)
            if not lightweight:
                await _write_log(
                    db, deployment, "CANDLE_REFRESH_NO_NEW_CANDLE",
                    f"No new broker candles available for {resolved_symbol} {deployment.timeframe}",
                    metadata={"source": source, "symbol": resolved_symbol, "timeframe": deployment.timeframe},
                )
                await db.commit()
            else:
                await db.rollback()
            return {
                "timings_ms": timings,
                "shared_request": shared,
                "source": source,
                "symbol": deployment.instrument,
                "resolved_symbol": resolved_symbol,
                "timeframe": deployment.timeframe,
                "requested_count": safe_count,
                "upserted_count": 0,
                "latest_candle_time": None,
                "no_new_candle": True,
            }
        if source == "MT5":
            message = f"No candles returned from MT5 Agent for {resolved_symbol} {deployment.timeframe}. In MT5, open Market Watch → Show All, open the symbol chart once, then refresh candles again."
        else:
            message = f"No candles returned from {source} for {resolved_symbol} {deployment.timeframe}."
        await _write_log(db, deployment, "CANDLE_REFRESH_FAILED", message, "WARNING", {"source": source, "symbol": resolved_symbol, "timeframe": deployment.timeframe})
        await db.commit()
        raise HTTPException(status_code=400, detail=message)

    timings["rest_ms"] = round((time.perf_counter() - rest_started) * 1000, 1)
    persist_started = time.perf_counter()
    upserted = 0
    skipped_forming = 0
    # Closedness is judged at the moment the broker request was SENT: a bar
    # still forming at request time is never stored as closed, even if the
    # response is persisted (or shared) after its nominal close.
    now_utc = requested_at
    batch_values: list[dict[str, Any]] = []
    for item in rates:
        if item.get("success") is False:
            continue
        candle_time = _parse_dt(item.get("candle_time"))
        # MT5/Upstox timestamps are candle OPEN times. Do not save the currently
        # forming candle as closed; the strategy runner must only see candles
        # whose full timeframe has completed. Example: M5 candle 20:05 becomes
        # eligible after 20:10:02.
        if not _is_candle_closed(candle_time, deployment.timeframe, now=now_utc, grace_seconds=2):
            skipped_forming += 1
            continue
        row_symbol = str(item.get("symbol") or resolved_symbol)
        values = {
            "deployment_id": deployment.id,
            "broker_account_id": broker.id,
            "symbol": row_symbol,
            "timeframe": deployment.timeframe,
            "candle_time": candle_time,
            "open": _decimal(item.get("open")),
            "high": _decimal(item.get("high")),
            "low": _decimal(item.get("low")),
            "close": _decimal(item.get("close")),
            "volume": _decimal(item.get("volume")) if item.get("volume") is not None else None,
            "source": source,
            "is_closed": True,
            "raw_payload": item.get("raw_payload") or {},
            # PostgreSQL now() is the *transaction start*, which may precede
            # the broker REST call. Record the actual ingestion moment instead.
            # ON CONFLICT intentionally preserves the original first-ingest time.
            "created_at": datetime.now(timezone.utc),
        }
        if lightweight:
            batch_values.append(values)
            upserted += 1
            continue
        stmt = insert(LiveMarketCandle).values(**values)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_live_market_candles_dep_symbol_tf_time",
            set_={
                "broker_account_id": values["broker_account_id"],
                "open": values["open"],
                "high": values["high"],
                "low": values["low"],
                "close": values["close"],
                "volume": values["volume"],
                "source": values["source"],
                "is_closed": values["is_closed"],
                "raw_payload": values["raw_payload"],
                "updated_at": func.now(),
            },
        )
        await db.execute(stmt)
        upserted += 1

    if batch_values:
        # One round trip for the hot path; identical conflict semantics.
        stmt = insert(LiveMarketCandle).values(batch_values)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_live_market_candles_dep_symbol_tf_time",
            set_={
                "broker_account_id": stmt.excluded.broker_account_id,
                "open": stmt.excluded.open,
                "high": stmt.excluded.high,
                "low": stmt.excluded.low,
                "close": stmt.excluded.close,
                "volume": stmt.excluded.volume,
                "source": stmt.excluded.source,
                "is_closed": stmt.excluded.is_closed,
                "raw_payload": stmt.excluded.raw_payload,
                "updated_at": func.now(),
            },
        )
        await db.execute(stmt)

    await _write_log(db, deployment, "CANDLE_REFRESH_COMPLETED", f"{source} candle refresh stored {upserted} closed candles", metadata={"count": safe_count, "stored": upserted, "skipped_forming": skipped_forming, "source": source, "shared_request": shared})
    await db.commit()
    timings["persist_ms"] = round((time.perf_counter() - persist_started) * 1000, 1)

    latest_rows = await get_latest_closed_candles(db, deployment_id, limit=5)
    latest = latest_rows[0] if latest_rows else None
    # The full count scans every stored candle (80K+ per deployment); the
    # polling hot path does not use it.
    total_count = None if lightweight else int((await db.execute(select(func.count(LiveMarketCandle.id)).where(LiveMarketCandle.deployment_id == deployment_id))).scalar() or 0)
    next_closed_expected_at = None
    latest_close_time = None
    latest_ingested_at = None
    ingestion_latency_seconds = None
    latest_open_time = latest.get("candle_time") if latest else None
    if latest_open_time:
        try:
            base_dt = latest_open_time if isinstance(latest_open_time, datetime) else _parse_dt(latest_open_time)
            latest_close_time = base_dt + timedelta(minutes=_timeframe_minutes(deployment.timeframe))
            next_closed_expected_at = base_dt + timedelta(minutes=_timeframe_minutes(deployment.timeframe) * 2, seconds=2)
            created_value = latest.get("created_at") if latest else None
            if created_value:
                latest_ingested_at = created_value if isinstance(created_value, datetime) else _parse_dt(created_value)
                ingestion_latency_seconds = max(0.0, (latest_ingested_at - latest_close_time).total_seconds())
        except Exception:
            next_closed_expected_at = None
            latest_close_time = None
            latest_ingested_at = None
            ingestion_latency_seconds = None
    return {
        "source": source,
        "symbol": deployment.instrument,
        "resolved_symbol": latest.get("symbol") if latest else resolved_symbol,
        "broker_symbol": getattr(deployment, "broker_symbol", None),
        "instrument_key": getattr(deployment, "instrument_key", None) or (resolved_symbol if source == "UPSTOX" else None),
        "timeframe": deployment.timeframe,
        "requested_count": safe_count,
        "stored_count": total_count,
        "upserted_count": upserted,
        "skipped_forming_count": skipped_forming,
        "latest_candle_time": latest.get("candle_time") if latest else None,
        "latest_candle_close_time": latest_close_time,
        "latest_ingested_at": latest_ingested_at,
        "ingestion_latency_seconds": round(ingestion_latency_seconds, 3) if ingestion_latency_seconds is not None else None,
        "candle_time_semantics": "OPEN_TIME",
        "server_time": datetime.now(timezone.utc),
        "latest_close": latest.get("close") if latest else None,
        "next_closed_candle_expected_at": next_closed_expected_at,
        "candles": latest_rows,
        "shared_request": shared,
        "timings_ms": {**timings, "total_ms": round((time.perf_counter() - started) * 1000, 1)},
    }


async def get_deployment_candle_history_status(
    db: AsyncSession,
    deployment: StrategyDeployment,
    required_count: int,
    *,
    through_candle_time: datetime | None = None,
) -> dict[str, Any]:
    """Return history readiness without performing any broker I/O.

    This is intentionally cheap and is safe to call from compatibility checks,
    dry tests and the strategy runner. Heavy history backfill belongs to the
    dedicated background history worker.
    """
    max_bars = max(1000, int(getattr(settings, "live_strategy_history_max_bars", 200000) or 200000))
    required = max(20, min(int(required_count or 20), max_bars))
    filters = [
        LiveMarketCandle.deployment_id == deployment.id,
        LiveMarketCandle.is_closed.is_(True),
    ]
    if through_candle_time is not None:
        filters.append(LiveMarketCandle.candle_time <= through_candle_time)
    stored = int((await db.execute(select(func.count(LiveMarketCandle.id)).where(*filters))).scalar() or 0)
    return {
        "required_count": required,
        "stored_count": stored,
        "missing_count": max(0, required - stored),
        "ready": stored >= required,
    }


async def ensure_deployment_candle_history(
    db: AsyncSession,
    deployment: StrategyDeployment,
    required_count: int,
    *,
    through_candle_time: datetime | None = None,
) -> dict[str, Any]:
    """Background-safe strategy warm-up with incremental cTrader commits.

    This function may be expensive and should be called only by the dedicated
    history worker. For cTrader it fetches older history in small pages and
    commits each page so progress is visible and restarts resume from the oldest
    stored candle instead of starting over.
    """
    max_bars = max(1000, int(getattr(settings, "live_strategy_history_max_bars", 200000) or 200000))
    # Keep cTrader wire requests small, but reuse one authorized broker session
    # for several pages.  The adapter pages internally using page_size, while
    # this service commits progress in moderate chunks.  This avoids opening
    # ~20 websocket sessions for a 20k warm-up and disturbing the persistent
    # market feed.
    page_size = max(100, min(int(getattr(settings, "live_strategy_history_page_size", 1000) or 1000), 2000))
    chunk_bars = max(page_size, min(int(getattr(settings, "live_strategy_history_chunk_bars", 5000) or 5000), 10000))
    required = max(20, min(int(required_count or 20), max_bars))

    def _filters() -> list[Any]:
        items: list[Any] = [
            LiveMarketCandle.deployment_id == deployment.id,
            LiveMarketCandle.is_closed.is_(True),
        ]
        if through_candle_time is not None:
            items.append(LiveMarketCandle.candle_time <= through_candle_time)
        return items

    filters = _filters()
    existing = int((await db.execute(select(func.count(LiveMarketCandle.id)).where(*filters))).scalar() or 0)
    if existing >= required:
        return {"required_count": required, "stored_count": existing, "backfilled": 0, "ready": True}

    _, broker, source = await _get_deployment_and_broker(db, deployment.id)
    resolved_symbol = _resolve_symbol(deployment, broker)
    adapter = get_broker_adapter(broker, db)
    history_fetch = getattr(adapter, "get_rates_history", None)
    total_backfilled = 0

    async def persist_rates(rates: list[dict[str, Any]] | None) -> int:
        pending_values: list[dict[str, Any]] = []
        now_utc = datetime.now(timezone.utc)
        for item in rates or []:
            if not isinstance(item, dict) or item.get("success") is False:
                continue
            candle_time = _parse_dt(item.get("candle_time"))
            if through_candle_time is not None and candle_time > through_candle_time:
                continue
            if not _is_candle_closed(candle_time, deployment.timeframe, now=now_utc, grace_seconds=2):
                continue
            pending_values.append({
                "deployment_id": deployment.id,
                "broker_account_id": broker.id,
                "symbol": str(item.get("symbol") or resolved_symbol),
                "timeframe": deployment.timeframe,
                "candle_time": candle_time,
                "open": _decimal(item.get("open")),
                "high": _decimal(item.get("high")),
                "low": _decimal(item.get("low")),
                "close": _decimal(item.get("close")),
                "volume": _decimal(item.get("volume")) if item.get("volume") is not None else None,
                "source": source,
                "is_closed": True,
                "raw_payload": item.get("raw_payload") or {},
            })
        if not pending_values:
            return 0
        for offset in range(0, len(pending_values), 500):
            batch = pending_values[offset : offset + 500]
            stmt = insert(LiveMarketCandle).values(batch)
            stmt = stmt.on_conflict_do_update(
                constraint="uq_live_market_candles_dep_symbol_tf_time",
                set_={
                    "broker_account_id": stmt.excluded.broker_account_id,
                    "open": stmt.excluded.open,
                    "high": stmt.excluded.high,
                    "low": stmt.excluded.low,
                    "close": stmt.excluded.close,
                    "volume": stmt.excluded.volume,
                    "source": stmt.excluded.source,
                    "is_closed": True,
                    "raw_payload": stmt.excluded.raw_payload,
                    "updated_at": func.now(),
                },
            )
            await db.execute(stmt)
        await db.commit()
        return len(pending_values)

    # cTrader and TradeLocker both support an exclusive backwards cursor. Each
    # page is committed before requesting older candles, so a rate limit or
    # worker restart resumes from the oldest stored candle rather than fetching
    # the same most-recent 30,000 bars again. The legacy bulk path below remains
    # available for MT5 and other adapters.
    if source in {"CTRADER", "CTRADER_API", "TRADELOCKER"} and callable(history_fetch):
        no_progress_rounds = 0
        while existing < required:
            oldest = (await db.execute(
                select(func.min(LiveMarketCandle.candle_time)).where(*filters)
            )).scalar_one_or_none()
            before = oldest - timedelta(seconds=1) if isinstance(oldest, datetime) else None
            # TradeLocker is a rate-limited REST history API. Keep each persisted
            # page small and never retry a 429 inside this loop: let Celery delay
            # the next attempt while the DB checkpoint remains intact.
            wanted = min(1500 if source == "TRADELOCKER" else chunk_bars, required - existing + 5)
            rates = None
            last_error: Exception | None = None
            attempts = 1 if source == "TRADELOCKER" else 3
            for attempt in range(attempts):
                try:
                    rates = await history_fetch(resolved_symbol, deployment.timeframe, wanted, before=before)
                    last_error = None
                    break
                except Exception as exc:
                    last_error = exc
                    if attempt < attempts - 1:
                        await asyncio.sleep(1.0 * (attempt + 1))
            if last_error is not None:
                await _write_log(
                    db, deployment, "STRATEGY_HISTORY_BACKFILL_FAILED",
                    f"{source} history page failed after {attempts} attempt(s): {last_error}", "ERROR",
                    {"required_count": required, "stored_count": existing, "source": source, "symbol": resolved_symbol},
                )
                await db.commit()
                return {"required_count": required, "stored_count": existing, "backfilled": total_backfilled, "ready": False, "error": str(last_error)}

            before_count = existing
            total_backfilled += await persist_rates(rates)
            existing = int((await db.execute(select(func.count(LiveMarketCandle.id)).where(*filters))).scalar() or 0)
            await _write_log(
                db, deployment, "STRATEGY_HISTORY_PROGRESS",
                f"Strategy history warm-up progress: {existing}/{required} closed {deployment.timeframe} candles",
                metadata={"required_count": required, "stored_count": existing, "page_size": wanted, "source": source},
            )
            await db.commit()
            if existing <= before_count:
                no_progress_rounds += 1
                if no_progress_rounds >= 2:
                    break
            else:
                no_progress_rounds = 0
            if not rates:
                break
            if source == "TRADELOCKER" and existing < required:
                # Conservative pacing applies only to background history.
                # Other broker endpoints may share the same rate limit.
                await asyncio.sleep(3.0)
    else:
        # MT5/legacy adapters already paginate internally. Run them only on the
        # dedicated worker so API/live strategy threads remain responsive.
        fetch_total = min(max_bars, required + 5)
        rates = None
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                if callable(history_fetch):
                    rates = await history_fetch(resolved_symbol, deployment.timeframe, fetch_total)
                else:
                    rates = await adapter.get_rates(resolved_symbol, deployment.timeframe, fetch_total)
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(1.0 * (attempt + 1))
        if last_error is not None:
            await _write_log(
                db, deployment, "STRATEGY_HISTORY_BACKFILL_FAILED",
                f"{source} history backfill failed after 3 attempts: {last_error}", "ERROR",
                {"required_count": required, "stored_count": existing, "source": source, "symbol": resolved_symbol},
            )
            await db.commit()
            return {"required_count": required, "stored_count": existing, "backfilled": 0, "ready": False, "error": str(last_error)}
        total_backfilled += await persist_rates(rates)
        existing = int((await db.execute(select(func.count(LiveMarketCandle.id)).where(*filters))).scalar() or 0)

    ready = existing >= required
    await _write_log(
        db,
        deployment,
        "STRATEGY_HISTORY_READY" if ready else "STRATEGY_HISTORY_INSUFFICIENT",
        f"Strategy history {'ready' if ready else 'insufficient'}: {existing}/{required} closed {deployment.timeframe} candles",
        "INFO" if ready else "WARNING",
        {"required_count": required, "stored_count": existing, "backfilled": total_backfilled, "source": source, "symbol": resolved_symbol},
    )
    await db.commit()
    return {"required_count": required, "stored_count": existing, "backfilled": total_backfilled, "ready": ready}


async def load_live_candles_for_runner(
    db: AsyncSession,
    deployment: StrategyDeployment,
    limit: int = 300,
    *,
    through_candle_time: datetime | None = None,
) -> list[dict[str, Any]]:
    """Load closed candles for the live runner by deployment_id only.

    Broker display symbols and execution symbols can differ (for example
    HDFCBANK vs NSE_EQ|INE040A01034 for Upstox), so the strategy runner must
    never filter these rows by symbol. The query returns newest-first to keep
    compatibility with get_latest_closed_candles/_candles_to_dataframe.
    """
    max_bars = max(1000, int(getattr(settings, "live_strategy_history_max_bars", 200000) or 200000))
    safe_limit = max(1, min(int(limit or 300), max_bars))
    filters = [
        LiveMarketCandle.deployment_id == deployment.id,
        LiveMarketCandle.is_closed.is_(True),
        LiveMarketCandle.timeframe == deployment.timeframe,
    ]
    if through_candle_time is not None:
        filters.append(LiveMarketCandle.candle_time <= through_candle_time)
    # IMPORTANT: never hydrate the LiveMarketCandle ORM here. Its relationships
    # are configured as joined eager loads, which turns a 2k/20k candle request
    # into a very large join across deployments/users/strategies/brokers. The
    # live strategy only needs the compact OHLCV payload below.
    rows = (await db.execute(
        select(
            LiveMarketCandle.candle_time,
            LiveMarketCandle.open,
            LiveMarketCandle.high,
            LiveMarketCandle.low,
            LiveMarketCandle.close,
            LiveMarketCandle.volume,
            LiveMarketCandle.symbol,
            LiveMarketCandle.timeframe,
            LiveMarketCandle.source,
        )
        .where(*filters)
        .order_by(LiveMarketCandle.candle_time.desc())
        .limit(safe_limit)
    )).all()

    # De-duplicate by candle_time defensively in case historical imports created
    # rows with different symbol values for the same deployment/candle.
    seen: set[str] = set()
    payloads: list[dict[str, Any]] = []
    for row in rows:
        key = row.candle_time.isoformat() if hasattr(row.candle_time, "isoformat") else str(row.candle_time)
        if key in seen:
            continue
        seen.add(key)
        payloads.append({
            "candle_time": row.candle_time,
            "open": row.open,
            "high": row.high,
            "low": row.low,
            "close": row.close,
            "volume": row.volume,
            "symbol": row.symbol,
            "timeframe": row.timeframe,
            "source": row.source,
            "is_closed": True,
        })
    return payloads


async def get_latest_closed_candles(db: AsyncSession, deployment_id: UUID, limit: int = 300) -> list[dict[str, Any]]:
    max_bars = max(1000, int(getattr(settings, "live_strategy_history_max_bars", 200000) or 200000))
    safe_limit = max(1, min(int(limit or 300), max_bars))
    rows = (await db.execute(
        select(
            LiveMarketCandle.candle_time,
            LiveMarketCandle.open,
            LiveMarketCandle.high,
            LiveMarketCandle.low,
            LiveMarketCandle.close,
            LiveMarketCandle.volume,
            LiveMarketCandle.symbol,
            LiveMarketCandle.timeframe,
            LiveMarketCandle.source,
            LiveMarketCandle.created_at,
        )
        .where(LiveMarketCandle.deployment_id == deployment_id, LiveMarketCandle.is_closed.is_(True))
        .order_by(LiveMarketCandle.candle_time.desc())
        .limit(safe_limit)
    )).all()
    return [
        {
            "candle_time": row.candle_time,
            "open": row.open,
            "high": row.high,
            "low": row.low,
            "close": row.close,
            "volume": row.volume,
            "symbol": row.symbol,
            "timeframe": row.timeframe,
            "source": row.source,
            "is_closed": True,
            "created_at": row.created_at,
        }
        for row in rows
    ]


async def get_candle_snapshot(db: AsyncSession, deployment_id: UUID, limit: int = 300) -> dict[str, Any]:
    deployment = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == deployment_id))).scalar_one_or_none()
    if deployment is None:
        raise HTTPException(status_code=404, detail="Deployment not found")
    broker = None
    source = "MT5"
    resolved_symbol = getattr(deployment, "broker_symbol", None) or deployment.instrument
    if deployment.broker_account_id:
        broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()
        if broker is not None:
            source = _broker_source(broker)
            resolved_symbol = _resolve_symbol(deployment, broker) or resolved_symbol
    rows = await get_latest_closed_candles(db, deployment_id, limit)
    total_count = int((await db.execute(select(func.count(LiveMarketCandle.id)).where(LiveMarketCandle.deployment_id == deployment_id))).scalar() or 0)
    latest = rows[0] if rows else None
    latest_open_time = latest.get("candle_time") if latest else None
    next_closed_expected_at = None
    latest_close_time = None
    latest_ingested_at = None
    ingestion_latency_seconds = None
    if latest_open_time:
        try:
            base_dt = latest_open_time if isinstance(latest_open_time, datetime) else _parse_dt(latest_open_time)
            latest_close_time = base_dt + timedelta(minutes=_timeframe_minutes(deployment.timeframe))
            next_closed_expected_at = base_dt + timedelta(minutes=_timeframe_minutes(deployment.timeframe) * 2, seconds=2)
            created_value = latest.get("created_at") if latest else None
            if created_value:
                latest_ingested_at = created_value if isinstance(created_value, datetime) else _parse_dt(created_value)
                ingestion_latency_seconds = max(0.0, (latest_ingested_at - latest_close_time).total_seconds())
        except Exception:
            next_closed_expected_at = None
            latest_close_time = None
            latest_ingested_at = None
            ingestion_latency_seconds = None
    return {
        "source": latest.get("source") if latest else source,
        "symbol": deployment.instrument,
        "resolved_symbol": latest.get("symbol") if latest else resolved_symbol,
        "broker_symbol": getattr(deployment, "broker_symbol", None),
        "instrument_key": getattr(deployment, "instrument_key", None) or (resolved_symbol if source == "UPSTOX" else None),
        "timeframe": deployment.timeframe,
        "stored_count": total_count,
        "latest_candle_time": latest.get("candle_time") if latest else None,
        "latest_candle_close_time": latest_close_time,
        "latest_ingested_at": latest_ingested_at,
        "ingestion_latency_seconds": round(ingestion_latency_seconds, 3) if ingestion_latency_seconds is not None else None,
        "candle_time_semantics": "OPEN_TIME",
        "server_time": datetime.now(timezone.utc),
        "latest_close": latest.get("close") if latest else None,
        "next_closed_candle_expected_at": next_closed_expected_at,
        "candles": rows,
    }

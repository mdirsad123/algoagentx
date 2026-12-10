"""Independent TradeLocker candle ingestion (never runs a strategy or places orders).

Exactly one replica. Broker history REST availability can vary; 2s is the earliest
attempt, not a promise that TradeLocker publishes a closed candle by +2s.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import func, select

from ...core.config import settings
from ...core.logging_config import configure_logging
from ...core.redis_manager import redis_manager
from ...db.models import BrokerAccount, BrokerProvider, LiveMarketCandle, StrategyDeployment
from ...db.session import async_session
from .broker_candle_service import refresh_deployment_candles
from .live_event_bus import LiveEventBus, worker_identity
from .live_latency_trace_service import LiveLatencyTraceService, deterministic_trace_id
from .runner_scheduler import latest_expected_closed_candle_open, parse_timeframe_to_seconds
from .candle_catchup import plan_recovery, required_broker_fetch_bars, utc
from .candle_poll_schedule import next_candle_probe, next_poll_delay
from .candle_worker_health import collector_status

configure_logging()
log = logging.getLogger(__name__)
FETCH_GRACE_SECONDS = 2
RETRY_SECONDS = 5
IDLE_SCAN_SECONDS = 1
MAX_DEPLOYMENTS = 50
SESSION_CALENDAR_UNKNOWN_TTL_SECONDS = 300
GAP_BACKFILL_MARGIN_BARS = 16


def session_calendar_ttl_seconds() -> int:
    return max(300, int(getattr(settings, 'live_tradelocker_session_calendar_ttl_seconds', 3600)))


def session_max_sleep_seconds() -> int:
    """A verified closure is never slept through blindly: re-probe the broker
    (and re-read its calendar once the cache expires) at least this often."""
    return max(60, int(getattr(settings, 'live_tradelocker_session_revalidate_seconds', 900)))


def funded_session_max_sleep_seconds() -> int:
    """FUNDED only: inside a broker-verified closure, revalidate at most hourly."""
    return max(300, int(getattr(settings, 'funded_session_max_sleep_seconds', 3600)))


def gap_backfill_bars(*, previous: datetime, first_pending: datetime, timeframe_seconds: int) -> int | None:
    """Bars to page back from ``first_pending`` to cover the whole hole, or
    None when the hole exceeds the configured bound (stays fail-closed)."""
    steps = max(1, int((utc(first_pending) - utc(previous)).total_seconds() // timeframe_seconds))
    count = steps + GAP_BACKFILL_MARGIN_BARS
    limit = max(120, int(getattr(settings, 'live_tradelocker_gap_backfill_max_bars', 6000)))
    return count if count <= limit else None


def expected_closed_open(now: datetime, timeframe: str):
    opened = latest_expected_closed_candle_open(now, timeframe)
    close_at = opened + timedelta(seconds=parse_timeframe_to_seconds(timeframe))
    return opened, close_at


async def _deployment_ids():
    async with async_session() as db:
        provider = func.upper(func.coalesce(BrokerProvider.code, BrokerAccount.broker_code, BrokerAccount.broker_name, ''))
        stmt = (
            select(StrategyDeployment.id)
            .join(BrokerAccount, BrokerAccount.id == StrategyDeployment.broker_account_id)
            .outerjoin(BrokerProvider, BrokerProvider.id == BrokerAccount.broker_provider_id)
            .where(StrategyDeployment.status == 'RUNNING', StrategyDeployment.auto_runner_enabled.is_(True),
                   BrokerAccount.status == 'CONNECTED', provider == 'TRADELOCKER')
            .order_by(StrategyDeployment.created_at.asc()).limit(MAX_DEPLOYMENTS)
        )
        return list((await db.execute(stmt)).scalars().all())


async def _poll_one(deployment_id: UUID, now: datetime) -> dict:
    stage_started = time.perf_counter()
    async with async_session() as db:
        deployment = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == deployment_id))).scalar_one_or_none()
        if not deployment or deployment.status != 'RUNNING' or not deployment.auto_runner_enabled:
            return {'skip': 'inactive'}
        tf = str(deployment.timeframe or 'M5')
        # The caller's snapshot predates the awaited deployment lookup. Evaluate
        # readiness using the current UTC time, including boundary crossings.
        now = datetime.now(timezone.utc)
        opened, close_at = expected_closed_open(now, tf)
        broker_id = deployment.broker_account_id
        symbol = str(deployment.broker_symbol or deployment.instrument)
        identity = {'timeframe': tf, 'broker_account_id': str(broker_id) if broker_id else None, 'symbol': symbol}
        if now < close_at + timedelta(seconds=FETCH_GRACE_SECONDS):
            return {
                "skip": "grace",
                "open": opened.isoformat(),
                "retry_at": (
                    close_at + timedelta(seconds=FETCH_GRACE_SECONDS)
                ).isoformat(),
                **identity,
            }
        stored = (await db.execute(select(func.max(LiveMarketCandle.candle_time)).where(
            LiveMarketCandle.deployment_id == deployment_id, LiveMarketCandle.is_closed.is_(True)))).scalar_one_or_none()
        if stored and stored.tzinfo is None: stored = stored.replace(tzinfo=timezone.utc)
        if stored is not None and stored >= opened:
            return {'skip': 'already_stored', 'open': opened.isoformat(), **identity}
        environment = str(deployment.mode or 'DEMO').upper()
        # Avoid keeping a read transaction open while waiting on external REST.
        await db.rollback()
        db_check_ms = round((time.perf_counter() - stage_started) * 1000, 1)
        started = time.monotonic()
        log.info('TRADELOCKER_FETCH_START deployment=%s expected_open=%s last_stored=%s',
                 deployment_id, opened.isoformat(), stored.isoformat() if stored else None)
        result = await refresh_deployment_candles(db, deployment_id, count=12, allow_empty=True, lightweight=True)
        elapsed = round(time.monotonic() - started, 3)
        new_open = result.get('latest_candle_time')
        if new_open and new_open.tzinfo is None: new_open = new_open.replace(tzinfo=timezone.utc)
        fresh = bool(new_open is not None and new_open >= opened)
        if fresh:
            # Best-effort telemetry must never delay/fail market ingestion.
            try:
                client = redis_manager.client
                trace = LiveLatencyTraceService(client if redis_manager.is_available else None)
                if trace.enabled:
                    trace_id = deterministic_trace_id(deployment_id, new_open)
                    await trace.start_trace(
                        trace_id=trace_id, deployment_id=str(deployment_id),
                        broker_account_id=str(broker_id) if broker_id else None,
                        candle_open_time=new_open,
                        expected_close_at=new_open + timedelta(seconds=parse_timeframe_to_seconds(tf)),
                        provider='TRADELOCKER', environment=environment,
                        symbol=symbol, timeframe=tf, source='REST_POLL',
                        broker_event_received_at=datetime.now(timezone.utc),
                    )
                    await trace.mark(trace_id, 't3', status='CANDLE_DB_COMMITTED')
                    async with async_session() as metrics_db:
                        await trace.persist(metrics_db, trace_id)
                        await metrics_db.commit()
            except Exception:
                log.exception('Trace persistence failed (noncritical) for %s', deployment_id)
        lag = result.get('ingestion_latency_seconds')
        timings = {'db_check_ms': db_check_ms, **(result.get('timings_ms') or {}),
                   'close_to_poll_done_s': round((datetime.now(timezone.utc) - close_at).total_seconds(), 3)}
        log.info('TRADELOCKER_POLL_TIMINGS deployment=%s expected=%s stored=%s ready=%s duration_s=%s '
                 'ingest_lag_s=%s shared_request=%s stages=%s',
                 deployment_id, opened.isoformat(), str(new_open), fresh, elapsed, lag,
                 bool(result.get('shared_request')), timings)
        return {'ready': fresh, 'open': opened.isoformat(), 'lag_s': lag, 'duration_s': elapsed,
                'timings_ms': timings, **identity}


class PollState:
    """Per-deployment scheduling state. One deployment never blocks another."""

    def __init__(self) -> None:
        self.next_attempt: dict[UUID, float] = {}
        self.next_gap_repair: dict[UUID, float] = {}
        self.missing_streak: dict[UUID, int] = {}
        self.missing_open: dict[UUID, str] = {}
        self.error_streak: dict[UUID, tuple[str, int]] = {}
        self.timeframe: dict[UUID, str] = {}
        self.session_closed_until: dict[UUID, datetime] = {}
        self.gap_attempts: dict[tuple[UUID, str], int] = {}
        self.gap_signature: dict[UUID, tuple] = {}
        # Funded V1 Phase 3: FUNDED members of the registry (refreshed per scan).
        # Empty => every deployment keeps the original STANDARD behaviour.
        self.funded: set[UUID] = set()

    def forget_except(self, active: list[UUID]) -> None:
        keep = set(active)
        for mapping in (self.next_attempt, self.next_gap_repair, self.missing_streak, self.missing_open,
                        self.error_streak, self.timeframe, self.session_closed_until, self.gap_signature):
            for stale in set(mapping).difference(keep):
                mapping.pop(stale, None)
        for key in [k for k in self.gap_attempts if k[0] not in keep]:
            self.gap_attempts.pop(key, None)

    def all_closed_until(self, active: list[UUID], now: datetime) -> datetime | None:
        if not active:
            return None
        values = [self.session_closed_until.get(d) for d in active]
        if any(v is None or v <= now for v in values):
            return None
        return min(values)


def error_retry_delay(state: PollState, deployment_id: UUID, now: datetime, *,
                      max_attempts: int, idle_grace_seconds: int) -> tuple[float, int, bool]:
    """Bounded per-candle-bucket retry: exponential up to max_attempts, then the next boundary."""
    tf = state.timeframe.get(deployment_id, 'M5')
    bucket = latest_expected_closed_candle_open(now, tf).isoformat()
    previous = state.error_streak.get(deployment_id)
    attempts = previous[1] + 1 if previous and previous[0] == bucket else 1
    state.error_streak[deployment_id] = (bucket, attempts)
    if attempts < max(1, max_attempts):
        aligned = (next_candle_probe(now, tf, grace_seconds=FETCH_GRACE_SECONDS) - now).total_seconds()
        return max(0.5, min(RETRY_SECONDS * (2 ** (attempts - 1)), 30.0, max(0.5, aligned))), attempts, False
    # Strictly the NEXT candle's close (+idle grace), never this bucket again.
    seconds = parse_timeframe_to_seconds(tf)
    probe = (latest_expected_closed_candle_open(now, tf) + timedelta(seconds=2 * seconds)
             + timedelta(seconds=max(FETCH_GRACE_SECONDS, idle_grace_seconds)))
    return max(0.5, (probe - now).total_seconds()), attempts, True


_CALENDAR_CACHE: dict[tuple[str, str], tuple[float, dict | None]] = {}


async def _broker_calendar(broker_account_id: str | None, symbol: str) -> dict | None:
    """Broker-owned session calendar (cached). None means UNKNOWN: never a skip."""
    if not broker_account_id:
        return None
    key = (str(broker_account_id), str(symbol).upper())
    hit = _CALENDAR_CACHE.get(key)
    if hit and time.monotonic() < hit[0]:
        return hit[1]
    calendar = None
    try:
        from ..brokers.factory import get_broker_adapter
        from .broker_session_gap import fetch_tradelocker_calendar
        async with async_session() as db:
            broker = (await db.execute(select(BrokerAccount).where(
                BrokerAccount.id == UUID(str(broker_account_id))))).scalar_one_or_none()
            if broker is not None:
                adapter = get_broker_adapter(broker, db)
                await db.rollback()
                calendar = await fetch_tradelocker_calendar(adapter, symbol)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning('TRADELOCKER_SESSION_CALENDAR_UNAVAILABLE account_suffix=%s error_type=%s',
                    str(broker_account_id)[-4:], type(exc).__name__)
    ttl = session_calendar_ttl_seconds() if calendar else SESSION_CALENDAR_UNKNOWN_TTL_SECONDS
    _CALENDAR_CACHE[key] = (time.monotonic() + ttl, calendar)
    return calendar


async def _verified_session_resume(result: dict, now: datetime) -> datetime | None:
    if not bool(getattr(settings, 'live_tradelocker_session_aware_polling_enabled', True)):
        return None
    from .broker_session_gap import verified_closed_resume_at
    calendar = await _broker_calendar(result.get('broker_account_id'), str(result.get('symbol') or ''))
    if not calendar or not result.get('open'):
        return None
    tf = str(result.get('timeframe') or 'M5')
    return verified_closed_resume_at(
        calendar=calendar, expected_open=datetime.fromisoformat(result['open']), now=now,
        timeframe_seconds=parse_timeframe_to_seconds(tf),
        poll_grace_seconds=int(getattr(settings, 'live_tradelocker_idle_boundary_grace_seconds', 10)),
    )


async def _repair_pending_gap(deployment_id: UUID, state: PollState | None = None) -> dict:
    """Attempt a bounded broker refill for the FIRST unevaluated M5 candle.

    Never invent OHLCV, advance the strategy cursor or place orders. A genuine
    exchange/session closure can legitimately have no such broker candle;
    leave it visible for review rather than synthesizing a false bar.
    """
    state = state or PollState()
    if deployment_id in state.funded:
        # The funded scheduler handler owns FUNDED gaps (durable bounded budget,
        # calendar-verified crossing). Never double-fetch the same interval.
        return {'status': 'funded_recovery_owned'}
    async with async_session() as db:
        deployment = (await db.execute(select(StrategyDeployment).where(
            StrategyDeployment.id == deployment_id))).scalar_one_or_none()
        if not deployment or not deployment.last_processed_candle_time:
            return {'status': 'no_cursor'}
        # Guard this optional repair against affecting non-M5 strategies.
        if str(deployment.timeframe or '').upper() not in {'M5', '5M', '5MIN'}:
            return {'status': 'other_timeframe'}
        previous = utc(deployment.last_processed_candle_time)
        newest = (await db.execute(select(func.max(LiveMarketCandle.candle_time)).where(
            LiveMarketCandle.deployment_id == deployment_id,
            LiveMarketCandle.timeframe == deployment.timeframe,
            LiveMarketCandle.is_closed.is_(True),
        ))).scalar_one_or_none()
        signature = (previous, utc(newest) if newest is not None else None)
        if state.gap_signature.get(deployment_id) == signature:
            # Cursor and newest candle unchanged since a conclusive result: no
            # repeated history query or REST refetch.
            return {'status': 'unchanged'}
        if newest is None or utc(newest) <= previous:
            state.gap_signature[deployment_id] = signature
            return {'status': 'no_backlog'}
        first_pending = (await db.execute(select(func.min(LiveMarketCandle.candle_time)).where(
            LiveMarketCandle.deployment_id == deployment_id,
            LiveMarketCandle.timeframe == deployment.timeframe,
            LiveMarketCandle.is_closed.is_(True),
            LiveMarketCandle.candle_time > previous,
        ))).scalar_one_or_none()
        plan = plan_recovery(last_processed=previous, first_pending=first_pending,
                             newest=newest, timeframe_seconds=300)
        if plan.action != 'WAIT_FOR_BACKFILL':
            state.gap_signature[deployment_id] = signature
            return {'status': 'sequence_ready', 'pending_bars': plan.pending_bars}
        # Page back from the first stored candle after the hole so the WHOLE
        # hole is covered, however far back it is (bounded; never synthesized).
        count = gap_backfill_bars(previous=previous, first_pending=utc(first_pending),
                                  timeframe_seconds=300) if first_pending is not None else None
        if count is None:
            log.error('TRADELOCKER_GAP_BEYOND_LOOKBACK deployment=%s missing_open=%s '
                      'last_processed=%s newest=%s no_cursor_change=true',
                      deployment_id, plan.missing_open, previous, newest)
            state.gap_signature[deployment_id] = signature
            return {'status': 'older_than_max_lookback'}
        attempt_key = (deployment_id, plan.missing_open.isoformat())
        max_attempts = max(1, int(getattr(settings, 'live_tradelocker_gap_backfill_max_attempts', 3)))
        if state.gap_attempts.get(attempt_key, 0) >= max_attempts:
            state.gap_signature[deployment_id] = signature
            return {'status': 'attempts_exhausted', 'missing_open': plan.missing_open.isoformat()}
        broker_id = str(deployment.broker_account_id) if deployment.broker_account_id else None
        symbol = str(deployment.broker_symbol or deployment.instrument)
        # Release read transaction before making an external REST call.
        await db.rollback()
        if first_pending is not None:
            from .broker_session_gap import classify_missing_slots
            calendar = await _broker_calendar(broker_id, symbol)
            if calendar and classify_missing_slots(
                    calendar=calendar, missing_open=plan.missing_open,
                    first_pending=utc(first_pending), timeframe_seconds=300) == 'CLOSED':
                # Broker-verified closed slots have no candle to backfill. The
                # runner's verified recovery path owns the cursor; never refetch.
                log.info('TRADELOCKER_GAP_VERIFIED_SESSION_CLOSED deployment=%s missing_open=%s first_real_open=%s',
                         deployment_id, plan.missing_open, first_pending)
                state.gap_signature[deployment_id] = signature
                return {'status': 'verified_session_closed'}
        state.gap_attempts[attempt_key] = state.gap_attempts.get(attempt_key, 0) + 1
        try:
            result = await refresh_deployment_candles(db, deployment_id, count=count,
                                                      before=utc(first_pending))
        except Exception as exc:
            log.warning('TRADELOCKER_GAP_BACKFILL_ERROR deployment=%s missing=%s attempt=%s/%s error=%s',
                        deployment_id, plan.missing_open, state.gap_attempts[attempt_key], max_attempts,
                        str(exc)[:200])
            return {'status': 'refetch_error'}
        present = (await db.execute(select(func.count(LiveMarketCandle.id)).where(
            LiveMarketCandle.deployment_id == deployment_id,
            LiveMarketCandle.timeframe == deployment.timeframe,
            LiveMarketCandle.is_closed.is_(True),
            LiveMarketCandle.candle_time == plan.missing_open,
        ))).scalar_one()
        if int(present or 0):
            log.warning('TRADELOCKER_GAP_BACKFILLED deployment=%s recovered_open=%s requested_bars=%s '
                        'upserted=%s', deployment_id, plan.missing_open, count,
                        result.get('upserted_count'))
            state.gap_attempts.pop(attempt_key, None)
            return {'status': 'recovered', 'candle': plan.missing_open.isoformat()}
        log.warning('TRADELOCKER_GAP_UNRESOLVED deployment=%s missing_open=%s requested_bars=%s attempt=%s/%s '
                    'broker_did_not_return_missing_bar=true', deployment_id, plan.missing_open, count,
                    state.gap_attempts[attempt_key], max_attempts)
        return {'status': 'not_in_broker_history'}


async def _handle_deployment(deployment_id: UUID, state: PollState, stats: dict,
                             semaphore: asyncio.Semaphore, *, gap: bool, poll: bool) -> None:
    """One deployment's poll cycle. Runs as its own task: never blocks others."""
    if gap:
        try:
            async with semaphore:
                await asyncio.wait_for(_repair_pending_gap(deployment_id, state), timeout=120.0)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('TRADELOCKER_GAP_REPAIR_FAILED deployment=%s', deployment_id)
    if not poll:
        return
    fast_retries = int(getattr(settings, 'live_tradelocker_fast_empty_retries', 2))
    idle_grace = int(getattr(settings, 'live_tradelocker_idle_boundary_grace_seconds', 10))
    try:
        now = datetime.now(timezone.utc)
        stats['last_poll_attempt_at'] = now.isoformat()
        log.debug('TRADELOCKER_POLL_ATTEMPT deployment=%s at=%s', deployment_id, stats['last_poll_attempt_at'])
        async with semaphore:
            # Bound DB + broker HTTP waits; no blocking of the whole collector forever.
            result = await asyncio.wait_for(_poll_one(deployment_id, now), timeout=60.0)
        if result.get('timeframe'):
            state.timeframe[deployment_id] = str(result['timeframe'])
        reason = str(result.get('skip') or '')
        stats['last_poll_result_at'] = datetime.now(timezone.utc).isoformat()
        stats['last_skip_reason'] = reason or None
        # A grace/inactive result performed no data check. It must
        # not clear a real failure or renew collector ownership.
        if reason not in {'grace', 'inactive'}:
            stats['last_poll_completed_at'] = stats['last_poll_result_at']
            stats['last_error'] = None
            state.error_streak.pop(deployment_id, None)
            if not reason:
                stats['last_successful_broker_response_at'] = stats['last_poll_result_at']
        ready = bool(result.get('ready'))
        no_data = not ready and reason not in {'grace', 'already_stored', 'inactive'}
        if reason:
            log.debug('TRADELOCKER_POLL_SKIP deployment=%s reason=%s expected=%s',
                      deployment_id, reason, result.get('open'))
        if no_data:
            bucket = str(result.get('open') or '')
            if bucket:
                state.missing_open[deployment_id] = bucket
            # Preserve the sustained no-data streak across buckets. After the
            # bounded quick retries, poll once per next close (+idle grace).
            state.missing_streak[deployment_id] = state.missing_streak.get(deployment_id, 0) + 1
        elif reason != 'grace':
            state.missing_streak.pop(deployment_id, None)
            state.missing_open.pop(deployment_id, None)
            if ready or reason == 'already_stored':
                if state.session_closed_until.pop(deployment_id, None) is not None:
                    log.warning('TRADELOCKER_SESSION_RESUMED deployment=%s first_candle_open=%s',
                                deployment_id, result.get('open'))
                    if deployment_id in state.funded:
                        from .funded_market_recovery import EVENT_SESSION_RESUMED, record_session_event
                        await record_session_event(deployment_id, EVENT_SESSION_RESUMED, {
                            'first_candle_open': result.get('open'), 'source': 'broker_candle'})
        if reason == 'grace':
            # Honor the attempted boundary even when handling the
            # skip after its grace deadline; never defer it one M5.
            retry_at = datetime.fromisoformat(result['retry_at'])
            wait_s = next_poll_delay(
                datetime.now(timezone.utc), str(result.get('timeframe') or 'M5'),
                skip_reason=reason, retry_at=retry_at,
                grace_seconds=FETCH_GRACE_SECONDS,
            )
            state.next_attempt[deployment_id] = time.monotonic() + wait_s
        elif bool(getattr(settings, 'live_tradelocker_boundary_poll_enabled', True)):
            tf = str(result.get('timeframe') or 'M5')
            streak = state.missing_streak.get(deployment_id, 0)
            wait_s = next_poll_delay(
                datetime.now(timezone.utc), tf, ready=ready,
                empty_streak=streak, fast_retries=fast_retries,
                fast_retry_seconds=float(getattr(settings, 'live_tradelocker_empty_retry_seconds', 8)),
                grace_seconds=FETCH_GRACE_SECONDS, skip_reason=reason,
                idle_grace_seconds=idle_grace,
            )
            if no_data and streak > fast_retries:
                # Only the broker's own session calendar can lengthen the
                # sleep. OPEN/UNKNOWN keeps polling at every boundary.
                resume = await _verified_session_resume(result, datetime.now(timezone.utc))
                if resume is not None:
                    current = datetime.now(timezone.utc)
                    funded = deployment_id in state.funded
                    cap = funded_session_max_sleep_seconds() if funded else session_max_sleep_seconds()
                    wait_s = max(wait_s, min((resume - current).total_seconds(), cap))
                    if state.session_closed_until.get(deployment_id) != resume:
                        log.warning('TRADELOCKER_SESSION_CLOSED_VERIFIED deployment=%s expected_open=%s '
                                    'resume_poll_at=%s source=broker_session_calendar',
                                    deployment_id, result.get('open'), resume.isoformat())
                        if funded and deployment_id not in state.session_closed_until:
                            from .funded_market_recovery import EVENT_SESSION_CLOSED, record_session_event
                            await record_session_event(deployment_id, EVENT_SESSION_CLOSED, {
                                'expected_open': result.get('open'), 'resume_poll_at': resume.isoformat(),
                                'revalidate_after_s': cap, 'source': 'broker_session_calendar'})
                    state.session_closed_until[deployment_id] = resume
            if no_data and streak == fast_retries + 1:
                log.info('TRADELOCKER_NO_NEW_CANDLE_BACKOFF deployment=%s timeframe=%s '
                         'empty_attempts=%s next_poll_in_s=%.1f',
                         deployment_id, tf, streak, wait_s)
            state.next_attempt[deployment_id] = time.monotonic() + wait_s
        else:
            state.next_attempt[deployment_id] = time.monotonic() + (RETRY_SECONDS if not ready else 1.0)
        if ready:
            stats['last_candle_at'] = datetime.now(timezone.utc).isoformat()
            stats['last_error'] = None
            stats['latest_ingestion_latency_seconds'] = result.get('lag_s')
            stats['latest_poll_timings_ms'] = result.get('timings_ms')
            stats['market_data_state'] = 'NEW_CANDLE'
        elif no_data:
            stats['market_data_state'] = 'NO_NEW_CANDLE'
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        stats['last_error'] = f'{type(exc).__name__}: {str(exc)[:180]}'
        stats['last_poll_error_at'] = datetime.now(timezone.utc).isoformat()
        wait_s, attempts, exhausted = error_retry_delay(
            state, deployment_id, datetime.now(timezone.utc),
            max_attempts=int(getattr(settings, 'live_tradelocker_fetch_max_attempts', 3)),
            idle_grace_seconds=idle_grace,
        )
        if exhausted:
            log.error('TRADELOCKER_FETCH_RETRY_EXHAUSTED deployment=%s attempts=%s next_poll_in_s=%.1f error_type=%s',
                      deployment_id, attempts, wait_s, type(exc).__name__)
        else:
            log.warning('TradeLocker candle fetch failed deployment=%s attempt=%s retry_in_s=%.1f error_type=%s',
                        deployment_id, attempts, wait_s, type(exc).__name__, exc_info=True)
        state.next_attempt[deployment_id] = time.monotonic() + wait_s


async def _heartbeat(stop: asyncio.Event, stats: dict):
    identifier = worker_identity('tradelocker-candle')
    while not stop.is_set():
        try:
            if not redis_manager.is_available:
                await redis_manager.ensure_connected()
            client = redis_manager.client
            if client is not None:
                # Process liveness cannot establish market-data freshness.
                # An unfetched candle must not produce perpetual STARTING status.
                status = collector_status(stats, datetime.now(timezone.utc))
                await LiveEventBus(client).heartbeat('live_tradelocker_candle_worker', identifier,
                    {'status': status, 'mode': 'TRADELOCKER_REST_POLL', **stats})
        except asyncio.CancelledError: raise
        except Exception: log.exception('TradeLocker heartbeat unavailable')
        try: await asyncio.wait_for(stop.wait(), 5)
        except asyncio.TimeoutError: pass


async def _refresh_funded(state: PollState, ids: list[UUID], stats: dict) -> None:
    """Funded V1 Phase 3: classify FUNDED registry members off the scan path."""
    try:
        from .funded_market_recovery import funded_deployment_ids
        state.funded = await asyncio.wait_for(funded_deployment_ids(ids), timeout=10.0)
        stats['funded_deployments'] = len(state.funded)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Keep the previous classification; never reclassify FUNDED as STANDARD on a blip.
        log.warning('TRADELOCKER_FUNDED_REGISTRY_UNAVAILABLE keeping_previous=%s', len(state.funded))


async def _run(stop: asyncio.Event, stats: dict):
    state = PollState()
    inflight: dict[UUID, asyncio.Task] = {}
    wake = asyncio.Event()
    concurrency = max(1, min(32, int(getattr(settings, 'live_tradelocker_poll_concurrency', 4))))
    semaphore = asyncio.Semaphore(concurrency)
    cached_deployments: list[UUID] = []
    next_registry_scan = 0.0
    last_scan_log_at = -1e20
    registry_refresh = max(5, int(getattr(settings, 'live_tradelocker_registry_refresh_seconds', 15)))
    gap_enabled = bool(getattr(settings, 'live_tradelocker_gap_backfill_enabled', False))
    stats['poll_concurrency'] = concurrency
    funded_refresh: asyncio.Task | None = None

    def _done(deployment_id: UUID, task: asyncio.Task) -> None:
        if inflight.get(deployment_id) is task:
            inflight.pop(deployment_id, None)
        if not task.cancelled() and task.exception() is not None:
            log.error('TRADELOCKER_POLL_TASK_FAILED deployment=%s', deployment_id, exc_info=task.exception())
        wake.set()

    try:
        while not stop.is_set():
            wake.clear()
            try:
                monotonic_now = time.monotonic()
                if monotonic_now >= next_registry_scan:
                    cached_deployments = await asyncio.wait_for(_deployment_ids(), timeout=20.0)
                    stats['last_registry_scan_at'] = datetime.now(timezone.utc).isoformat()
                    if time.monotonic() - last_scan_log_at >= 60 or len(cached_deployments) != stats.get('deployments'):
                        log.info('TRADELOCKER_REGISTRY_SCAN matched=%s deployments=%s',
                                 len(cached_deployments), ','.join(str(d) for d in cached_deployments))
                        last_scan_log_at = time.monotonic()
                    next_registry_scan = time.monotonic() + registry_refresh
                    stats['deployments'] = len(cached_deployments)
                    state.forget_except(cached_deployments)
                    if funded_refresh is None or funded_refresh.done():
                        # Never awaited by the scan: a slow DB cannot delay any
                        # deployment's polling (STANDARD scheduling unchanged).
                        funded_refresh = asyncio.create_task(
                            _refresh_funded(state, list(cached_deployments), stats),
                            name='tradelocker-funded-registry')
                for deployment_id in cached_deployments:
                    if deployment_id in inflight:
                        continue  # never two concurrent polls for one deployment
                    now_mono = time.monotonic()
                    gap_due = gap_enabled and now_mono >= state.next_gap_repair.get(deployment_id, 0)
                    poll_due = now_mono >= state.next_attempt.get(deployment_id, 0)
                    if not (gap_due or poll_due):
                        continue
                    if gap_due:
                        # Gap history is repaired independently and no more than
                        # once per 5 minutes; it must not trigger a polling storm.
                        state.next_gap_repair[deployment_id] = now_mono + 300.0
                    task = asyncio.create_task(
                        _handle_deployment(deployment_id, state, stats, semaphore, gap=gap_due, poll=poll_due),
                        name=f'tradelocker-poll-{deployment_id}')
                    inflight[deployment_id] = task
                    task.add_done_callback(lambda t, d=deployment_id: _done(d, t))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('TradeLocker polling scan failed')
                next_registry_scan = time.monotonic() + RETRY_SECONDS
            stats['inflight_polls'] = len(inflight)
            closed_until = state.all_closed_until(cached_deployments, datetime.now(timezone.utc))
            stats['all_sessions_closed_until'] = closed_until.isoformat() if closed_until else None
            # Sleep until the next scheduled wakeup or a finished poll task.
            now_mono = time.monotonic()
            idle = [d for d in cached_deployments if d not in inflight]
            deadlines = [next_registry_scan] + [state.next_attempt.get(d, now_mono + registry_refresh) for d in idle]
            if gap_enabled:
                deadlines += [state.next_gap_repair.get(d, now_mono + registry_refresh) for d in idle]
            pause = min(30.0, max(0.1, min(deadlines, default=now_mono + registry_refresh) - now_mono))
            waiters = {asyncio.create_task(stop.wait()), asyncio.create_task(wake.wait())}
            try:
                await asyncio.wait(waiters, timeout=pause, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    waiter.cancel()
    finally:
        if funded_refresh is not None:
            funded_refresh.cancel()
            await asyncio.gather(funded_refresh, return_exceptions=True)
        for task in list(inflight.values()):
            task.cancel()
        await asyncio.gather(*inflight.values(), return_exceptions=True)


async def main():
    await redis_manager.initialize()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try: loop.add_signal_handler(sig, stop.set)
        except NotImplementedError: pass
    stats = {'deployments': 0, 'last_error': None, 'started_at': datetime.now(timezone.utc).isoformat()}
    pulse = asyncio.create_task(_heartbeat(stop, stats))
    runner = asyncio.create_task(_run(stop, stats))
    log.warning('TradeLocker independent candle polling started; exactly one replica only')
    try:
        done, _ = await asyncio.wait({runner, asyncio.create_task(stop.wait())}, return_when=asyncio.FIRST_COMPLETED)
        if runner in done and not stop.is_set():
            raise RuntimeError('Candle fetch task exited unexpectedly') from runner.exception()
    finally:
        stop.set()
        for task in (runner, pulse): task.cancel()
        await asyncio.gather(runner, pulse, return_exceptions=True)
        await redis_manager.close()


if __name__ == '__main__':
    asyncio.run(main())

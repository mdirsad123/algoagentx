"""Funded V1 Phase 3: market lifecycle and automatic recovery for FUNDED deployments.

Scope: FUNDED (``account_policy_type == 'FUNDED'``) M5 deployments on TradeLocker,
driven by the existing legacy scheduler (auto_runner_service) and the existing
dedicated TradeLocker candle collector. STANDARD deployments never enter this module.

Nothing here is a new worker, candle store or strategy engine:

* session truth      -> the broker's own calendar (broker_session_gap)
* candle persistence -> refresh_deployment_candles (per-row upsert on the unique key)
* strategy state     -> run_strategy_for_deployment (native checkpoint / cold rebuild)
* durable state      -> append-only ``live_trade_logs`` rows (PostgreSQL); Redis is
                        never needed to know how many backfills were spent.

Safety rules:

* UNKNOWN is "data unavailable", never "market closed". Only a broker-calendar
  CLOSED verdict lets the cursor cross absent candle slots.
* The cursor moves only inside the runner (under its deployment locks), never here.
* Backfill attempts are claimed durably BEFORE the broker call, so a timeout or a
  crashed worker still consumes the bounded budget (no infinite recovery loop).
* A crossed gap is always evaluated with broker orders suppressed; trading resumes
  on the next fresh closed candle, which must also pass ``funded_signal_block_reason``.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Iterable
from uuid import UUID

from sqlalchemy import select, text

from ...core.config import settings
from ...db.models import BrokerAccount, LiveMarketCandle, LiveTradeLog, StrategyDeployment
from .deployment_lock import deployment_lock_key
from .runner_scheduler import ensure_utc, latest_expected_closed_candle_open, parse_timeframe_to_seconds

logger = logging.getLogger(__name__)

OPEN, CLOSED, UNKNOWN = 'OPEN', 'CLOSED', 'UNKNOWN'
SUPPORTED_PROVIDERS = frozenset({'TRADELOCKER'})
SUPPORTED_TIMEFRAME_SECONDS = 300  # verified_recovery / broker calendar policy are M5-only

EVENT_ATTEMPT = 'FUNDED_MD_BACKFILL_ATTEMPT'
EVENT_RESULT = 'FUNDED_MD_BACKFILL_RESULT'
EVENT_UNAVAILABLE = 'FUNDED_MD_DATA_UNAVAILABLE'
EVENT_GAP_RECOVERED = 'FUNDED_MD_SESSION_GAP_RECOVERED'
EVENT_SESSION_CLOSED = 'FUNDED_MD_SESSION_CLOSED'
EVENT_SESSION_RESUMED = 'FUNDED_MD_SESSION_RESUMED'
EVENT_UNSUPPORTED = 'FUNDED_MD_RECOVERY_UNSUPPORTED'
UNAVAILABLE_ERROR_PREFIX = 'FUNDED_MARKET_DATA_UNAVAILABLE'

# Process-local CPU/IO throttles only. They never carry trading permission or the
# retry budget (that is durable in PostgreSQL), so losing them on restart is safe.
_EVAL_AFTER: dict[str, float] = {}
_UNSUPPORTED_LOGGED: set[str] = set()
_CALENDAR_CACHE: dict[tuple[str, str], tuple[float, dict | None]] = {}


# --------------------------------------------------------------------------- policy


def is_funded(deployment: Any) -> bool:
    return str(getattr(deployment, 'account_policy_type', 'STANDARD') or 'STANDARD').upper() == 'FUNDED'


def enabled() -> bool:
    return bool(getattr(settings, 'funded_market_recovery_enabled', True))


def max_backfill_attempts() -> int:
    return max(1, min(10, int(getattr(settings, 'funded_market_recovery_max_backfill_attempts', 3))))


def backfill_backoff_seconds(attempts_spent: int) -> float:
    """Wait after the Nth spent attempt: base, 2x, 4x ... capped (bounded, never zero)."""
    base = max(5, int(getattr(settings, 'funded_market_recovery_backoff_seconds', 60)))
    cap = max(base, int(getattr(settings, 'funded_market_recovery_backoff_max_seconds', 900)))
    return float(min(cap, base * (2 ** max(0, int(attempts_spent) - 1))))


def evaluation_interval_seconds() -> float:
    return max(1.0, float(getattr(settings, 'funded_market_recovery_eval_seconds', 10)))


def funded_max_signal_age_seconds(global_max_age: int | float | None = None) -> int:
    funded = max(0, int(getattr(settings, 'funded_max_signal_age_after_close_seconds', 60)))
    if global_max_age is None:
        return funded
    return min(funded, max(0, int(global_max_age)))


def funded_signal_block_reason(*, candle_open: datetime, timeframe: str, now: datetime,
                               global_max_age: int | float | None = None) -> str | None:
    """FUNDED entry freshness: only the latest expected closed candle, decided promptly.

    Stricter than (never looser than) the shared stale guard. A recovered or
    otherwise historical candle can update strategy state but never trade.
    """
    candle_open, now = ensure_utc(candle_open), ensure_utc(now)
    seconds = parse_timeframe_to_seconds(str(timeframe or 'M5'))
    if candle_open != latest_expected_closed_candle_open(now, str(timeframe or 'M5')):
        return 'not_latest_closed_candle'
    age = (now - (candle_open + timedelta(seconds=seconds))).total_seconds()
    if age < 0:
        return 'candle_not_closed'
    if age > funded_max_signal_age_seconds(global_max_age):
        return 'signal_too_old'
    return None


# --------------------------------------------------------------------------- session


@dataclass(frozen=True)
class SessionView:
    status: str                   # OPEN / CLOSED / UNKNOWN
    next_open: datetime | None    # first broker-calendar OPEN minute when CLOSED
    reason: str


def classify_interval(calendar: dict | None, start: datetime, end: datetime,
                      timeframe_seconds: int = SUPPORTED_TIMEFRAME_SECONDS) -> str:
    """Broker-calendar verdict for the absent slots [start, end). None calendar -> UNKNOWN."""
    if not calendar:
        return UNKNOWN
    from .broker_session_gap import classify_missing_slots
    return classify_missing_slots(calendar=calendar, missing_open=ensure_utc(start),
                                  first_pending=ensure_utc(end), timeframe_seconds=timeframe_seconds)


def session_at(calendar: dict | None, now: datetime,
               timeframe_seconds: int = SUPPORTED_TIMEFRAME_SECONDS) -> SessionView:
    """Classify the slot containing ``now`` and, when CLOSED, the next valid session."""
    if not calendar:
        return SessionView(UNKNOWN, None, 'calendar_unavailable')
    now = ensure_utc(now)
    epoch = int(now.timestamp())
    slot = datetime.fromtimestamp(epoch - epoch % timeframe_seconds, tz=timezone.utc)
    status = classify_interval(calendar, slot, slot + timedelta(seconds=timeframe_seconds), timeframe_seconds)
    if status != CLOSED:
        return SessionView(status, None, 'broker_calendar' if status == OPEN else 'calendar_incompatible')
    from .broker_session_gap import next_open_minute
    nxt = next_open_minute(calendar=calendar, start=now)
    return SessionView(CLOSED if nxt is not None else UNKNOWN, nxt,
                       'broker_calendar' if nxt is not None else 'next_session_unknown')


async def broker_calendar(broker: Any, symbol: str, db=None, *, adapter_factory=None) -> dict | None:
    """Cached broker-owned calendar. Failure is cached briefly -> controlled revalidation."""
    key = (str(getattr(broker, 'id', '')), str(symbol).upper())
    hit = _CALENDAR_CACHE.get(key)
    if hit and time.monotonic() < hit[0]:
        return hit[1]
    calendar = None
    try:
        from .broker_session_gap import fetch_tradelocker_calendar
        if adapter_factory is None:
            from ..brokers.factory import get_broker_adapter as adapter_factory
        calendar = await fetch_tradelocker_calendar(adapter_factory(broker, db), symbol)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # never log broker bodies/credentials
        logger.warning('FUNDED_MD_CALENDAR_UNAVAILABLE account_suffix=%s error_type=%s',
                       key[0][-4:], type(exc).__name__)
    ttl = (max(300, int(getattr(settings, 'live_tradelocker_session_calendar_ttl_seconds', 3600)))
           if calendar else max(60, int(getattr(settings, 'funded_market_recovery_calendar_retry_seconds', 300))))
    _CALENDAR_CACHE[key] = (time.monotonic() + ttl, calendar)
    return calendar


def _detached_calendar_loader(broker: Any, db=None):
    """Snapshot the broker identity and adapter while the ORM row is still loaded.

    ``handle_backfill_wait`` rolls back before broker I/O, which expires every ORM
    instance in the AsyncSession; a later synchronous ``broker.id`` read then raises
    sqlalchemy MissingGreenlet. The adapter copies its credentials in ``__init__``,
    so building it here (like the STANDARD path does) keeps the I/O transaction-free.
    """
    key = SimpleNamespace(id=str(getattr(broker, 'id', '')))
    adapter, build_error = None, None
    try:
        from ..brokers.factory import get_broker_adapter
        adapter = get_broker_adapter(broker, db)
    except Exception as exc:  # reported (and cached briefly) as calendar UNKNOWN below
        build_error = exc

    def factory(*_args):
        if adapter is None:
            raise build_error or RuntimeError('broker_adapter_unavailable')
        return adapter

    async def load(_broker, symbol, _db=None):
        return await broker_calendar(key, symbol, None, adapter_factory=factory)

    return load


# --------------------------------------------------------------------------- candle math


def missing_slots(cursor: datetime, first_pending: datetime, present: Iterable[datetime],
                  step: int = SUPPORTED_TIMEFRAME_SECONDS) -> list[datetime]:
    """Every aligned candle OPEN strictly between cursor and first_pending not yet stored."""
    cursor, first_pending = ensure_utc(cursor), ensure_utc(first_pending)
    have = {ensure_utc(t) for t in present}
    out, slot = [], cursor + timedelta(seconds=step)
    while slot < first_pending:
        if slot not in have:
            out.append(slot)
        slot += timedelta(seconds=step)
    return out


def contiguous_runs(slots: list[datetime], step: int = SUPPORTED_TIMEFRAME_SECONDS) -> list[tuple[datetime, datetime]]:
    """[(first_missing_open, end_exclusive)] runs, chronological."""
    runs: list[tuple[datetime, datetime]] = []
    for slot in sorted(slots):
        if runs and runs[-1][1] == slot:
            runs[-1] = (runs[-1][0], slot + timedelta(seconds=step))
        else:
            runs.append((slot, slot + timedelta(seconds=step)))
    return runs


def validate_backfilled_rows(rows: Iterable[dict], *, cursor: datetime, first_pending: datetime,
                             step: int = SUPPORTED_TIMEFRAME_SECONDS) -> list[datetime]:
    """Real, closed, aligned, sane TradeLocker candles strictly inside the gap. Raises on any defect."""
    from .retained_strategy_state import canonical_candle
    cursor, first_pending = ensure_utc(cursor), ensure_utc(first_pending)
    opens: list[datetime] = []
    for row in rows:
        try:
            bar = canonical_candle(row)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError('backfill_invalid_candle') from None
        at = ensure_utc(bar['Date'])
        if not (cursor < at < first_pending) or int(at.timestamp()) % step:
            raise ValueError('backfill_timestamp_out_of_interval_or_unaligned')
        if row.get('is_closed') is not True or str(row.get('source') or '').upper() not in SUPPORTED_PROVIDERS:
            raise ValueError('backfill_requires_real_closed_broker_candles')
        if (bar['Low'] > min(bar['Open'], bar['Close']) or bar['High'] < max(bar['Open'], bar['Close'])
                or bar['Low'] <= 0 or bar['Volume'] < 0):
            raise ValueError('backfill_invalid_ohlcv')
        if opens and at <= opens[-1]:
            raise ValueError('backfill_not_strictly_ordered')
        opens.append(at)
    return opens


def validate_crossing(*, deployment: Any, rows: list[dict], cursor: datetime | None,
                      expected_cursor: datetime | None, target: datetime | None,
                      calendar: dict | None, suppressed: bool, now: datetime) -> tuple[datetime, ...]:
    """Runner-side re-check (under the deployment lock) before crossing absent slots.

    Every precondition is re-derived from authoritative PostgreSQL rows; the
    caller's flag alone is never permission to move the cursor.
    """
    if not is_funded(deployment) or not enabled():
        raise ValueError('crossing_requires_funded_policy')
    if str(getattr(deployment, 'mode', '') or '').upper() not in {'DEMO', 'LIVE'}:
        raise ValueError('crossing_requires_broker_mode')
    if parse_timeframe_to_seconds(str(getattr(deployment, 'timeframe', '') or '')) != SUPPORTED_TIMEFRAME_SECONDS:
        raise ValueError('crossing_requires_m5')
    if not suppressed:
        raise ValueError('crossing_requires_suppressed_orders')
    if not calendar or cursor is None or target is None or ensure_utc(cursor) != ensure_utc(expected_cursor):
        raise ValueError('crossing_evidence_mismatch')
    from .verified_recovery import validate_recovery_candles
    return validate_recovery_candles(candles=rows, cursor=ensure_utc(cursor), target=ensure_utc(target),
                                     calendar=calendar, now=ensure_utc(now), step=SUPPORTED_TIMEFRAME_SECONDS)


# --------------------------------------------------------------------------- durable ledger


@dataclass(frozen=True)
class GapLedger:
    attempts: int
    last_attempt_at: datetime | None
    unavailable_reported: bool


def recovery_lock_key(deployment_id: UUID | str) -> int:
    # Separate namespace from the runner's deployment locks.
    return deployment_lock_key(f'funded-market-recovery:{deployment_id}')


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _try_recovery_lock(db, deployment_id: UUID) -> bool:
    return bool((await db.execute(text('SELECT pg_try_advisory_xact_lock(:key)'),
                                  {'key': recovery_lock_key(deployment_id)})).scalar())


async def _load_broker(db, deployment: Any):
    return (await db.execute(select(BrokerAccount).where(
        BrokerAccount.id == deployment.broker_account_id))).scalar_one_or_none()


async def load_gap_ledger(db, deployment_id: UUID, missing_key: str) -> GapLedger:
    rows = (await db.execute(
        select(LiveTradeLog.event_type, LiveTradeLog.created_at).where(
            LiveTradeLog.deployment_id == deployment_id,
            LiveTradeLog.event_type.in_((EVENT_ATTEMPT, EVENT_UNAVAILABLE)),
            LiveTradeLog.metadata_json['missing_open'].astext == missing_key,
        )
    )).all()
    attempts = [ensure_utc(r.created_at) for r in rows if r.event_type == EVENT_ATTEMPT]
    return GapLedger(len(attempts), max(attempts) if attempts else None,
                     any(r.event_type == EVENT_UNAVAILABLE for r in rows))


def _log_row(deployment: Any, event_type: str, message: str, level: str, metadata: dict,
             created_at: datetime | None = None) -> LiveTradeLog:
    row = LiveTradeLog(deployment_id=deployment.id, user_id=deployment.user_id, event_type=event_type,
                       level=level, message=message, metadata_json=metadata)
    if created_at is not None:
        # Backoff is measured against the same clock that claimed the attempt.
        row.created_at = ensure_utc(created_at)
    return row


async def claim_backfill_attempt(db, deployment: Any, missing_key: str, *, now: datetime,
                                 detail: dict) -> tuple[str, int]:
    """Durably claim one bounded attempt, serialized across processes. Commits.

    Returns (CLAIMED|BUSY|EXHAUSTED|BACKOFF, attempts_spent_including_this_claim).
    """
    if not await _try_recovery_lock(db, deployment.id):
        await db.rollback()
        return 'BUSY', 0
    ledger = await load_gap_ledger(db, deployment.id, missing_key)
    if ledger.attempts >= max_backfill_attempts():
        await db.rollback()
        return 'EXHAUSTED', ledger.attempts
    if ledger.last_attempt_at is not None and ensure_utc(now) < ledger.last_attempt_at + timedelta(
            seconds=backfill_backoff_seconds(ledger.attempts)):
        await db.rollback()
        return 'BACKOFF', ledger.attempts
    attempt = ledger.attempts + 1
    db.add(_log_row(deployment, EVENT_ATTEMPT, f'Funded gap backfill attempt {attempt}/{max_backfill_attempts()}',
                    'WARNING', {**detail, 'missing_open': missing_key, 'attempt': attempt,
                                'max_attempts': max_backfill_attempts()}, created_at=now))
    await db.commit()  # releases the xact lock; the claim row is durable before any broker call
    return 'CLAIMED', attempt


async def record_session_event(deployment_id: UUID, event_type: str, metadata: dict, *, session_factory=None) -> None:
    """Best-effort durable session transition (collector side). Never raises."""
    try:
        if session_factory is None:
            from ...db.session import async_session as session_factory
        async with session_factory() as db:
            row = (await db.execute(select(StrategyDeployment.id, StrategyDeployment.user_id).where(
                StrategyDeployment.id == deployment_id))).one_or_none()
            if row is None:
                return
            message = ('Broker calendar verified market closure; polling paused until next session'
                       if event_type == EVENT_SESSION_CLOSED else 'Market session resumed; fresh candle observed')
            db.add(LiveTradeLog(deployment_id=row.id, user_id=row.user_id, event_type=event_type,
                                level='INFO', message=message, metadata_json=metadata))
            await db.commit()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning('FUNDED_MD_SESSION_EVENT_NOT_PERSISTED deployment=%s event=%s error_type=%s',
                       deployment_id, event_type, type(exc).__name__)


async def funded_deployment_ids(ids: list[UUID], *, session_factory=None) -> set[UUID]:
    """Subset of collector-registry ids that are FUNDED (one indexed query)."""
    if not ids or not enabled():
        return set()
    if session_factory is None:
        from ...db.session import async_session as session_factory
    async with session_factory() as db:
        rows = (await db.execute(select(StrategyDeployment.id).where(
            StrategyDeployment.id.in_(ids), StrategyDeployment.account_policy_type == 'FUNDED'))).scalars().all()
    return set(rows)


# --------------------------------------------------------------------------- scheduler hook


async def _gap_rows(db, deployment: Any, cursor: datetime, first_pending: datetime) -> list[dict]:
    cols = ('candle_time', 'open', 'high', 'low', 'close', 'volume', 'source', 'is_closed')
    return [dict(r) for r in (await db.execute(select(*(getattr(LiveMarketCandle, c) for c in cols)).where(
        LiveMarketCandle.deployment_id == deployment.id,
        LiveMarketCandle.timeframe == deployment.timeframe,
        LiveMarketCandle.candle_time > cursor,
        LiveMarketCandle.candle_time < first_pending,
    ).order_by(LiveMarketCandle.candle_time))).mappings().all()]


def _wait_result(deployment: Any, *, state: str, session: str, missing: datetime, reason: str, **extra) -> dict:
    return {'deployment_id': str(deployment.id), 'ran': False, 'skipped': True,
            'reason': f'FUNDED_MARKET_DATA_{state}', 'market_data_state': state, 'session': session,
            'missing_candle_open': missing.isoformat(), 'new_entries_blocked': True,
            'cursor_unchanged': True, 'detail': reason, **extra}


async def _mark_unavailable(db, deployment: Any, missing_key: str, *, reason: str, session: str,
                            ledger: GapLedger | None = None) -> None:
    """Report once per missing candle; surface on the deployment without pausing it."""
    ledger = ledger or await load_gap_ledger(db, deployment.id, missing_key)
    deployment.runner_last_error = (f'{UNAVAILABLE_ERROR_PREFIX}: missing candle {missing_key} not recovered '
                                    f'({reason}); new entries blocked, cursor unchanged')[:1000]
    if not ledger.unavailable_reported:
        db.add(_log_row(deployment, EVENT_UNAVAILABLE, deployment.runner_last_error, 'ERROR',
                        {'missing_open': missing_key, 'reason': reason, 'session': session,
                         'attempts': ledger.attempts, 'needs_attention': True,
                         'candles_fabricated': False}))
        logger.error('FUNDED_MD_DATA_UNAVAILABLE deployment=%s missing_open=%s reason=%s session=%s attempts=%s',
                     deployment.id, missing_key, reason, session, ledger.attempts)
    await db.commit()


async def handle_backfill_wait(db, deployment: Any, *, cursor: datetime, first_pending: datetime,
                               newest: datetime, now: datetime | None = None,
                               calendar_loader=None, fetch=None, runner=None) -> dict | None:
    """Own the FUNDED WAIT_FOR_BACKFILL state. Returns None only for providers this
    phase does not support (caller keeps its unchanged conservative behaviour)."""
    now = ensure_utc(now or _utcnow())
    cursor, first_pending = ensure_utc(cursor), ensure_utc(first_pending)
    step = parse_timeframe_to_seconds(str(deployment.timeframe or 'M5'))
    key = str(deployment.id)
    missing_open = cursor + timedelta(seconds=step)
    missing_key = missing_open.isoformat()

    broker = await _load_broker(db, deployment)
    from ..brokers.factory import get_broker_code
    provider = get_broker_code(broker) if broker is not None else 'UNKNOWN'
    if provider not in SUPPORTED_PROVIDERS or step != SUPPORTED_TIMEFRAME_SECONDS:
        if key not in _UNSUPPORTED_LOGGED:
            _UNSUPPORTED_LOGGED.add(key)
            logger.warning('FUNDED_MD_RECOVERY_UNSUPPORTED deployment=%s provider=%s timeframe_s=%s '
                           'behaviour=existing_conservative_wait', key, provider, step)
        return None

    if time.monotonic() < _EVAL_AFTER.get(key, 0.0):
        return _wait_result(deployment, state='RECOVERING', session='PENDING', missing=missing_open,
                            reason='evaluation_throttled')
    _EVAL_AFTER[key] = time.monotonic() + evaluation_interval_seconds()

    symbol = str(deployment.broker_symbol or deployment.instrument)
    # Bind broker identity/adapter BEFORE the rollback expires the ORM row.
    loader = calendar_loader or _detached_calendar_loader(broker, db)
    await db.rollback()  # no transaction held across broker I/O
    calendar = await loader(broker, symbol, db)
    await db.refresh(deployment)
    if ensure_utc(deployment.last_processed_candle_time) != cursor:
        return _wait_result(deployment, state='RECOVERING', session='PENDING', missing=missing_open,
                            reason='cursor_moved_concurrently')
    session = classify_interval(calendar, missing_open, first_pending, step)

    if session == CLOSED:
        # Every absent slot is broker-verified closed: nothing exists to backfill.
        # The runner re-validates under its lock, suppresses orders, and restores
        # (native checkpoint) or rebuilds (full history) the strategy state.
        if runner is None:
            from .strategy_runner import run_strategy_for_deployment as runner
        result = await runner(db, deployment.id, execute=True, refresh_broker_candles=False,
                              candle_time=first_pending, suppress_broker_order_for_catchup=True,
                              funded_session_crossing={'calendar': calendar, 'expected_cursor': cursor})
        final = str(result.get('final_action') or '').upper()
        await db.refresh(deployment)
        advanced = ensure_utc(deployment.last_processed_candle_time) == first_pending
        if not (result.get('success') and advanced):
            logger.warning('FUNDED_MD_SESSION_GAP_CROSSING_PENDING deployment=%s missing_open=%s first_real_open=%s '
                           'final_action=%s', key, missing_key, first_pending.isoformat(), final)
            return _wait_result(deployment, state='RECOVERING', session=CLOSED, missing=missing_open,
                                reason=f'runner:{final or "unsuccessful"}', runner=result)
        if str(deployment.runner_last_error or '').startswith(UNAVAILABLE_ERROR_PREFIX):
            deployment.runner_last_error = None
        db.add(_log_row(deployment, EVENT_GAP_RECOVERED,
                        'Broker-verified closed session crossed; strategy state restored/rebuilt, orders suppressed',
                        'INFO', {'missing_open': missing_key, 'cursor_before': cursor.isoformat(),
                                 'cursor_after': first_pending.isoformat(), 'session': CLOSED,
                                 'historical_orders_suppressed': True, 'final_action': final,
                                 'pending_after': max(0, int((ensure_utc(newest) - first_pending).total_seconds() // step))}))
        await db.commit()
        _EVAL_AFTER.pop(key, None)
        logger.warning('FUNDED_MD_SESSION_GAP_RECOVERED deployment=%s cursor_before=%s cursor_after=%s orders=0',
                       key, cursor.isoformat(), first_pending.isoformat())
        return {'deployment_id': key, 'ran': True, 'skipped': False, 'reason': 'FUNDED_SESSION_GAP_RECOVERED',
                'market_data_state': 'RECOVERED', 'session': CLOSED, 'historical_orders_suppressed': True,
                'cursor_before': cursor.isoformat(), 'cursor_after': first_pending.isoformat(), 'runner': result}

    # OPEN or UNKNOWN: the absent slots may have traded. Bounded, durable backfill of
    # exactly the missing interval; never fabricate, never move the cursor.
    gap_bars = int((first_pending - cursor).total_seconds() // step)
    count = gap_bars + 2
    if count > max(120, int(getattr(settings, 'live_tradelocker_gap_backfill_max_bars', 6000))):
        await _mark_unavailable(db, deployment, missing_key, reason='gap_beyond_broker_lookback', session=session)
        return _wait_result(deployment, state='UNAVAILABLE', session=session, missing=missing_open,
                            reason='gap_beyond_broker_lookback')
    status, attempt = await claim_backfill_attempt(db, deployment, missing_key, now=now, detail={
        'session': session, 'first_pending': first_pending.isoformat(), 'requested_bars': count,
        'cursor': cursor.isoformat()})
    if status == 'EXHAUSTED':
        await db.refresh(deployment)
        await _mark_unavailable(db, deployment, missing_key, reason='backfill_attempts_exhausted', session=session)
        return _wait_result(deployment, state='UNAVAILABLE', session=session, missing=missing_open,
                            reason='backfill_attempts_exhausted', attempts=attempt)
    if status != 'CLAIMED':
        return _wait_result(deployment, state='RECOVERING', session=session, missing=missing_open,
                            reason=status.lower(), attempts=attempt)

    outcome, error_type, remaining = 'NOT_RETURNED', None, None
    try:
        timeout = max(5.0, float(getattr(settings, 'funded_market_recovery_fetch_timeout_seconds', 90)))
        if fetch is None:
            from .broker_candle_service import refresh_deployment_candles as fetch
        await asyncio.wait_for(fetch(db, deployment.id, count=count, before=first_pending), timeout=timeout)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        outcome, error_type = 'FETCH_FAILED', type(exc).__name__
        await db.rollback()
    if outcome != 'FETCH_FAILED':
        # The candle refresh commits/rolls back internally; reload before reading attributes.
        await db.refresh(deployment)
        try:
            present = validate_backfilled_rows(await _gap_rows(db, deployment, cursor, first_pending),
                                               cursor=cursor, first_pending=first_pending, step=step)
            remaining = missing_slots(cursor, first_pending, present, step)
            if not remaining:
                outcome = 'RECOVERED'
            elif all(classify_interval(calendar, a, b, step) == CLOSED for a, b in contiguous_runs(remaining, step)):
                # Real candles returned; what is still absent is broker-verified closed.
                outcome = 'RECOVERED'
        except ValueError as exc:
            outcome, error_type = 'INVALID_DATA', str(exc)[:120]
    await db.refresh(deployment)
    db.add(_log_row(deployment, EVENT_RESULT, f'Funded gap backfill attempt {attempt}: {outcome}',
                    'INFO' if outcome == 'RECOVERED' else 'WARNING',
                    {'missing_open': missing_key, 'attempt': attempt, 'outcome': outcome, 'session': session,
                     'error_type': error_type, 'requested_bars': count,
                     'still_missing': len(remaining) if remaining is not None else None}))
    if outcome == 'RECOVERED':
        if str(deployment.runner_last_error or '').startswith(UNAVAILABLE_ERROR_PREFIX):
            deployment.runner_last_error = None
        await db.commit()
        _EVAL_AFTER.pop(key, None)  # next scheduler tick processes the recovered candles chronologically
        logger.warning('FUNDED_MD_BACKFILL_RECOVERED deployment=%s missing_open=%s attempt=%s',
                       key, missing_key, attempt)
        return _wait_result(deployment, state='RECOVERED', session=session, missing=missing_open,
                            reason='backfill_verified', attempts=attempt)
    await db.commit()
    if outcome == 'INVALID_DATA' or attempt >= max_backfill_attempts():
        await _mark_unavailable(db, deployment, missing_key, session=session,
                                reason='invalid_broker_candles' if outcome == 'INVALID_DATA' else 'backfill_attempts_exhausted')
        return _wait_result(deployment, state='UNAVAILABLE', session=session, missing=missing_open,
                            reason=outcome.lower(), attempts=attempt)
    logger.warning('FUNDED_MD_BACKFILL_RETRY_SCHEDULED deployment=%s missing_open=%s attempt=%s/%s outcome=%s '
                   'retry_in_s=%s', key, missing_key, attempt, max_backfill_attempts(), outcome,
                   backfill_backoff_seconds(attempt))
    return _wait_result(deployment, state='RECOVERING', session=session, missing=missing_open,
                        reason=outcome.lower(), attempts=attempt)


def _reset_process_state_for_tests() -> None:
    _EVAL_AFTER.clear()
    _UNSUPPORTED_LOGGED.clear()
    _CALENDAR_CACHE.clear()


__all__ = [
    'OPEN', 'CLOSED', 'UNKNOWN', 'SessionView', 'GapLedger', 'is_funded', 'enabled', 'session_at',
    'classify_interval', 'broker_calendar', 'missing_slots', 'contiguous_runs', 'validate_backfilled_rows',
    'validate_crossing', 'funded_signal_block_reason', 'handle_backfill_wait', 'claim_backfill_attempt',
    'load_gap_ledger', 'record_session_event', 'funded_deployment_ids', 'backfill_backoff_seconds',
]

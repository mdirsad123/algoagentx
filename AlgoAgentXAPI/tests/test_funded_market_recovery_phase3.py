"""Funded V1 Phase 3 — market lifecycle & automatic recovery (TradeLocker first).

No broker orders, no network: the broker boundary is a fake TradeLocker that returns
realistic /trade/instruments + /trade/sessions payloads (native ``sub_type`` schema,
America/New_York, daily 17:00-18:00 break, Fri 17:00 -> Sun 18:00 weekend, Christmas
CLOSE holiday) and realistic history rows. The REAL handler, scheduler, runner, collector
and Redis consumer code is exercised; only PostgreSQL/Redis/broker I/O is faked.

PostgreSQL-backed checks (advisory-lock claim, JSONB ledger, duplicate upsert) run only
when FUNDED_STATE_TEST_DATABASE_URL points at a DISPOSABLE database.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
LIVE = API_ROOT / 'app' / 'services' / 'live'
DB_URL = os.getenv('FUNDED_STATE_TEST_DATABASE_URL')
requires_pg = pytest.mark.skipif(not DB_URL, reason='FUNDED_STATE_TEST_DATABASE_URL not set')
M5 = timedelta(minutes=5)


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def _md():
    import app.main  # noqa: F401  (model registry)
    from app.services.live import funded_market_recovery as md

    md._reset_process_state_for_tests()
    return md


# --------------------------------------------------------------------------- realistic TradeLocker fixtures

def _day(start: str, end: str) -> dict:
    return {'startTime': start, 'endTime': end}


def tradelocker_session(*, holidays=None, block=False, tz='America/New_York') -> dict:
    """GET /trade/sessions/{id} 'd' payload. sessionTime is Sun..Sat (TradeLocker docs).

    XAUUSD-style: Sun 18:00 open, Mon-Thu 00:00-17:00 + 18:00-24:00, Fri 00:00-17:00,
    Sat closed. Zero-length entries are placeholders (not 24h OPEN).
    """
    closed = _day('00:00', '00:00')
    main = [closed] + [_day('00:00', '17:00')] * 5 + [closed]
    evening = [_day('18:00', '24:00')] + [_day('18:00', '24:00')] * 4 + [closed, closed]
    return {
        'id': 333, 'name': 'XAUUSD_SESSION', 'timeZone': tz, 'blockTrading': block,
        'holidays': holidays if holidays is not None else [{'date': '2026-12-25', 'workingState': 'CLOSE'}],
        'session_regular': {'sub_type': [{'name': 'OPEN', 'sessionTime': main},
                                         {'name': 'OPEN', 'sessionTime': evening}]},
    }


class FakeTradeLocker:
    """Adapter double: only the three read-only metadata routes the calendar fetch uses."""

    def __init__(self, *, fail_with: str | None = None, session: dict | None = None):
        self.fail_with, self.session, self.calls = fail_with, session or tradelocker_session(), []

    async def _instrument(self, symbol):
        self.calls.append(('instrument', symbol))
        return {'tradableInstrumentId': 4711, 'routes': [{'type': 'INFO', 'id': 1}, {'type': 'TRADE', 'id': 2}]}

    async def _request(self, method, path, *, params=None):
        self.calls.append((method, path, params))
        if self.fail_with:
            raise RuntimeError(self.fail_with)
        if path == '/trade/instruments/4711':
            return {'s': 'ok', 'd': {'tradeSessionId': 333, 'name': 'XAUUSD'}}
        if path == '/trade/sessions/333':
            return {'s': 'ok', 'd': self.session}
        raise AssertionError(f'unexpected route {path}')


def bar(at: datetime, close: float = 2650.0, **extra) -> dict:
    return {'candle_time': at, 'open': Decimal(str(close - 0.4)), 'high': Decimal(str(close + 1.1)),
            'low': Decimal(str(close - 1.3)), 'close': Decimal(str(close)), 'volume': Decimal('148'),
            'source': 'TRADELOCKER', 'is_closed': True, 'symbol': 'XAUUSD', **extra}


FRI_LAST = utc('2026-11-27T21:55')   # Fri 16:55 New York (EST): last candle before the weekend
SUN_FIRST = utc('2026-11-29T23:00')  # Sun 18:00 New York: first candle of the new session


# --------------------------------------------------------------------------- 1-4 session classification


def test_confirmed_tradelocker_weekend_closure_and_next_session():
    md = _md()
    cal = tradelocker_session()
    view = md.session_at(cal, utc('2026-11-28T12:00'))
    assert view.status == md.CLOSED and view.next_open == SUN_FIRST
    assert md.classify_interval(cal, FRI_LAST + M5, SUN_FIRST) == md.CLOSED
    # Daily 17:00-18:00 NY maintenance break is a CLOSED interval too.
    assert md.classify_interval(cal, utc('2026-11-24T22:00'), utc('2026-11-24T23:00')) == md.CLOSED


def test_normal_open_session_and_open_gap():
    md = _md()
    cal = tradelocker_session()
    assert md.session_at(cal, utc('2026-11-25T15:02')).status == md.OPEN
    # One absent bar inside trading hours is NOT a closure.
    assert md.classify_interval(cal, utc('2026-11-25T15:00'), utc('2026-11-25T15:05')) == md.OPEN
    # A gap that straddles the close keeps the OPEN verdict (some slots could have traded).
    assert md.classify_interval(cal, utc('2026-11-27T21:50'), SUN_FIRST) == md.OPEN


@pytest.mark.parametrize('calendar', [
    None,                                                   # network/API failure -> no calendar
    tradelocker_session(block=True),                        # administrative block is not a closure
    tradelocker_session(tz='Mars/Olympus_Mons'),            # unknown timezone
    {**tradelocker_session(), 'session_regular': {'opaque': 1}},  # unsupported schema
])
def test_unknown_session_is_data_unavailable_not_closure(calendar):
    md = _md()
    assert md.classify_interval(calendar, FRI_LAST + M5, SUN_FIRST) == md.UNKNOWN
    assert md.session_at(calendar, utc('2026-11-28T12:00')).status == md.UNKNOWN


def test_weekend_holiday_and_dst_from_broker_calendar():
    md = _md()
    cal = tradelocker_session()
    # Christmas (Fri) is a broker-declared CLOSE day: Thu evening session ends at local midnight.
    assert md.classify_interval(cal, utc('2026-12-25T05:00'), utc('2026-12-27T23:00')) == md.CLOSED
    assert md.classify_interval(cal, utc('2026-12-24T22:00'), utc('2026-12-24T23:00')) == md.CLOSED  # daily break
    assert md.classify_interval(cal, utc('2026-12-25T04:55'), utc('2026-12-25T05:00')) == md.OPEN   # Thu 23:55 NY
    # DST: in July New York is UTC-4, so Friday's close is 21:00 UTC (not 22:00).
    assert md.classify_interval(cal, utc('2026-07-24T21:00'), utc('2026-07-26T22:00')) == md.CLOSED
    assert md.classify_interval(cal, utc('2026-07-24T20:55'), utc('2026-07-24T21:00')) == md.OPEN
    assert md.session_at(cal, utc('2026-07-25T12:00')).next_open == utc('2026-07-26T22:00')


@pytest.mark.asyncio
async def test_calendar_fetch_uses_instrument_session_routes_and_caches_failures(monkeypatch):
    md = _md()
    broker = SimpleNamespace(id=uuid.uuid4())
    ok = FakeTradeLocker()
    assert (await md.broker_calendar(broker, 'XAUUSD', adapter_factory=lambda *_: ok))['timeZone'] == 'America/New_York'
    assert [c[1] for c in ok.calls[1:]] == ['/trade/instruments/4711', '/trade/sessions/333']
    await md.broker_calendar(broker, 'XAUUSD', adapter_factory=lambda *_: ok)
    assert len(ok.calls) == 3  # cached

    broken_broker = SimpleNamespace(id=uuid.uuid4())
    down = FakeTradeLocker(fail_with='HTTP 503 upstream unavailable')
    assert await md.broker_calendar(broken_broker, 'XAUUSD', adapter_factory=lambda *_: down) is None
    calls = len(down.calls)
    assert await md.broker_calendar(broken_broker, 'XAUUSD', adapter_factory=lambda *_: down) is None
    assert len(down.calls) == calls  # controlled revalidation: failure cached, no hammering


# --------------------------------------------------------------------------- in-memory world for the real handler


class Clock:
    def __init__(self, at: datetime):
        self.at = at
        self.epoch = at

    def now(self):
        return self.at

    def mono(self):
        return (self.at - self.epoch).total_seconds() + 1000.0


class World:
    """Authoritative state normally in PostgreSQL: deployment row, candles, live_trade_logs."""

    def __init__(self, *, cursor: datetime, candles=(), policy='FUNDED', broker_history=(), clock=None):
        self.clock = clock or Clock(SUN_FIRST + timedelta(minutes=5, seconds=3))
        self.deployment = SimpleNamespace(
            id=uuid.uuid4(), user_id=uuid.uuid4(), broker_account_id=uuid.uuid4(), strategy_id=uuid.uuid4(),
            account_policy_type=policy, mode='DEMO', status='RUNNING', auto_runner_enabled=True,
            auto_trade_enabled=True, timeframe='M5', instrument='XAUUSD', broker_symbol='XAUUSD',
            instrument_key=None, last_processed_candle_time=cursor, runner_last_error=None, next_run_at=None,
            last_runner_at=None, last_heartbeat_at=None, last_runner_wakeup_at=None, runner_error_count=0,
            capital=Decimal('100000'))
        self.broker = SimpleNamespace(id=self.deployment.broker_account_id, broker_code='TRADELOCKER',
                                      broker_name='TradeLocker', broker_provider=SimpleNamespace(code='TRADELOCKER'))
        self.candles = {c['candle_time']: c for c in candles}
        self.broker_history = {c['candle_time']: c for c in broker_history}
        self.logs: list = []
        self.fetches: list = []

    def events(self, kind):
        return [r for r in self.logs if r.event_type == kind]


class FakeDB:
    def __init__(self, world: World):
        self.world = world

    def add(self, row):
        if getattr(row, 'created_at', None) is None:
            row.created_at = self.world.clock.now()
        self.world.logs.append(row)

    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def refresh(self, *_a, **_k):
        return None

    async def flush(self):
        return None


def install_world(monkeypatch, md, world: World, *, lock=True):
    async def ledger(_db, deployment_id, missing_key):
        rows = [r for r in world.logs if r.deployment_id == deployment_id
                and (r.metadata_json or {}).get('missing_open') == missing_key]
        attempts = [r.created_at for r in rows if r.event_type == md.EVENT_ATTEMPT]
        return md.GapLedger(len(attempts), max(attempts) if attempts else None,
                            any(r.event_type == md.EVENT_UNAVAILABLE for r in rows))

    async def gap_rows(_db, _dep, cursor, first_pending):
        return [dict(world.candles[t]) for t in sorted(world.candles) if cursor < t < first_pending]

    async def try_lock(_db, _id):
        return lock

    async def load_broker(_db, _dep):
        return world.broker

    monkeypatch.setattr(md, 'load_gap_ledger', ledger)
    monkeypatch.setattr(md, '_gap_rows', gap_rows)
    monkeypatch.setattr(md, '_try_recovery_lock', try_lock)
    monkeypatch.setattr(md, '_load_broker', load_broker)
    monkeypatch.setattr(md, '_utcnow', world.clock.now)
    monkeypatch.setattr(md, 'time', SimpleNamespace(monotonic=world.clock.mono))
    return FakeDB(world)


def broker_fetch(world: World, *, raise_exc=None, duplicate=False):
    """TradeLocker history with ``before``: the ``count`` newest bars strictly before it,
    upserted on the (deployment, symbol, timeframe, candle_time) identity."""

    async def fetch(_db, deployment_id, *, count, before):
        world.fetches.append({'count': count, 'before': before, 'at': world.clock.now()})
        if raise_exc is not None:
            raise raise_exc
        rows = [world.broker_history[t] for t in sorted(world.broker_history) if t < before][-count:]
        if duplicate:
            rows = rows + rows[-2:]  # broker repeats the newest bars in one response
        for row in rows:
            world.candles[row['candle_time']] = dict(row)  # unique key -> upsert, never a 2nd row
        return {'upserted_count': len(rows)}

    return fetch


def engine(world: World, *, signals=None, orders=None):
    """Runner double for handler tests: honours the runner contract (cursor monotonic,
    REAL validate_crossing for gaps, suppressed => no order). The real runner is
    exercised separately below."""
    from app.services.live import funded_market_recovery as fm
    orders = orders if orders is not None else []
    calls = []

    async def run(_db, deployment_id, execute=True, *, candle_time=None, suppress_broker_order_for_catchup=False,
                  funded_session_crossing=None, **_kw):
        dep = world.deployment
        cursor = dep.last_processed_candle_time
        calls.append({'candle': candle_time, 'suppressed': suppress_broker_order_for_catchup,
                      'crossing': funded_session_crossing is not None})
        if candle_time <= cursor:
            return {'success': True, 'duplicate': True, 'final_action': 'CANDLE_ALREADY_PROCESSED'}
        if candle_time != cursor + M5:
            if funded_session_crossing is None:
                return {'success': False, 'final_action': 'HOLD_CANDLE_GAP'}
            rows = [world.candles[t] for t in sorted(world.candles) if cursor < t <= candle_time]
            try:
                fm.validate_crossing(deployment=dep, rows=rows, cursor=cursor,
                                     expected_cursor=funded_session_crossing['expected_cursor'],
                                     target=candle_time, calendar=funded_session_crossing['calendar'],
                                     suppressed=suppress_broker_order_for_catchup, now=world.clock.now())
            except ValueError:
                return {'success': False, 'final_action': 'HOLD_FUNDED_CROSSING_REJECTED'}
        if candle_time not in world.candles:
            return {'success': False, 'final_action': 'HOLD_CANDLE_MISSING'}
        signal = (signals or {}).get(candle_time, 'HOLD')
        if signal != 'HOLD' and not suppress_broker_order_for_catchup and execute:
            reason = fm.funded_signal_block_reason(candle_open=candle_time, timeframe='M5', now=world.clock.now(),
                                                   global_max_age=60) if fm.is_funded(dep) else None
            if reason is None:
                orders.append(candle_time)
        dep.last_processed_candle_time = candle_time
        return {'success': True, 'final_action': 'HOLD_IGNORED' if signal == 'HOLD' else 'SIGNAL', 'signal': signal}

    run.calls = calls
    run.orders = orders
    return run


# --------------------------------------------------------------------------- 5-9 gap recovery


@pytest.mark.asyncio
async def test_missing_candle_in_open_session_bounded_backfill_of_exact_interval(monkeypatch):
    md = _md()
    cursor, hole, after = utc('2026-11-25T15:00'), utc('2026-11-25T15:05'), utc('2026-11-25T15:10')
    world = World(cursor=cursor, candles=[bar(cursor), bar(after)], broker_history=[bar(cursor), bar(hole), bar(after)],
                  clock=Clock(after + timedelta(minutes=5, seconds=4)))
    db = install_world(monkeypatch, md, world)
    calendar_loader = AsyncMock(return_value=tradelocker_session())
    out = await md.handle_backfill_wait(db, world.deployment, cursor=cursor, first_pending=after, newest=after,
                                        calendar_loader=calendar_loader, fetch=broker_fetch(world),
                                        runner=AsyncMock(side_effect=AssertionError('no crossing in OPEN')))
    assert out['market_data_state'] == 'RECOVERED' and out['session'] == md.OPEN
    assert world.fetches == [{'count': 4, 'before': after, 'at': world.clock.now()}]  # gap + margin only
    assert hole in world.candles and world.deployment.last_processed_candle_time == cursor  # cursor preserved
    attempt = world.events(md.EVENT_ATTEMPT)[0].metadata_json
    assert attempt['attempt'] == 1 and attempt['missing_open'] == hole.isoformat()
    assert world.events(md.EVENT_RESULT)[0].metadata_json['outcome'] == 'RECOVERED'
    # Chronological processing then proceeds through the existing PROCESS_NEXT plan.
    from app.services.live.candle_catchup import plan_recovery
    plan = plan_recovery(last_processed=cursor, first_pending=hole, newest=after, timeframe_seconds=300)
    assert plan.action == 'PROCESS_NEXT' and plan.target == hole and plan.pending_bars == 2


@pytest.mark.asyncio
async def test_api_timeouts_are_bounded_with_durable_backoff_then_unavailable(monkeypatch):
    md = _md()
    cursor, after = utc('2026-11-25T15:00'), utc('2026-11-25T15:10')
    world = World(cursor=cursor, candles=[bar(cursor), bar(after)], clock=Clock(utc('2026-11-25T15:15:04')))
    db = install_world(monkeypatch, md, world)
    loader = AsyncMock(return_value=tradelocker_session())
    fetch = broker_fetch(world, raise_exc=asyncio.TimeoutError())
    kw = dict(cursor=cursor, first_pending=after, newest=after, calendar_loader=loader, fetch=fetch)
    states = []
    for _ in range(200):  # an "infinite" scheduler loop, 15s apart for ~50 minutes
        out = await md.handle_backfill_wait(db, world.deployment, **kw)
        states.append(out['market_data_state'])
        world.clock.at += timedelta(seconds=15)
    assert len(world.fetches) == 3  # hard cap, never an infinite loop
    gaps = [(b['at'] - a['at']).total_seconds() for a, b in zip(world.fetches, world.fetches[1:])]
    assert gaps[0] >= 60 and gaps[1] >= 120  # exponential backoff
    assert states[-1] == 'UNAVAILABLE' and world.deployment.last_processed_candle_time == cursor
    assert len(world.events(md.EVENT_UNAVAILABLE)) == 1  # reported once
    assert world.deployment.runner_last_error.startswith(md.UNAVAILABLE_ERROR_PREFIX)
    assert after - M5 not in world.candles  # nothing fabricated


@pytest.mark.asyncio
async def test_busy_lock_means_another_process_is_backfilling(monkeypatch):
    md = _md()
    cursor, after = utc('2026-11-25T15:00'), utc('2026-11-25T15:10')
    world = World(cursor=cursor, candles=[bar(cursor), bar(after)], clock=Clock(utc('2026-11-25T15:15:04')))
    db = install_world(monkeypatch, md, world, lock=False)
    out = await md.handle_backfill_wait(db, world.deployment, cursor=cursor, first_pending=after, newest=after,
                                        calendar_loader=AsyncMock(return_value=tradelocker_session()),
                                        fetch=broker_fetch(world))
    assert out['detail'] == 'busy' and world.fetches == [] and world.events(md.EVENT_ATTEMPT) == []


@pytest.mark.asyncio
async def test_duplicate_history_rows_are_idempotent_and_bad_rows_rejected(monkeypatch):
    md = _md()
    cursor, after = utc('2026-11-25T15:00'), utc('2026-11-25T15:20')
    history = [bar(cursor + M5 * i, 2650 + i) for i in range(5)]
    world = World(cursor=cursor, candles=[history[0], history[4]], broker_history=history,
                  clock=Clock(utc('2026-11-25T15:25:04')))
    db = install_world(monkeypatch, md, world)
    out = await md.handle_backfill_wait(db, world.deployment, cursor=cursor, first_pending=after, newest=after,
                                        calendar_loader=AsyncMock(return_value=tradelocker_session()),
                                        fetch=broker_fetch(world, duplicate=True))
    assert out['market_data_state'] == 'RECOVERED'
    assert sorted(world.candles) == [h['candle_time'] for h in history]  # one row per identity
    # Verification rejects anything that is not a real, closed, aligned, ordered broker candle.
    for bad in ([bar(cursor + timedelta(minutes=7))], [bar(cursor + M5, source='SYNTHETIC')],
                [bar(cursor + M5, is_closed=False)], [bar(cursor + M5 * 2), bar(cursor + M5)],
                [{**bar(cursor + M5), 'high': Decimal('1')}], [{**bar(cursor + M5), 'volume': None}]):
        with pytest.raises(ValueError):
            md.validate_backfilled_rows(bad, cursor=cursor, first_pending=after)


@pytest.mark.asyncio
async def test_static_proof_duplicate_upsert_uses_unique_identity():
    text = (LIVE / 'broker_candle_service.py').read_text(encoding='utf-8')
    # Backfill uses the per-row (non-lightweight) path: duplicates inside one response
    # become repeated upserts on the unique constraint, never an extra row or an error.
    assert 'constraint="uq_live_market_candles_dep_symbol_tf_time"' in text
    recovery = (LIVE / 'funded_market_recovery.py').read_text(encoding='utf-8')
    assert 'fetch(db, deployment.id, count=count, before=first_pending)' in recovery
    assert 'lightweight' not in recovery


def test_missing_slot_and_run_math():
    md = _md()
    c = utc('2026-11-27T21:45')
    slots = md.missing_slots(c, utc('2026-11-27T22:10'), [utc('2026-11-27T21:55')])
    assert slots == [utc('2026-11-27T21:50'), utc('2026-11-27T22:00'), utc('2026-11-27T22:05')]
    assert md.contiguous_runs(slots) == [(utc('2026-11-27T21:50'), utc('2026-11-27T21:55')),
                                         (utc('2026-11-27T22:00'), utc('2026-11-27T22:10'))]


# --------------------------------------------------------------------------- network failure during CLOSED session


@pytest.mark.asyncio
async def test_network_failure_during_closed_session_never_crosses_until_calendar_verified(monkeypatch):
    md = _md()
    world = World(cursor=FRI_LAST, candles=[bar(FRI_LAST), bar(SUN_FIRST)], broker_history=[bar(FRI_LAST), bar(SUN_FIRST)])
    db = install_world(monkeypatch, md, world)
    calendar = {'value': None}
    loader = AsyncMock(side_effect=lambda *_: calendar['value'])
    runner = engine(world)
    kw = dict(cursor=FRI_LAST, first_pending=SUN_FIRST, newest=SUN_FIRST, calendar_loader=loader,
              fetch=broker_fetch(world), runner=runner)
    for _ in range(40):  # calendar unavailable: UNKNOWN -> bounded backfill only
        out = await md.handle_backfill_wait(db, world.deployment, **kw)
        world.clock.at += timedelta(seconds=30)
    assert out['session'] == md.UNKNOWN and out['market_data_state'] == 'UNAVAILABLE'
    assert runner.calls == [] and world.deployment.last_processed_candle_time == FRI_LAST
    assert len(world.fetches) == 3
    calendar['value'] = tradelocker_session()  # broker metadata reachable again
    world.clock.at += timedelta(minutes=10)
    out = await md.handle_backfill_wait(db, world.deployment, **kw)
    assert out['market_data_state'] == 'RECOVERED' and out['session'] == md.CLOSED
    assert world.deployment.last_processed_candle_time == SUN_FIRST
    assert runner.calls == [{'candle': SUN_FIRST, 'suppressed': True, 'crossing': True}]
    assert world.deployment.runner_last_error is None and len(world.fetches) == 3


@pytest.mark.asyncio
async def test_crossing_refused_when_gap_contains_open_slots(monkeypatch):
    md = _md()
    cursor = utc('2026-11-27T21:45')  # 21:50 (OPEN, missing) + weekend + Sunday
    world = World(cursor=cursor, candles=[bar(cursor), bar(SUN_FIRST)], broker_history=[bar(cursor), bar(SUN_FIRST)])
    db = install_world(monkeypatch, md, world)
    runner = engine(world)
    out = await md.handle_backfill_wait(db, world.deployment, cursor=cursor, first_pending=SUN_FIRST, newest=SUN_FIRST,
                                        calendar_loader=AsyncMock(return_value=tradelocker_session()),
                                        fetch=broker_fetch(world), runner=runner)
    assert out['session'] == md.OPEN and runner.calls == [] and out['market_data_state'] == 'RECOVERING'
    with pytest.raises(ValueError, match='recovery_gap_open'):
        md.validate_crossing(deployment=world.deployment, rows=[bar(SUN_FIRST)], cursor=cursor, expected_cursor=cursor,
                             target=SUN_FIRST, calendar=tradelocker_session(), suppressed=True, now=world.clock.now())


@pytest.mark.parametrize('change,reason', [
    ({'account_policy_type': 'STANDARD'}, 'funded_policy'), ({'mode': 'PAPER'}, 'broker_mode'),
    ({'timeframe': 'M15'}, 'm5'),
])
def test_crossing_preconditions_are_rederived(change, reason):
    md = _md()
    world = World(cursor=FRI_LAST)
    for k, v in change.items():
        setattr(world.deployment, k, v)
    with pytest.raises(ValueError, match=reason):
        md.validate_crossing(deployment=world.deployment, rows=[bar(SUN_FIRST)], cursor=FRI_LAST, expected_cursor=FRI_LAST,
                             target=SUN_FIRST, calendar=tradelocker_session(), suppressed=True, now=world.clock.now())
    world = World(cursor=FRI_LAST)
    for kw, match in (({'suppressed': False}, 'suppressed'), ({'expected_cursor': FRI_LAST - M5}, 'evidence'),
                      ({'calendar': None}, 'evidence')):
        args = dict(deployment=world.deployment, rows=[bar(SUN_FIRST)], cursor=FRI_LAST, expected_cursor=FRI_LAST,
                    target=SUN_FIRST, calendar=tradelocker_session(), suppressed=True, now=world.clock.now())
        args.update(kw)
        with pytest.raises(ValueError, match=match):
            md.validate_crossing(**args)


# --------------------------------------------------------------------------- 12-13 freshness / historical suppression


def test_funded_freshness_rule():
    md = _md()
    c = utc('2026-11-30T10:00')
    close = c + M5
    assert md.funded_signal_block_reason(candle_open=c, timeframe='M5', now=close + timedelta(seconds=3)) is None
    assert md.funded_signal_block_reason(candle_open=c, timeframe='M5', now=close + timedelta(seconds=61)) == 'signal_too_old'
    assert md.funded_signal_block_reason(candle_open=c - M5, timeframe='M5', now=close + timedelta(seconds=3)) \
        == 'not_latest_closed_candle'
    # Never looser than the shared guard.
    assert md.funded_signal_block_reason(candle_open=c, timeframe='M5', now=close + timedelta(seconds=40),
                                         global_max_age=30) == 'signal_too_old'


# --------------------------------------------------------------------------- real runner (strategy_runner)


class _R:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalar_one(self):
        return self.value

    def scalars(self):
        return self

    def mappings(self):
        return self

    def all(self):
        return self.value


class _Nested:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class RunnerDB:
    def __init__(self, deployment, strategy, candles):
        self.deployment, self.strategy, self.candles = deployment, strategy, candles
        self.added, self.commits = [], 0

    async def execute(self, stmt, *_a, **_k):
        sql = str(stmt)
        if 'FROM live_market_candles' in sql:
            params = stmt.compile().params
            lo = params.get('candle_time_1')
            hi = params.get('candle_time_2')
            return _R([dict(c) for t, c in sorted(self.candles.items()) if t > lo and t <= hi])
        if 'FROM strategies' in sql:
            return _R(self.strategy)
        if 'FROM strategy_deployments' in sql:
            return _R(self.deployment)
        raise AssertionError(sql)

    def begin_nested(self):
        return _Nested()

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if getattr(obj, 'id', None) is None:
                obj.id = uuid.uuid4()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None

    async def refresh(self, *_a, **_k):
        return None


def runner_env(monkeypatch, world: World, *, position: int, frozen_now: datetime, native=None):
    from app.services.live import strategy_runner as runner

    class Strat:
        generated_through = []

        def __init__(self, df, **_kw):
            self.df = df

        def generate(self):
            Strat.generated_through.append((len(self.df), self.df['Date'].iloc[-1]))
            return self.df.assign(Position=position)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_now

    async def candles_for_runner(_db, _dep, limit, through_candle_time=None):
        rows = [c for t, c in sorted(world.candles.items(), reverse=True)
                if through_candle_time is None or t <= through_candle_time]
        return [dict(r) for r in rows[:limit]]

    strategy = SimpleNamespace(id=world.deployment.strategy_id, parameters={}, name='funded-test')
    orders = AsyncMock(return_value=None)
    preview = AsyncMock(side_effect=AssertionError('preview must not run for suppressed candles'))
    monkeypatch.setattr(runner, 'datetime', Frozen)
    monkeypatch.setattr(runner, 'try_deployment_xact_lock', AsyncMock(return_value=True))
    monkeypatch.setattr(runner, '_log', AsyncMock())
    monkeypatch.setattr(runner, '_validate_strategy_gate', lambda *a: None)
    monkeypatch.setattr(runner, 'resolve_strategy', lambda *a: (native or Strat, {}, 'funded-test'))
    monkeypatch.setattr(runner, 'resolve_live_strategy_profile', lambda *a: SimpleNamespace(required_history_bars=3))
    monkeypatch.setattr(runner, 'resolve_live_runtime_config', AsyncMock(return_value={}))
    monkeypatch.setattr(runner, 'runtime_contract_violations', lambda *a: [])
    monkeypatch.setattr(runner, 'select_registered_adapter', lambda **kw: None)
    monkeypatch.setattr(runner, 'adapter_required_for_instrument', lambda *a, **k: False)
    monkeypatch.setattr(runner, 'select_execution_mode', lambda **kw: SimpleNamespace(
        native_selected=False, adapter_selected=False, mode='FULL_HISTORY', reason='test', incremental=False,
        hold_code=None))
    monkeypatch.setattr(runner, 'get_deployment_candle_history_status', AsyncMock(return_value={'ready': True}))
    monkeypatch.setattr(runner, 'load_live_candles_for_runner', candles_for_runner)
    monkeypatch.setattr(runner, '_find_duplicate_engine_signal', AsyncMock(return_value=None))
    monkeypatch.setattr(runner, 'execute_signal', orders)
    monkeypatch.setattr(runner, 'build_live_order_preview', preview)
    for flag in ('live_incremental_adapter_enabled', 'live_v64_hybrid_enabled', 'live_strategy_cprofile_enabled'):
        monkeypatch.setattr(runner.settings, flag, False)
    monkeypatch.setattr(runner.settings, 'live_runner_max_order_age_after_close_seconds', 60)
    db = RunnerDB(world.deployment, strategy, world.candles)
    return runner, db, orders, Strat


@pytest.mark.asyncio
@pytest.mark.parametrize('position', [1, -1, 0])
async def test_real_runner_crosses_verified_closure_with_orders_suppressed(monkeypatch, position):
    md = _md()
    history = [bar(FRI_LAST - M5 * 2), bar(FRI_LAST - M5), bar(FRI_LAST), bar(SUN_FIRST)]
    world = World(cursor=FRI_LAST, candles=history)
    runner, db, orders, Strat = runner_env(monkeypatch, world, position=position,
                                           frozen_now=SUN_FIRST + timedelta(minutes=5, seconds=3))
    out = await runner.run_strategy_for_deployment.__wrapped__(
        db, world.deployment.id, execute=True, refresh_broker_candles=False, candle_time=SUN_FIRST,
        suppress_broker_order_for_catchup=True,
        funded_session_crossing={'calendar': tradelocker_session(), 'expected_cursor': FRI_LAST})
    assert out['success'] is True
    assert world.deployment.last_processed_candle_time == SUN_FIRST
    orders.assert_not_called()
    # Strategy state rebuilt from PostgreSQL history across the gap (no fabricated bars).
    assert Strat.generated_through[-1] == (3, SUN_FIRST)
    if position:
        signal = next(o for o in db.added if type(o).__name__ == 'LiveSignal')
        assert signal.status == 'ACCEPTED' and signal.raw_payload['broker_orders_suppressed'] is True
    md._reset_process_state_for_tests()


@pytest.mark.asyncio
async def test_real_runner_rejects_gap_without_crossing_or_with_wrong_evidence(monkeypatch):
    world = World(cursor=FRI_LAST, candles=[bar(FRI_LAST - M5), bar(FRI_LAST), bar(SUN_FIRST)])
    runner, db, orders, _ = runner_env(monkeypatch, world, position=1, frozen_now=SUN_FIRST + timedelta(minutes=5, seconds=3))
    out = await runner.run_strategy_for_deployment.__wrapped__(
        db, world.deployment.id, execute=True, refresh_broker_candles=False, candle_time=SUN_FIRST,
        suppress_broker_order_for_catchup=True)
    assert out['final_action'] == 'HOLD_CANDLE_GAP'
    for crossing in ({'calendar': None, 'expected_cursor': FRI_LAST},
                     {'calendar': tradelocker_session(), 'expected_cursor': FRI_LAST - M5}):
        out = await runner.run_strategy_for_deployment.__wrapped__(
            db, world.deployment.id, execute=True, refresh_broker_candles=False, candle_time=SUN_FIRST,
            suppress_broker_order_for_catchup=True, funded_session_crossing=crossing)
        assert out['final_action'] == 'HOLD_FUNDED_CROSSING_REJECTED'
    out = await runner.run_strategy_for_deployment.__wrapped__(  # unsuppressed crossing is refused
        db, world.deployment.id, execute=True, refresh_broker_candles=False, candle_time=SUN_FIRST,
        funded_session_crossing={'calendar': tradelocker_session(), 'expected_cursor': FRI_LAST})
    assert out['final_action'] == 'HOLD_FUNDED_CROSSING_REJECTED'
    world.deployment.account_policy_type = 'STANDARD'  # STANDARD can never use the funded crossing
    out = await runner.run_strategy_for_deployment.__wrapped__(
        db, world.deployment.id, execute=True, refresh_broker_candles=False, candle_time=SUN_FIRST,
        suppress_broker_order_for_catchup=True,
        funded_session_crossing={'calendar': tradelocker_session(), 'expected_cursor': FRI_LAST})
    assert out['final_action'] == 'HOLD_FUNDED_CROSSING_REJECTED'
    assert world.deployment.last_processed_candle_time == FRI_LAST
    orders.assert_not_called()


@pytest.mark.asyncio
async def test_real_runner_next_fresh_candle_trades_exactly_once(monkeypatch):
    nxt = SUN_FIRST + M5
    world = World(cursor=SUN_FIRST, candles=[bar(FRI_LAST - M5), bar(FRI_LAST), bar(SUN_FIRST), bar(nxt)])
    runner, db, orders, _ = runner_env(monkeypatch, world, position=1, frozen_now=nxt + timedelta(minutes=5, seconds=3))
    first = await runner.run_strategy_for_deployment.__wrapped__(
        db, world.deployment.id, execute=True, refresh_broker_candles=False, candle_time=nxt)
    assert first['success'] and orders.await_count == 1
    again = await runner.run_strategy_for_deployment.__wrapped__(  # redelivery / restart replay
        db, world.deployment.id, execute=True, refresh_broker_candles=False, candle_time=nxt)
    assert again['final_action'] == 'CANDLE_ALREADY_PROCESSED' and orders.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('policy,age,expect_order', [
    ('FUNDED', 45, True), ('FUNDED', 61, False), ('STANDARD', 45, True), ('STANDARD', 61, False),
])
async def test_real_runner_freshness_funded_vs_standard(monkeypatch, policy, age, expect_order):
    nxt = SUN_FIRST + M5
    world = World(cursor=SUN_FIRST, candles=[bar(FRI_LAST), bar(SUN_FIRST), bar(nxt)], policy=policy)
    runner, db, orders, _ = runner_env(monkeypatch, world, position=1, frozen_now=nxt + M5 + timedelta(seconds=age))
    out = await runner.run_strategy_for_deployment.__wrapped__(
        db, world.deployment.id, execute=True, refresh_broker_candles=False, candle_time=nxt)
    assert out['success'] and (orders.await_count == 1) is expect_order
    assert world.deployment.last_processed_candle_time == nxt


@pytest.mark.asyncio
async def test_real_runner_funded_blocks_not_latest_candle_but_standard_unchanged(monkeypatch):
    # Global guard permits 290s here; FUNDED additionally requires the LATEST closed candle.
    nxt = SUN_FIRST + M5
    for policy, expect in (('FUNDED', 0), ('STANDARD', 1)):
        world = World(cursor=SUN_FIRST, candles=[bar(FRI_LAST), bar(SUN_FIRST), bar(nxt)], policy=policy)
        runner, db, orders, _ = runner_env(monkeypatch, world, position=1,
                                           frozen_now=nxt + M5 * 2 + timedelta(seconds=10))
        monkeypatch.setattr(runner.settings, 'live_runner_max_order_age_after_close_seconds', 600)
        out = await runner.run_strategy_for_deployment.__wrapped__(
            db, world.deployment.id, execute=True, refresh_broker_candles=False, candle_time=nxt)
        assert out['success'] and orders.await_count == expect, policy


# --------------------------------------------------------------------------- 10-11 checkpoint restore / rebuild


class NativeStrategy:
    LIVE_INCREMENTAL_NATIVE = True
    LIVE_INCREMENTAL_STATE_SCHEMA_VERSION = 2

    def __init__(self, df, **_kw):
        self.state = {}

    def restore(self, state, _meta):
        self.state = dict(state)

    def snapshot(self):
        return dict(self.state)


@pytest.mark.asyncio
@pytest.mark.parametrize('mutate,restored', [
    (lambda s: None, True),
    (lambda s: s.update(state_schema_version=1), False),                   # schema version changed
    (lambda s: s.update(state_sha256='0' * 64), False),                     # checksum / tampering
    (lambda s: s.update(candle_open=FRI_LAST - M5), False),                 # cursor mismatch
    (lambda s: s['last_candle'].update(Close=1.0), False),                  # revised broker OHLCV
])
async def test_native_checkpoint_restore_valid_and_invalid(monkeypatch, mutate, restored):
    import json
    from hashlib import sha256
    from app.services.live import native_checkpoint_store as store
    from app.services.live.retained_strategy_state import retained_states

    state = {'ema': 2649.7, 'bars': 80000}
    canonical = json.dumps(state, sort_keys=True, separators=(',', ':'))
    prior = bar(FRI_LAST)
    saved = {'candle_open': FRI_LAST, 'candle_count': 80000, 'state_schema_version': 2,
             'last_candle': {'Date': FRI_LAST.isoformat(), 'Open': float(prior['open']), 'High': float(prior['high']),
                             'Low': float(prior['low']), 'Close': float(prior['close']), 'Volume': float(prior['volume'])},
             'state_json': state, 'state_sha256': sha256(canonical.encode()).hexdigest()}
    mutate(saved)

    class CheckpointDB:
        def begin_nested(self):
            return _Nested()

        async def execute(self, *_a, **_k):
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: saved))

    dep = str(uuid.uuid4())
    ok = await store.restore_native_checkpoint(CheckpointDB(), deployment_id=dep, fingerprint='fp', source_sha='sha',
                                               last_processed=FRI_LAST, strategy_class=NativeStrategy, params={},
                                               prior_candle=prior, fields={}, observed_capital='100000')
    assert ok is restored
    assert (dep in retained_states._entries) is restored
    retained_states.invalidate(dep, 'test')


@pytest.mark.parametrize('tolerant,accepted', [(False, False), (True, True)])
def test_extended_gap_rebuilds_unless_strategy_declares_gap_tolerance(tolerant, accepted):
    from app.services.live.retained_strategy_state import RetainedEntry, candle_fingerprint, retained_states

    dep = str(uuid.uuid4())
    strategy = SimpleNamespace(LIVE_INCREMENTAL_GAP_TOLERANT=tolerant)
    retained_states._entries[dep] = RetainedEntry('fp', FRI_LAST, strategy, 80000, candle_fingerprint(bar(FRI_LAST)),
                                                  {}, bar(FRI_LAST))
    entry = retained_states.get_for_next_candle(dep, fingerprint='fp', last_processed=FRI_LAST,
                                                next_candle_time=SUN_FIRST, timeframe_seconds=300,
                                                previous_candle=bar(FRI_LAST))
    assert (entry is not None) is accepted
    assert (dep in retained_states._entries) is accepted  # invalidated -> cold rebuild from PostgreSQL history
    retained_states.invalidate(dep, 'test')


# --------------------------------------------------------------------------- real scheduler (auto_runner_service)


class SchedulerDB(FakeDB):
    """Answers the scheduler's statements from the World (the PostgreSQL stand-in)."""

    async def execute(self, stmt, *_a, **_k):
        sql = str(stmt)
        w = self.world
        if 'min(live_market_candles.candle_time)' in sql:
            p = stmt.compile().params
            lo, hi = p.get('candle_time_1'), p.get('candle_time_2')
            vals = [t for t in w.candles if t > lo and (hi is None or t <= hi)]
            return _R(min(vals) if vals else None)
        if 'FROM broker_accounts' in sql:
            return _R(w.broker)
        if 'FROM strategy_deployments' in sql:
            return _R(w.deployment)
        raise AssertionError(sql)


def install_scheduler(monkeypatch, world: World, runner):
    from app.services.live import auto_runner_service as ars
    from app.services.live import strategy_runner as sr

    md = _md()
    install_world(monkeypatch, md, world)

    async def latest(_db, _id, limit=1):
        return [dict(world.candles[t]) for t in sorted(world.candles, reverse=True)[:limit]]

    monkeypatch.setattr(ars, 'utc_now', world.clock.now)
    monkeypatch.setattr(ars, 'get_latest_closed_candles', latest)
    monkeypatch.setattr(ars, 'check_platform_mode_allowed', AsyncMock(return_value=SimpleNamespace(allowed=True)))
    monkeypatch.setattr(ars, 'collector_owns_broker_ingestion', lambda *a: True)
    monkeypatch.setattr(ars, 'refresh_deployment_candles', AsyncMock(side_effect=AssertionError('no inline broker refresh')))
    monkeypatch.setattr(ars, 'run_strategy_for_deployment', runner)
    monkeypatch.setattr(sr, 'run_strategy_for_deployment', runner)
    monkeypatch.setattr(ars.settings, 'live_tradelocker_candle_worker_enabled', True)
    monkeypatch.setattr(ars.settings, 'live_runner_demo_observed_gap_resume_enabled', False)
    for key in list(ars._TRADELOCKER_NO_CANDLE_IDLE):
        ars._TRADELOCKER_NO_CANDLE_IDLE.pop(key, None)
    return ars, md, SchedulerDB(world)


@pytest.mark.asyncio
async def test_friday_close_to_next_session_end_to_end(monkeypatch):
    """Friday close -> closed -> no repeated missing-candle requests -> Sunday opens ->
    bounded recovery -> state restored -> next fresh candle processed once, same deployment."""
    calendar = tradelocker_session()
    world = World(cursor=FRI_LAST - M5, candles=[bar(FRI_LAST - M5 * 2), bar(FRI_LAST - M5)],
                  clock=Clock(FRI_LAST + timedelta(minutes=5, seconds=1)))
    nxt = SUN_FIRST + M5
    orders: list = []
    runner = engine(world, signals={FRI_LAST: 'BUY', SUN_FIRST: 'BUY', nxt: 'BUY'}, orders=orders)
    ars, md, db = install_scheduler(monkeypatch, world, runner)
    loader = AsyncMock(return_value=calendar)
    monkeypatch.setattr(md, 'broker_calendar', loader)
    fetch = broker_fetch(world)
    monkeypatch.setattr('app.services.live.broker_candle_service.refresh_deployment_candles', fetch)
    md_sched_ticks = []

    def publish(slot):  # the dedicated collector stores broker candles shortly after close
        if md.classify_interval(calendar, slot, slot + M5) == md.OPEN:
            world.candles.setdefault(slot, bar(slot))
            world.broker_history.setdefault(slot, bar(slot))

    t, end = FRI_LAST, nxt + M5 + timedelta(seconds=40)
    while t <= end:
        publish(t)
        for offset in (2, 4, 9, 20, 45, 120, 280):
            world.clock.at = t + M5 + timedelta(seconds=offset)
            if world.clock.at > end:
                break
            out = await ars.run_deployment_if_due(db, world.deployment.id, claimed=True)
            md_sched_ticks.append((world.clock.at, out.get('reason'), out.get('market_data_state')))
        t += M5

    dep = world.deployment
    assert dep.status == 'RUNNING' and dep.auto_runner_enabled  # no manual restart, same deployment
    assert dep.last_processed_candle_time == nxt
    # Friday's last candle was fresh -> traded; the post-weekend crossing is suppressed;
    # the next fresh closed candle trades exactly once.
    assert orders == [FRI_LAST, nxt]
    crossing = [c for c in runner.calls if c['crossing']]
    assert crossing == [{'candle': SUN_FIRST, 'suppressed': True, 'crossing': True}]
    assert [c['candle'] for c in runner.calls if not c['crossing']] == [FRI_LAST, nxt]
    # Closed weekend: no history/backfill requests at all, one calendar read at reopen.
    assert world.fetches == [] and loader.await_count == 1
    assert len(world.events(md.EVENT_GAP_RECOVERED)) == 1
    assert dep.runner_last_error is None


@pytest.mark.asyncio
async def test_scheduler_open_gap_backfills_then_processes_chronologically(monkeypatch):
    cursor = utc('2026-11-25T15:00')
    missing, b, c = cursor + M5, cursor + M5 * 2, cursor + M5 * 3
    world = World(cursor=cursor, candles=[bar(cursor), bar(b), bar(c)],
                  broker_history=[bar(cursor), bar(missing), bar(b), bar(c)],
                  clock=Clock(c + M5 + timedelta(seconds=3)))
    orders: list = []
    runner = engine(world, signals={missing: 'BUY', b: 'SELL', c: 'BUY'}, orders=orders)
    ars, md, db = install_scheduler(monkeypatch, world, runner)
    monkeypatch.setattr(md, 'broker_calendar', AsyncMock(return_value=tradelocker_session()))
    monkeypatch.setattr('app.services.live.broker_candle_service.refresh_deployment_candles', broker_fetch(world))
    results = []
    for _ in range(6):
        results.append(await ars.run_deployment_if_due(db, world.deployment.id, claimed=True))
        world.clock.at += timedelta(seconds=2)
    assert results[0]['market_data_state'] == 'RECOVERED' and len(world.fetches) == 1
    assert [x['candle'] for x in runner.calls] == [missing, b, c]  # chronological
    assert [x['suppressed'] for x in runner.calls] == [True, True, False]  # historical: no orders
    assert orders == [c]  # only the latest fresh closed candle may trade
    assert world.deployment.last_processed_candle_time == c


@pytest.mark.asyncio
async def test_standard_deployment_never_enters_funded_recovery(monkeypatch):
    world = World(cursor=FRI_LAST, candles=[bar(FRI_LAST), bar(SUN_FIRST)], policy='STANDARD')
    runner = engine(world)
    ars, md, db = install_scheduler(monkeypatch, world, runner)
    handler = AsyncMock(side_effect=AssertionError('STANDARD must not use funded recovery'))
    monkeypatch.setattr(md, 'handle_backfill_wait', handler)
    out = await ars.run_deployment_if_due(db, world.deployment.id, claimed=True)
    assert out['reason'] == 'CANDLE_BACKFILL_WAIT'  # unchanged STANDARD fail-closed wait
    assert runner.calls == [] and world.deployment.last_processed_candle_time == FRI_LAST
    handler.assert_not_called()


@pytest.mark.asyncio
async def test_multiple_deployments_keep_independent_cursors_and_budgets(monkeypatch):
    md = _md()
    a = World(cursor=FRI_LAST, candles=[bar(FRI_LAST), bar(SUN_FIRST)])
    cursor_b = utc('2026-11-25T15:00')
    b = World(cursor=cursor_b, candles=[bar(cursor_b), bar(cursor_b + M5 * 2)], clock=a.clock)
    b.logs = a.logs  # one shared live_trade_logs table
    db_a = install_world(monkeypatch, md, a)
    loader = AsyncMock(return_value=tradelocker_session())
    runner_a = engine(a)
    out_a = await md.handle_backfill_wait(db_a, a.deployment, cursor=FRI_LAST, first_pending=SUN_FIRST, newest=SUN_FIRST,
                                          calendar_loader=loader, runner=runner_a)
    db_b = install_world(monkeypatch, md, b)
    out_b = await md.handle_backfill_wait(db_b, b.deployment, cursor=cursor_b, first_pending=cursor_b + M5 * 2,
                                          newest=cursor_b + M5 * 2, calendar_loader=loader,
                                          fetch=broker_fetch(b, raise_exc=ConnectionError()))
    assert out_a['market_data_state'] == 'RECOVERED' and a.deployment.last_processed_candle_time == SUN_FIRST
    assert out_b['market_data_state'] == 'RECOVERING' and b.deployment.last_processed_candle_time == cursor_b
    attempts = [r for r in a.logs if r.event_type == md.EVENT_ATTEMPT]
    assert {r.deployment_id for r in attempts} == {b.deployment.id}


# --------------------------------------------------------------------------- 14-17 restart / Redis


@pytest.mark.asyncio
async def test_restart_does_not_reset_durable_backfill_budget(monkeypatch):
    md = _md()
    cursor, after = utc('2026-11-25T15:00'), utc('2026-11-25T15:10')
    world = World(cursor=cursor, candles=[bar(cursor), bar(after)], clock=Clock(utc('2026-11-25T15:15:04')))
    kw = dict(cursor=cursor, first_pending=after, newest=after,
              calendar_loader=AsyncMock(return_value=tradelocker_session()))
    for _ in range(2):
        db = install_world(monkeypatch, md, world)
        await md.handle_backfill_wait(db, world.deployment, fetch=broker_fetch(world, raise_exc=OSError()), **kw)
        md._reset_process_state_for_tests()  # worker/API process restart, Redis flushed: nothing in memory survives
        world.clock.at += timedelta(minutes=30)
    db = install_world(monkeypatch, md, world)
    await md.handle_backfill_wait(db, world.deployment, fetch=broker_fetch(world, raise_exc=OSError()), **kw)
    md._reset_process_state_for_tests()
    world.clock.at += timedelta(hours=2)
    db = install_world(monkeypatch, md, world)
    out = await md.handle_backfill_wait(db, world.deployment, fetch=broker_fetch(world, raise_exc=OSError()), **kw)
    assert len(world.fetches) == 3 and out['market_data_state'] == 'UNAVAILABLE'


@pytest.mark.asyncio
async def test_redis_consumer_redelivery_is_acked_without_rerun(monkeypatch):
    from app.services.live import live_strategy_worker as lsw
    from app.services.live.live_event_bus import StreamMessage

    cursor = SUN_FIRST + M5
    row = SimpleNamespace(status='RUNNING', auto_runner_enabled=True, last_processed_candle_time=cursor)

    class Session:
        async def __aenter__(self):
            return SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: row)),
                                   commit=AsyncMock())

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(lsw, 'async_session', lambda: Session())
    monkeypatch.setattr(lsw, 'run_strategy_for_candle', AsyncMock(side_effect=AssertionError('must not rerun')))
    worker = lsw.LiveStrategyWorker.__new__(lsw.LiveStrategyWorker)
    worker._semaphore = asyncio.Semaphore(1)
    worker._processed = worker._failed = 0
    worker._last_error = worker._last_event_at = worker._last_completed_at = None
    worker.trace = SimpleNamespace(mark=AsyncMock(), annotate=AsyncMock(), persist=AsyncMock())
    worker.bus = SimpleNamespace(ack=AsyncMock(return_value=1), publish_status=AsyncMock())
    for candle in (cursor, cursor - M5):  # duplicate delivery and an OLD event after a newer cursor
        msg = StreamMessage('1-0', {'deployment_id': str(uuid.uuid4()), 'candle_open_time': candle.isoformat(),
                                    'trace_id': 't'})
        await worker._process_message_locked(msg)
    assert worker.bus.ack.await_count == 2
    assert row.last_processed_candle_time == cursor  # old event never rewinds the cursor


@pytest.mark.asyncio
async def test_lost_redis_events_recovered_from_postgres_in_order(monkeypatch):
    from app.services.live import strategy_runner as sr

    cursor = SUN_FIRST
    state = {'cursor': cursor}
    calls = []

    async def run(_db, _id, execute=True, *, candle_time=None, suppress_broker_order_for_catchup=False, **_kw):
        calls.append((candle_time, suppress_broker_order_for_catchup))
        state['cursor'] = candle_time
        return {'success': True, 'final_action': 'HOLD_IGNORED'}

    class DB:
        async def execute(self, *_a, **_k):
            return SimpleNamespace(one_or_none=lambda: SimpleNamespace(last_processed_candle_time=state['cursor'],
                                                                     timeframe='M5'))

    monkeypatch.setattr(sr, 'run_strategy_for_deployment', run)
    latest = cursor + M5 * 4  # three events were lost while Redis was down
    out = await sr.run_strategy_for_candle(DB(), uuid.uuid4(), latest, 'trace')
    assert out['success'] and [c[0] for c in calls] == [cursor + M5 * i for i in range(1, 5)]
    assert [c[1] for c in calls] == [True, True, True, False]  # only the event's own candle may trade


# --------------------------------------------------------------------------- collector (live_tradelocker_candle_worker)


async def _simulate_collector_weekend(monkeypatch, *, funded: bool):
    from app.services.live import live_tradelocker_candle_worker as w
    from app.services.live.runner_scheduler import latest_expected_closed_candle_open

    md = _md()
    calendar = tradelocker_session()
    clock = Clock(FRI_LAST + M5 + timedelta(seconds=2))
    dep = uuid.uuid4()
    polls, events = [], []

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at

    async def poll_one(_dep, _now):
        now = clock.at
        opened = latest_expected_closed_candle_open(now, 'M5')
        identity = {'timeframe': 'M5', 'broker_account_id': str(uuid.uuid4()), 'symbol': 'XAUUSD'}
        if now < opened + M5 + timedelta(seconds=2):
            return {'skip': 'grace', 'open': opened.isoformat(),
                    'retry_at': (opened + M5 + timedelta(seconds=2)).isoformat(), **identity}
        polls.append(now)
        is_open = md.classify_interval(calendar, opened, opened + M5) == md.OPEN
        return {'ready': is_open, 'open': opened.isoformat(), **identity}

    async def record(deployment_id, kind, meta, **_kw):
        events.append(kind)

    monkeypatch.setattr(w, 'datetime', Frozen)
    monkeypatch.setattr(w, 'time', SimpleNamespace(monotonic=clock.mono, perf_counter=lambda: 0.0))
    monkeypatch.setattr(w, '_poll_one', poll_one)
    monkeypatch.setattr(w, '_broker_calendar', AsyncMock(return_value=calendar))
    monkeypatch.setattr(md, 'record_session_event', record)
    state = w.PollState()
    if funded:
        state.funded = {dep}
    stats: dict = {}
    sem = asyncio.Semaphore(1)
    end = SUN_FIRST + M5 + timedelta(seconds=30)
    while clock.at < end:
        await w._handle_deployment(dep, state, stats, sem, gap=False, poll=True)
        clock.at = clock.epoch + timedelta(seconds=state.next_attempt[dep] - 1000.0)
    closed = [p for p in polls if FRI_LAST + M5 * 2 <= p < SUN_FIRST]
    resumed = any(p >= SUN_FIRST + M5 for p in polls)
    return closed, resumed, events


@pytest.mark.asyncio
async def test_collector_closed_weekend_funded_revalidates_hourly(monkeypatch):
    closed, resumed, events = await _simulate_collector_weekend(monkeypatch, funded=True)
    # ~49h closure: a handful of fast retries, then one revalidation poll per hour.
    assert len(closed) <= 56 and resumed
    assert events == ['FUNDED_MD_SESSION_CLOSED', 'FUNDED_MD_SESSION_RESUMED']


@pytest.mark.asyncio
async def test_collector_standard_behaviour_unchanged(monkeypatch):
    closed, resumed, events = await _simulate_collector_weekend(monkeypatch, funded=False)
    # STANDARD keeps the original 15-minute revalidation cadence and writes no funded events.
    assert 190 <= len(closed) <= 205 and resumed and events == []


@pytest.mark.asyncio
async def test_collector_skips_gap_repair_for_funded_only(monkeypatch):
    from app.services.live import live_tradelocker_candle_worker as w

    state = w.PollState()
    dep = uuid.uuid4()
    state.funded = {dep}
    assert await w._repair_pending_gap(dep, state) == {'status': 'funded_recovery_owned'}


# --------------------------------------------------------------------------- isolation / migration statics


def test_standard_isolation_static_contract():
    sched = (LIVE / 'auto_runner_service.py').read_text(encoding='utf-8')
    hook = sched.index("funded_md.handle_backfill_wait")
    guard = sched.rfind("== 'FUNDED'", 0, hook)
    assert 0 < hook - guard < 600  # the funded hook sits behind an explicit FUNDED check
    runner = (LIVE / 'strategy_runner.py').read_text(encoding='utf-8')
    assert 'funded_session_crossing: dict[str, Any] | None = None' in runner
    assert runner.count("== 'FUNDED'") >= 1
    # Standard backtest/reseed/stream paths untouched by Phase 3.
    for name in ('verified_recovery.py', 'gap_reseed_queue.py', 'live_strategy_worker.py', 'live_event_bus.py',
                 'native_checkpoint_store.py', 'retained_strategy_state.py', 'live_market_worker.py',
                 'candle_catchup.py', 'broker_session_gap.py', 'runner_cache.py', 'live_legacy_runner_worker.py'):
        assert 'funded_market_recovery' not in (LIVE / name).read_text(encoding='utf-8'), name


def test_no_new_migration_and_single_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(API_ROOT / 'alembic.ini')))
    # Phase 3 added no revision: the next one (Phase 4) still sits directly on the Phase 1C head.
    assert len(script.get_heads()) == 1
    assert script.get_revision('20270103_funded_account_protection').down_revision == '20270102_funded_risk_reservations'


# --------------------------------------------------------------------------- PostgreSQL (disposable DB only)


@requires_pg
@pytest.mark.asyncio
async def test_pg_durable_claim_is_serialized_and_counted():
    from sqlalchemy import MetaData, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.db.base import Base

    md = _md()
    schema = f'funded3_{uuid.uuid4().hex[:10]}'
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine_ = create_async_engine(DB_URL, connect_args={'server_settings': {'search_path': schema}})
    try:
        meta = MetaData()
        for name in ('users', 'strategy_deployments', 'live_trade_logs', 'live_market_candles'):
            copy = Base.metadata.tables[name].to_metadata(meta)
            for fk in list(copy.foreign_key_constraints):
                # target_fullname: never resolve FKs to tables this subset does not create
                if fk.elements[0].target_fullname.split('.')[0] not in ('users', 'strategy_deployments'):
                    copy.constraints.discard(fk)
                    for elem in list(fk.elements):
                        copy.foreign_keys.discard(elem)
                        elem.parent.foreign_keys.discard(elem)
        async with engine_.begin() as conn:
            await conn.run_sync(meta.create_all)
        Session = async_sessionmaker(engine_, expire_on_commit=False)
        from app.db.models import StrategyDeployment, User
        owner, dep_id = uuid.uuid4(), uuid.uuid4()
        async with Session() as db:
            db.add(User(id=owner, email=f'p3{owner.hex[:6]}@t.io'))
            await db.flush()
            db.add(StrategyDeployment(id=dep_id, user_id=owner, strategy_id='s', name='d', instrument='XAUUSD',
                                      timeframe='M5', account_policy_type='FUNDED'))
            await db.commit()
        dep = SimpleNamespace(id=dep_id, user_id=owner)
        now = datetime.now(timezone.utc)

        async def claim():
            async with Session() as db:
                return await md.claim_backfill_attempt(db, dep, 'k', now=now, detail={})

        outcomes = await asyncio.gather(*(claim() for _ in range(6)))
        assert [o[0] for o in outcomes].count('CLAIMED') == 1  # serialized + backoff: one claim wins
        async with Session() as db:
            ledger = await md.load_gap_ledger(db, dep_id, 'k')
        assert ledger.attempts == 1
        assert await md.funded_deployment_ids([dep_id, uuid.uuid4()], session_factory=Session) == {dep_id}
        await md.record_session_event(dep_id, md.EVENT_SESSION_CLOSED, {'resume_poll_at': now.isoformat()},
                                      session_factory=Session)
        async with Session() as db:
            kinds = (await db.execute(text('SELECT event_type FROM live_trade_logs'))).scalars().all()
        assert sorted(kinds) == sorted([md.EVENT_ATTEMPT, md.EVENT_SESSION_CLOSED])
    finally:
        await engine_.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()

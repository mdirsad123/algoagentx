"""Regression: FUNDED auto-runner stuck after the TradeLocker XAUUSD daily break.

Incident (deployment 5589b40d…, 2026-12-10): cursor 21:55 UTC, broker daily break
22:00-23:00 UTC, first real candle 23:00. ``handle_backfill_wait`` rolled back its
AsyncSession (which expires every ORM row) and then handed the expired BrokerAccount
to ``broker_calendar``, whose synchronous ``broker.id`` read raised sqlalchemy
MissingGreenlet. The scheduler caught it as AUTO_RUNNER_ERROR_RETRY every ~10s for
hours: no calendar verdict, no bounded backfill, cursor frozen.

Earlier Phase 3 tests injected ``calendar_loader`` and so never touched the real
loader with an ORM-like broker. These tests do, with real ``broker_calendar`` /
``classify_missing_slots`` code and a fake TradeLocker metadata API.
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import MissingGreenlet

from tests.test_funded_market_recovery_phase3 import (
    M5, Clock, FakeTradeLocker, World, bar, broker_fetch, engine, install_scheduler, tradelocker_session, utc,
)

CURSOR = utc('2026-12-10T21:55')      # Thu 16:55 New York: last bar before the daily break
FIRST_REAL = utc('2026-12-10T23:00')  # Thu 18:00 New York: first bar after the break


class ExpiringBroker:
    """Mimics a mapped BrokerAccount: after Session.rollback() any attribute read is lazy IO."""

    def __init__(self, src):
        object.__setattr__(self, '_data', dict(vars(src)))
        object.__setattr__(self, '_expired', False)

    def __getattr__(self, name):
        if object.__getattribute__(self, '_expired'):
            raise MissingGreenlet("greenlet_spawn has not been called; can't call await_only() here.")
        try:
            return object.__getattribute__(self, '_data')[name]
        except KeyError:
            raise AttributeError(name) from None

    def expire(self):
        object.__setattr__(self, '_expired', True)

    def load(self):
        object.__setattr__(self, '_expired', False)
        return self


def incident(monkeypatch, *, candles, clock_at, adapter=None, adapter_error=None, signals=None):
    world = World(cursor=CURSOR, candles=[bar(CURSOR - M5), bar(CURSOR), *[bar(t) for t in candles]],
                  broker_history=[bar(CURSOR - M5), bar(CURSOR), *[bar(t) for t in candles]],
                  clock=Clock(clock_at))
    world.broker = ExpiringBroker(world.broker)
    orders: list = []
    runner = engine(world, signals=signals or {}, orders=orders)
    ars, md, db = install_scheduler(monkeypatch, world, runner)

    async def rollback():  # real AsyncSession.rollback() expires every loaded instance
        world.broker.expire()

    async def load_broker(_db, _dep):  # a fresh SELECT reloads the row
        return world.broker.load()

    plain_execute = db.execute

    async def execute(stmt, *a, **k):
        if 'FROM broker_accounts' in str(stmt):
            world.broker.load()
        return await plain_execute(stmt, *a, **k)

    db.rollback = rollback
    db.execute = execute
    monkeypatch.setattr(md, '_load_broker', load_broker)
    adapter = adapter or FakeTradeLocker()

    def get_adapter(broker, _db=None):
        _ = broker.id, broker.broker_provider  # the real adapter copies credentials here
        if adapter_error is not None:
            raise adapter_error
        return adapter

    monkeypatch.setattr('app.services.brokers.factory.get_broker_adapter', get_adapter)
    fetch = broker_fetch(world)
    monkeypatch.setattr('app.services.live.broker_candle_service.refresh_deployment_candles', fetch)
    return world, ars, md, db, runner, orders, adapter


async def tick(ars, world, db, n=1, step_s=2):
    out = []
    for _ in range(n):
        out.append(await ars.run_deployment_if_due(db, world.deployment.id, claimed=True))
        world.clock.at += timedelta(seconds=step_s)
    return out


def no_scheduler_errors(world):
    assert [r.message for r in world.events('AUTO_RUNNER_ERROR_RETRY')] == []
    assert 'greenlet' not in str(world.deployment.runner_last_error or '')


@pytest.mark.asyncio
async def test_daily_break_closed_session_crosses_on_first_real_candle(monkeypatch):
    """Break 22:00-23:00 verified CLOSED -> cursor 21:55 -> 23:00 once (no fabricated bars)."""
    world, ars, md, db, runner, orders, api = incident(
        monkeypatch, candles=[FIRST_REAL], clock_at=FIRST_REAL + M5 + timedelta(seconds=4),
        signals={FIRST_REAL: 'BUY'})
    out = (await tick(ars, world, db))[0]
    no_scheduler_errors(world)
    assert out['reason'] == 'FUNDED_SESSION_GAP_RECOVERED' and out['session'] == md.CLOSED
    assert world.deployment.last_processed_candle_time == FIRST_REAL
    assert runner.calls == [{'candle': FIRST_REAL, 'suppressed': True, 'crossing': True}]
    assert orders == []  # crossing evaluation never places a broker order
    assert world.fetches == []  # a CLOSED interval is never backfilled
    assert not any(t for t in world.candles if CURSOR < t < FIRST_REAL)  # nothing fabricated
    assert [c[1] for c in api.calls][1:] == ['/trade/instruments/4711', '/trade/sessions/333']
    assert len(world.events(md.EVENT_GAP_RECOVERED)) == 1


@pytest.mark.asyncio
async def test_incident_replay_backlog_then_normal_m5_resumes(monkeypatch):
    """Late recovery: candles 23:00..23:10 stored -> cross, catch up suppressed, trade only the latest."""
    c1, c2, c3 = FIRST_REAL, FIRST_REAL + M5, FIRST_REAL + M5 * 2
    world, ars, md, db, runner, orders, _ = incident(
        monkeypatch, candles=[c1, c2, c3], clock_at=c3 + M5 + timedelta(seconds=4),
        signals={c1: 'BUY', c2: 'BUY', c3: 'BUY', c3 + M5: 'BUY'})
    await tick(ars, world, db, n=6)
    no_scheduler_errors(world)
    assert [c['candle'] for c in runner.calls] == [c1, c2, c3]  # chronological, each exactly once
    assert [c['suppressed'] for c in runner.calls] == [True, True, False]
    assert orders == [c3]
    assert world.deployment.last_processed_candle_time == c3
    # Next real M5 bar: normal scheduling, no recovery state left behind.
    c4 = c3 + M5
    world.candles[c4] = bar(c4)
    world.clock.at = c4 + M5 + timedelta(seconds=4)
    await tick(ars, world, db, n=2)
    assert world.deployment.last_processed_candle_time == c4 and orders == [c3, c4]
    no_scheduler_errors(world)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['calendar_http_error', 'adapter_build_error'])
async def test_unknown_calendar_never_crosses_and_backfill_stays_bounded(monkeypatch, failure):
    kw = ({'adapter': FakeTradeLocker(fail_with='HTTP 503 upstream')} if failure == 'calendar_http_error'
          else {'adapter_error': ValueError('TradeLocker provider is disabled or not registered')})
    world, ars, md, db, runner, orders, _ = incident(
        monkeypatch, candles=[FIRST_REAL], clock_at=FIRST_REAL + M5 + timedelta(seconds=4), **kw)
    results = []
    for _ in range(12):  # ~6 hours of scheduler ticks
        results += await tick(ars, world, db, n=1)
        world.clock.at += timedelta(minutes=30)
    no_scheduler_errors(world)
    assert world.deployment.last_processed_candle_time == CURSOR  # UNKNOWN is never a closure
    assert runner.calls == [] and orders == []
    assert len(world.fetches) == md.max_backfill_attempts()  # bounded broker history requests
    assert {r['session'] for r in results if 'session' in r} <= {md.UNKNOWN, 'PENDING'}
    assert results[-1]['market_data_state'] == 'UNAVAILABLE'
    assert world.deployment.status == 'RUNNING'  # scheduler not paused/blocked


@pytest.mark.asyncio
async def test_open_session_missing_candle_backfilled_with_real_loader(monkeypatch):
    """A missing bar inside trading hours (OPEN) is backfilled, never skipped."""
    cursor = utc('2026-12-10T15:00')
    hole, after = cursor + M5, cursor + M5 * 2
    world, ars, md, db, runner, orders, _ = incident(
        monkeypatch, candles=[], clock_at=after + M5 + timedelta(seconds=3))
    world.deployment.last_processed_candle_time = cursor
    world.candles = {cursor: bar(cursor), after: bar(after)}
    world.broker_history = {t: bar(t) for t in (cursor, hole, after)}
    await tick(ars, world, db, n=4)
    no_scheduler_errors(world)
    assert len(world.fetches) == 1
    assert [c['candle'] for c in runner.calls] == [hole, after]
    assert [c['crossing'] for c in runner.calls] == [False, False]
    assert world.deployment.last_processed_candle_time == after


@pytest.mark.asyncio
async def test_restart_mid_recovery_and_duplicate_ticks_cross_once(monkeypatch):
    world, ars, md, db, runner, orders, _ = incident(
        monkeypatch, candles=[FIRST_REAL], clock_at=FIRST_REAL + M5 + timedelta(seconds=4))
    md._reset_process_state_for_tests()  # worker/API restart: no in-memory recovery state
    await tick(ars, world, db, n=3, step_s=0)  # duplicate scheduler executions of the same slot
    md._reset_process_state_for_tests()
    await tick(ars, world, db, n=2, step_s=1)
    no_scheduler_errors(world)
    assert [c['candle'] for c in runner.calls if c['crossing']] == [FIRST_REAL]
    assert world.deployment.last_processed_candle_time == FIRST_REAL
    assert len(world.events(md.EVENT_GAP_RECOVERED)) == 1


@pytest.mark.asyncio
async def test_concurrent_cursor_move_aborts_crossing(monkeypatch):
    """If another worker advances the cursor during the calendar read, do nothing."""
    world, ars, md, db, runner, orders, api = incident(
        monkeypatch, candles=[FIRST_REAL], clock_at=FIRST_REAL + M5 + timedelta(seconds=4))
    inner = md.broker_calendar

    async def racing(*a, **k):
        world.deployment.last_processed_candle_time = FIRST_REAL  # the other worker won
        return await inner(*a, **k)

    monkeypatch.setattr(md, 'broker_calendar', racing)
    out = await md.handle_backfill_wait(db, world.deployment, cursor=CURSOR, first_pending=FIRST_REAL,
                                        newest=FIRST_REAL, runner=AsyncMock(side_effect=AssertionError))
    assert out['detail'] == 'cursor_moved_concurrently' and world.fetches == []

"""Broker-recorded calendar regressions; unit doubles never enter market storage."""
import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd
import pytest

from app.services.live.broker_session_gap import classify_missing_slots, fetch_tradelocker_calendar
from app.services.live.verified_recovery import (
    validate_recovery_candles, validate_recovery_state, recovery_status_blocks,
)


def stamp(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


@pytest.fixture
def calendar():
    return json.loads((Path(__file__).parent / 'fixtures/gold_tradelocker_session.json').read_text())


@pytest.mark.parametrize('start,end,expected', [
    ('2026-11-16T22:00', '2026-11-16T23:00', 'CLOSED'),
    ('2026-11-16T21:50', '2026-11-16T22:00', 'OPEN'),
    ('2026-11-16T23:00', '2026-11-16T23:05', 'OPEN'),
    ('2026-11-14T12:00', '2026-11-15T23:00', 'CLOSED'),
    ('2026-07-20T21:00', '2026-07-20T22:00', 'CLOSED'),
    ('2026-07-20T22:00', '2026-07-20T22:05', 'OPEN'),
    ('2026-11-17T23:00', '2026-11-17T23:05', 'CLOSED'),
])
def test_recorded_calendar_daily_weekend_dst_and_partial_slot(calendar, start, end, expected):
    assert classify_missing_slots(calendar=calendar, missing_open=stamp(start),
                                  first_pending=stamp(end)) == expected


@pytest.mark.parametrize('state,expected', [('OPEN', 'OPEN'), ('CLOSE', 'CLOSED'),
                                          ('SHORTENED_DAY', 'UNKNOWN'), ('OTHER', 'UNKNOWN')])
def test_holidays_never_infer_full_day_closure(calendar, state, expected):
    calendar['holidays'] = [{'date': '16-11-2026', 'workingState': state}]
    assert classify_missing_slots(calendar=calendar, missing_open=stamp('2026-11-16T15:00'),
                                  first_pending=stamp('2026-11-16T15:05')) == expected


def test_incompatible_and_administrative_block_never_authorize(calendar):
    for field, value in [('timeZone', 'Unknown/Zone'), ('blockTrading', True),
                         ('session_regular', {'sub_type': [{'name': 'UNKNOWN'}]})]:
        bad = {**calendar, field: value}
        assert classify_missing_slots(calendar=bad, missing_open=stamp('2026-11-16T22:00'),
                                      first_pending=stamp('2026-11-16T23:00')) == 'UNKNOWN'


@pytest.mark.asyncio
async def test_unavailable_metadata_reports_sanitized_stage(caplog):
    adapter = SimpleNamespace(_instrument=AsyncMock(return_value={
        'tradableInstrumentId': 6310, 'routes': [{'id': 974774, 'type': 'TRADE'}]}),
        _request=AsyncMock(side_effect=RuntimeError('HTTP 429 secret_token=DO_NOT_PRINT')))
    assert await fetch_tradelocker_calendar(adapter, 'XAUUSD.X') is None
    assert 'stage=instrument_details' in caplog.text
    assert 'http_status=429' in caplog.text
    assert 'DO_NOT_PRINT' not in caplog.text


def row(at):
    # Explicit unit-test candle double; no DB/broker writes are made by tests.
    return dict(candle_time=stamp(at), open=10, high=11, low=9, close=10, volume=1,
                source='TRADELOCKER', is_closed=True)


def validate(calendar, rows):
    return validate_recovery_candles(candles=rows, cursor=stamp('2026-11-16T21:55'),
        target=rows[-1]['candle_time'], calendar=calendar, now=stamp('2026-11-17T12:00'))


def test_every_real_bar_and_every_gap_checked(calendar):
    rows = [row('2026-11-16T23:00'), row('2026-11-16T23:05')]
    assert validate(calendar, rows) == tuple(r['candle_time'] for r in rows)
    with pytest.raises(ValueError, match='recovery_gap_open'):
        validate(calendar, [rows[0], row('2026-11-16T23:10')])
    with pytest.raises(ValueError, match='not_strictly_ordered'):
        validate(calendar, [rows[0], rows[0], rows[1]])
    rows[1]['source'] = 'SYNTHETIC'
    with pytest.raises(ValueError, match='real_closed_broker'):
        validate(calendar, rows)


def test_incremental_state_must_match_all_replayed_dates_and_target(calendar):
    opens = validate(calendar, [row('2026-11-16T23:00'), row('2026-11-16T23:05')])
    generated = pd.DataFrame({'Date': [stamp('2026-11-16T21:55'), *opens]})
    entry = SimpleNamespace(fingerprint='approved', candle_time=opens[-1], candle_count=3)
    args = dict(generated=generated, entry=entry, fingerprint='approved', opens=opens,
                previous=stamp('2026-11-16T21:55'))
    validate_recovery_state(**args)
    entry.candle_time = opens[0]
    with pytest.raises(ValueError, match='STATE_VALIDATION_FAILED'):
        validate_recovery_state(**args)


def test_restart_lease_and_three_retries():
    assert not recovery_status_blocks({'status': 'RUNNING'}, now=10000)
    assert recovery_status_blocks({'status': 'RUNNING', 'started_at': 9900}, now=10000)
    assert not recovery_status_blocks({'status': 'RUNNING', 'started_at': 100}, now=10000)
    assert recovery_status_blocks({'status': 'RETRYABLE', 'attempts': 3}, now=10000)
    assert not recovery_status_blocks({'status': 'RETRYABLE', 'attempts': 2, 'retry_at': 9999}, now=10000)


@pytest.mark.asyncio
@pytest.mark.parametrize('prime_ok', [True, False])
async def test_actual_runner_recovery_zero_order_calls_and_cursor_atomicity(calendar, monkeypatch, prime_ok):
    """Exercise the real runner, with isolated DB/strategy unit doubles.

    No source/parity certification is implied by the test strategy. Production
    capability checks remain separately covered against the pinned real source.
    """
    from uuid import uuid4
    from app.services.live import strategy_runner as runner
    from app.services.live import gap_reseed_capability

    before = stamp('2026-11-16T21:55')
    rows = [row('2026-11-16T23:00'), row('2026-11-16T23:05')]
    history = [row('2026-11-16T21:55'), *rows]
    deployment = SimpleNamespace(id=uuid4(), strategy_id=uuid4(), broker_account_id=uuid4(),
        last_processed_candle_time=before, timeframe='M5', mode='DEMO', status='RUNNING',
        instrument='XAUUSD.X', broker_symbol='XAUUSD.X', capital=10000)
    strategy = SimpleNamespace(id=deployment.strategy_id, parameters={}, name='test')

    class Result:
        def __init__(self, value): self.value = value
        def scalar_one_or_none(self): return self.value
        def scalars(self): return self
        def mappings(self): return self  # runner projects candle columns via .mappings().all()
        def all(self): return self.value

    db = SimpleNamespace(execute=AsyncMock(side_effect=[Result(deployment),
        Result([dict(r) for r in rows]), Result(strategy)]),
        refresh=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock())

    class TestStrategy:
        def __init__(self, df, **kwargs): self.df = df
        def generate(self): return self.df.assign(Position=1)
        def start_live_incremental(self, generated): return prime_ok

    monkeypatch.setattr(runner, 'try_deployment_xact_lock', AsyncMock(return_value=True))
    monkeypatch.setattr(runner, '_log', AsyncMock())
    monkeypatch.setattr(runner, '_validate_strategy_gate', lambda *a: None)
    monkeypatch.setattr(runner, 'resolve_strategy', lambda *a: (TestStrategy, {}, 'test'))
    monkeypatch.setattr(runner, 'resolve_live_strategy_profile', lambda *a: SimpleNamespace(required_history_bars=3))
    monkeypatch.setattr(runner, 'resolve_live_runtime_config', AsyncMock(return_value={}))
    monkeypatch.setattr(runner, 'runtime_contract_violations', lambda *a: [])
    monkeypatch.setattr(runner, 'select_registered_adapter', lambda **kw: SimpleNamespace(
        strategy_class=TestStrategy, adapter_id='test_adapter_v1', reason='test',
        monitor_only=False, source_sha256='test'))
    monkeypatch.setattr(gap_reseed_capability, 'approved_for_gap_reseed', lambda **kw: True)
    monkeypatch.setattr(runner, 'get_deployment_candle_history_status', AsyncMock(return_value={'ready': True}))
    monkeypatch.setattr(runner, 'load_live_candles_for_runner', AsyncMock(side_effect=[list(reversed(rows)), list(reversed(history))]))
    monkeypatch.setattr(runner, 'settings', SimpleNamespace(live_runner_demo_observed_gap_resume_enabled=True))
    order = AsyncMock(side_effect=AssertionError('Historical order attempted'))
    monkeypatch.setattr(runner, 'execute_signal', order)
    preview = AsyncMock(side_effect=AssertionError('Historical order preview attempted'))
    monkeypatch.setattr(runner, 'build_live_order_preview', preview)
    try:
        result = await runner.run_strategy_for_deployment.__wrapped__(db, deployment.id,
            candle_time=rows[-1]['candle_time'], execute=True, refresh_broker_candles=False,
            suppress_broker_order_for_catchup=True, allow_demo_gap_reseed=True,
            recovery_calendar=calendar, recovery_expected_cursor=before)
        assert result['success'] is prime_ok
        assert deployment.last_processed_candle_time == (rows[-1]['candle_time'] if prime_ok else before)
        order.assert_not_called()
        preview.assert_not_called()
        if prime_ok:
            assert result['final_action'] == 'RECOVERY_VALIDATED'
            db.commit.assert_awaited_once()
    finally:
        runner.retained_states.invalidate(str(deployment.id), 'test_cleanup')


@pytest.mark.asyncio
async def test_three_failed_backfills_survive_restart_and_closed_calendar_recovers(monkeypatch):
    from uuid import uuid4
    from app.services.live import auto_runner_service as runner
    from app.services.live import broker_session_gap, gap_reseed_queue
    from app.services.brokers import factory

    deployment = SimpleNamespace(id=uuid4(), broker_account_id=uuid4(), timeframe='M5',
        last_processed_candle_time=stamp('2026-11-16T21:55'), instrument='XAUUSD.X',
        broker_symbol='XAUUSD.X', mode='DEMO')
    broker = object()
    first = stamp('2026-11-16T23:00')
    newest = stamp('2026-11-16T23:05')
    recovery = SimpleNamespace(missing_open=stamp('2026-11-16T22:00'), pending_bars=14)

    class DB:
        count = 0
        async def execute(self, query):
            self.count += 1
            return SimpleNamespace(scalar_one_or_none=lambda: broker if self.count % 2 else first)
        rollback = AsyncMock()
        refresh = AsyncMock()

    class Redis:
        saved = {}
        async def get(self, key): return self.saved.get(key)
        async def set(self, key, value): self.saved[key] = value; return True
        async def hgetall(self, key): return {}

    redis = Redis()
    clock = [100000.0]
    monkeypatch.setattr(runner, 'redis_manager', SimpleNamespace(client=redis))
    monkeypatch.setattr(runner.time, 'time', lambda: clock[0])
    monkeypatch.setattr(runner, 'get_broker_code', lambda _: 'TRADELOCKER')
    monkeypatch.setattr(factory, 'get_broker_adapter', lambda *a: object())
    monkeypatch.setattr(runner, 'get_latest_closed_candles', AsyncMock(return_value=[
        row('2026-11-16T23:05'), row('2026-11-16T23:00')]))
    status = AsyncMock(return_value='UNKNOWN')
    monkeypatch.setattr(broker_session_gap, 'verified_tradelocker_gap_status', status)
    backfill = AsyncMock(side_effect=RuntimeError('broker history unavailable'))
    monkeypatch.setattr(runner, 'refresh_deployment_candles', backfill)
    queued = []
    monkeypatch.setattr(gap_reseed_queue, 'enqueue_verified_gap_reseed',
                        lambda *a: queued.append(a) or {'queued': True})
    db = DB()
    try:
        for _ in range(5):
            await runner._try_demo_gap_recovery(db, deployment, recovery=recovery,
                                               latest_closed_candle_time=newest, interval_s=300)
            runner._DEMO_GAP_RECOVERY.clear()  # restart: only durable Redis budget remains
            clock[0] += 301
        assert backfill.await_count == 3
        assert not queued
        status.return_value = 'CLOSED'
        result = await runner._try_demo_gap_recovery(db, deployment, recovery=recovery,
                                                    latest_closed_candle_time=newest, interval_s=300)
        assert result['reason'] == 'VERIFIED_SESSION_GAP_RESEED_QUEUED'
        assert len(queued) == 1
        assert backfill.await_count == 3
        assert deployment.last_processed_candle_time == stamp('2026-11-16T21:55')
    finally:
        runner._DEMO_GAP_RECOVERY.clear()
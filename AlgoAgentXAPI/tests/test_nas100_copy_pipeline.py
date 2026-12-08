"""No-network regression tests for the NAS100 TradeLocker copy pipeline.

Root cause (2026-12-03, signal ea9f258a): the primary filled at the broker but
the immediate fill check ran AFTER the primary OrderRequestContext had been
reset. The TradeLocker adapter therefore treated it as a background read and
refused it while the primary's own order-priority flag was still set, so the
copy never reached COPY_DISPATCH_READY. The deferred path then skipped it
silently (primary position already closed) and the UI showed NOT_RECORDED.

Run: .venv/Scripts/python -m pytest tests/test_nas100_copy_pipeline.py -q
Never connects to a broker, database or Redis; never sends orders.
"""
import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.brokers import tradelocker as tl
from app.services.brokers.request_context import OrderRequestContext, order_request_context
from app.services.live import broker_sync_service
from app.services.live import execution_engine as ee
from app.services.live.copy_observability import resolve_copy_status_from_events

DEPLOYMENT_ID = uuid4()
USER_ID = uuid4()
PRIMARY_ID = uuid4()   # GFT X479 primary
COPY_ID = uuid4()      # GFT X332 copy
SIGNAL_ID = uuid4()


class Result:
    def __init__(self, value=None):
        self.value = value

    def scalar_one_or_none(self): return self.value
    def scalar(self): return self.value
    def scalars(self): return SimpleNamespace(all=lambda: list(self.value or []))
    def mappings(self): return SimpleNamespace(one_or_none=lambda: self.value, one=lambda: self.value)
    def all(self): return list(self.value or [])


class FakeDB:
    """Returns queued results for each execute(); records logs and commits."""

    def __init__(self, results=()):
        self.results = list(results)
        self.logs = []
        self.commits = 0
        self.rollbacks = 0
        self.no_autoflush = contextlib.nullcontext()
        self.executed = []

    async def execute(self, statement, *args, **kwargs):
        self.executed.append(statement)
        return self.results.pop(0) if self.results else Result(None)

    def add(self, row):
        if row.__class__.__name__ == 'LiveTradeLog':
            self.logs.append((row.event_type, row.level, row.metadata_json))

    async def commit(self): self.commits += 1
    async def rollback(self): self.rollbacks += 1
    async def refresh(self, obj): return None

    def events(self):
        return [event for event, _, _ in self.logs]

    def event(self, name):
        return next(meta for event, _, meta in self.logs if event == name)


def deployment(copy_enabled=True):
    return SimpleNamespace(
        id=DEPLOYMENT_ID, user_id=USER_ID, broker_account_id=PRIMARY_ID,
        copy_trading_enabled=copy_enabled, copy_broker_account_ids=[str(COPY_ID)],
        account_policy_type='STANDARD', instrument='NAS100.X', broker_symbol='NAS100.X',
        timeframe='M5', strategy_id=uuid4(), status='RUNNING', auto_trade_enabled=True)


def signal():
    return SimpleNamespace(id=SIGNAL_ID, signal_type='BUY', symbol='NAS100.X', status='RECEIVED',
                           rejection_reason=None, raw_payload={}, source='MANUAL',
                           candle_time=datetime.now(timezone.utc), strategy_id=uuid4())


@pytest.fixture
def engine(monkeypatch):
    """Patch execute_signal's collaborators; returns a mutable scenario."""
    scenario = SimpleNamespace(
        primary=SimpleNamespace(id=uuid4(), status='PLACED', broker_order_id='504403158305818005',
                                raw_response={}),
        fill_after=1, history_calls=0, contexts_seen=[], history_error=None,
        dispatched=[], dispatch_error=None)
    monkeypatch.setattr(ee.settings, 'live_copy_trading_enabled', True, raising=False)
    monkeypatch.setattr(ee, '_PRIMARY_FILL_VERIFY_INTERVAL_SECONDS', 0)

    async def execute_for_account(db, dep, sig):
        sig.status = 'EXECUTED'
        return scenario.primary

    class Adapter:
        async def get_order_history(self, ids):
            scenario.history_calls += 1
            scenario.contexts_seen.append(order_request_context.get())
            if scenario.history_error:
                raise scenario.history_error
            return [{'id': ids[0]}]

    async def reconcile(db, dep, history, code):
        if scenario.fill_after and scenario.history_calls >= scenario.fill_after:
            scenario.primary.status = 'FILLED'

    async def dispatch(**kwargs):
        scenario.dispatched.append(kwargs)
        if scenario.dispatch_error:
            raise scenario.dispatch_error
        return SimpleNamespace(id=uuid4(), status='FILLED')

    async def canonical(db, dep, sig):
        return 'NAS100'

    monkeypatch.setattr(ee, '_execute_signal_for_account', execute_for_account)
    monkeypatch.setattr(ee, 'get_broker_adapter', lambda broker, db: Adapter())
    monkeypatch.setattr(ee, 'get_broker_code', lambda broker: 'TRADELOCKER')
    monkeypatch.setattr(broker_sync_service, 'reconcile_orders', reconcile)
    monkeypatch.setattr(ee, '_dispatch_copy_account', dispatch)
    monkeypatch.setattr(ee, '_canonical_copy_symbol', canonical)
    return scenario


def engine_db():
    dep, sig = deployment(), signal()
    return FakeDB([
        Result(dict(vars(dep))),                                   # deployment row
        Result(dict(vars(sig))),                                   # signal row
        Result(SimpleNamespace(id=PRIMARY_ID, mode='DEMO')),       # primary broker
    ]), dep, sig


def test_fill_verification_runs_under_order_context_and_copy_dispatches(engine):
    db, dep, sig = engine_db()
    result = asyncio.run(ee.execute_signal(db, dep, sig))
    assert result is engine.primary
    # Root cause regression: the history read must be order-critical.
    assert engine.contexts_seen and all(ctx is not None for ctx in engine.contexts_seen)
    assert engine.contexts_seen[0].metrics['purpose'] == 'primary_fill_verification'
    assert order_request_context.get() is None  # context is always released
    assert 'COPY_DISPATCH_READY' in db.events()
    assert 'COPY_WAITING_FOR_PRIMARY_FILL' not in db.events()
    assert [str(x['account_id']) for x in engine.dispatched] == [str(COPY_ID)]
    assert engine.dispatched[0]['canonical_symbol'] == 'NAS100'
    assert engine.primary.raw_response['copy_dispatch_intent']['targets'] == [str(COPY_ID)]
    assert sig.status == 'EXECUTED'


def test_fill_lag_is_polled_within_bounded_attempts(engine):
    engine.fill_after = 2
    db, dep, sig = engine_db()
    asyncio.run(ee.execute_signal(db, dep, sig))
    assert engine.history_calls == 2
    assert len(engine.dispatched) == 1


def test_primary_fill_pending_does_not_dispatch_and_records_reason(engine):
    engine.fill_after = 0  # never fills
    db, dep, sig = engine_db()
    result = asyncio.run(ee.execute_signal(db, dep, sig))
    assert result is engine.primary
    assert engine.history_calls == ee._PRIMARY_FILL_VERIFY_ATTEMPTS
    assert engine.dispatched == []
    meta = db.event('COPY_WAITING_FOR_PRIMARY_FILL')
    assert meta['accounts'] == [str(COPY_ID)]
    assert 'PLACED' in meta['reason']
    assert engine.primary.raw_response['copy_dispatch_intent']['version'] == 2  # deferred path armed


def test_fill_verification_error_keeps_primary_success_and_exposes_reason(engine):
    engine.history_error = RuntimeError('TradeLocker background read deferred for order-critical requests')
    db, dep, sig = engine_db()
    result = asyncio.run(ee.execute_signal(db, dep, sig))
    assert result is engine.primary and sig.status == 'EXECUTED'
    meta = db.event('COPY_WAITING_FOR_PRIMARY_FILL')
    assert meta['error_type'] == 'RuntimeError'
    assert 'background read deferred' in meta['reason']
    assert engine.dispatched == []
    assert order_request_context.get() is None


def test_failed_copy_never_fails_primary(engine):
    engine.dispatch_error = RuntimeError('copy worker crashed')
    db, dep, sig = engine_db()
    result = asyncio.run(ee.execute_signal(db, dep, sig))
    assert result is engine.primary
    assert sig.status == 'EXECUTED'
    assert db.event('COPY_ACCOUNT_ERROR')['broker_account_id'] == str(COPY_ID)


def test_missing_copy_configuration_uses_exact_primary_path(engine):
    db = FakeDB()
    dep, sig = deployment(copy_enabled=False), signal()
    result = asyncio.run(ee.execute_signal(db, dep, sig))
    assert result is engine.primary
    assert engine.history_calls == 0 and engine.dispatched == []
    assert db.logs == [] and 'copy_dispatch_intent' not in engine.primary.raw_response


# --- destination account execution -------------------------------------------------

@pytest.fixture
def destination(monkeypatch):
    state = SimpleNamespace(target=None, order_status='FILLED', submitted=False, db=None,
                            broker=SimpleNamespace(id=COPY_ID, user_id=USER_ID, status='CONNECTED', mode='DEMO'))

    class Adapter:
        async def _instrument(self, symbol):
            assert symbol == 'NAS100'
            return {'name': 'NAS100.X', 'tradableInstrumentId': 1}

    async def execute_for_account(db, target, sig):
        state.target = SimpleNamespace(**vars(target))
        if state.submitted:
            order_request_context.get().metrics['submitted_at'] = datetime.now(timezone.utc).isoformat()
            raise RuntimeError('TradeLocker POST timed out after send')
        sig.status = 'EXECUTED' if state.order_status == 'FILLED' else 'REJECTED'
        sig.rejection_reason = None if state.order_status == 'FILLED' else 'Not enough margin'
        return SimpleNamespace(id=uuid4(), broker_order_id='777' if state.order_status == 'FILLED' else None,
                               status=state.order_status)

    @contextlib.asynccontextmanager
    async def session():
        state.db = FakeDB([Result(True), Result(state.broker), Result([])])
        yield state.db

    monkeypatch.setattr(ee, 'async_session', session)
    monkeypatch.setattr(ee, 'get_broker_adapter', lambda broker, db: Adapter())
    monkeypatch.setattr(ee, 'get_broker_code', lambda broker: 'TRADELOCKER')
    monkeypatch.setattr(ee, '_execute_signal_for_account', execute_for_account)
    return state


def dispatch_destination():
    return asyncio.run(ee._dispatch_copy_account(
        account_id=COPY_ID, deployment_snapshot=dict(vars(deployment())),
        signal_snapshot=dict(vars(signal())), canonical_symbol='NAS100',
        primary_signal_symbol='NAS100.X', primary_mode='DEMO',
        primary_broker_code='TRADELOCKER', primary_completed_at=datetime.now().timestamp()))


def test_destination_uses_own_account_and_symbol_mapping(destination):
    order = dispatch_destination()
    target = destination.target
    assert order.status == 'FILLED'
    assert target.broker_account_id == COPY_ID          # own account / credentials
    assert target._copy_execution_target is True
    assert target.instrument == 'NAS100'                # canonical for instrument specs
    assert target.broker_symbol == 'NAS100.X'           # destination broker symbol
    meta = destination.db.event('COPY_ACCOUNT_RESULT')
    assert meta['broker_order_id'] == '777' and meta['order_status'] == 'FILLED'


def test_destination_rejection_is_recorded_with_reason(destination):
    destination.order_status = 'REJECTED'
    dispatch_destination()
    meta = destination.db.event('COPY_ACCOUNT_RESULT')
    assert meta['order_status'] == 'REJECTED'
    assert meta['copy_rejection_reason'] == 'Not enough margin'


def test_destination_mode_mismatch_is_skipped_safely(destination):
    destination.broker.mode = 'LIVE'
    assert dispatch_destination() is None
    meta = destination.db.event('COPY_ACCOUNT_ERROR')
    assert meta['order_status'] == 'SKIPPED' and 'DEMO/LIVE' in meta['reason']


def test_uncertain_submission_is_never_reported_skipped(destination):
    destination.submitted = True
    assert dispatch_destination() is None
    meta = destination.db.event('COPY_ACCOUNT_ERROR')
    assert meta['order_status'] == 'PENDING' and meta.get('submitted_at')


# --- deferred dispatcher observability --------------------------------------------

def test_deferred_skip_is_recorded_once_with_reason(monkeypatch):
    monkeypatch.setattr(ee.settings, 'live_copy_trading_enabled', True, raising=False)
    monkeypatch.setattr(ee, 'get_broker_code', lambda broker: 'TRADELOCKER')

    async def no_prior(db, key): return None
    monkeypatch.setattr(ee, '_existing_order_for_client_id', no_prior)
    async def gate_open(db): return SimpleNamespace(allowed=True, reason=None)
    monkeypatch.setattr(ee, 'check_new_order_gate', gate_open)  # AC-4A kill-switch gate (FakeDB has no row)
    dep, sig = deployment(), signal()
    primary = SimpleNamespace(id=uuid4(), signal_id=SIGNAL_ID, symbol='NAS100.X',
                              created_at=datetime.now(timezone.utc) - timedelta(seconds=20),
                              raw_response={'copy_dispatch_intent': {'version': 2, 'targets': [str(COPY_ID)]}})
    dbs = []

    @contextlib.asynccontextmanager
    async def session():
        db = FakeDB([
            Result(dep), Result(dict(vars(dep))), Result([primary]),
            Result(SimpleNamespace(id=PRIMARY_ID, mode='DEMO')),
            Result(dict(vars(sig))),   # signal
            Result(None),              # no superseding signal
            Result([]),                # no open primary position
        ])
        dbs.append(db)
        yield db

    monkeypatch.setattr(ee, 'async_session', session)
    counts = asyncio.run(ee.dispatch_confirmed_copy_orders(DEPLOYMENT_ID))
    assert counts['skipped'] == 1 and counts['submitted'] == 0
    meta = dbs[0].event('COPY_DEFERRED_SKIPPED')
    assert meta['skip_code'] == 'PRIMARY_POSITION_NOT_OPEN' and meta['accounts'] == [str(COPY_ID)]
    assert dbs[0].commits == 1

    # Second pass with the marker persisted: no duplicate event.
    primary.raw_response['copy_dispatch_intent']['last_skip_code'] = 'PRIMARY_POSITION_NOT_OPEN'
    asyncio.run(ee.dispatch_confirmed_copy_orders(DEPLOYMENT_ID))
    assert 'COPY_DEFERRED_SKIPPED' not in dbs[1].events()


# --- NOT_RECORDED observability -------------------------------------------------------

def test_missing_live_order_resolves_from_copy_events():
    aid = str(COPY_ID)
    other = str(uuid4())
    assert resolve_copy_status_from_events(aid, []) is None
    assert resolve_copy_status_from_events(aid, [('COPY_ACCOUNT_ERROR', {'broker_account_id': other})]) is None

    waiting = resolve_copy_status_from_events(aid, [('COPY_WAITING_FOR_PRIMARY_FILL', {
        'accounts': [aid], 'reason': 'TradeLocker background read deferred'})])
    assert waiting['status'] == 'WAITING_PRIMARY_FILL' and 'deferred' in waiting['reason']

    skipped = resolve_copy_status_from_events(aid, [
        ('COPY_DEFERRED_SKIPPED', {'accounts': [aid], 'skip_code': 'PRIMARY_POSITION_NOT_OPEN'}),
        ('COPY_WAITING_FOR_PRIMARY_FILL', {'accounts': [aid]})])
    assert skipped['status'] == 'SKIPPED' and skipped['reason_safe'] and 'closed' in skipped['reason']

    pre_submit = resolve_copy_status_from_events(aid, [('COPY_ACCOUNT_ERROR', {
        'broker_account_id': aid, 'order_status': 'SKIPPED', 'reason': 'Copy target unavailable or disconnected'})])
    assert pre_submit['status'] == 'SKIPPED' and 'disconnected' in pre_submit['reason']

    uncertain = resolve_copy_status_from_events(aid, [('COPY_ACCOUNT_ERROR', {
        'broker_account_id': aid, 'submitted_at': '2026-12-04T00:00:00Z'})])
    assert uncertain['status'] == 'UNCERTAIN'

    newest_wins = resolve_copy_status_from_events(aid, [
        ('COPY_ACCOUNT_RESULT', {'broker_account_id': aid, 'order_status': 'REJECTED', 'copy_rejection_reason': 'margin'}),
        ('COPY_DISPATCH_READY', {'broker_account_ids': [aid]}),
        ('COPY_WAITING_FOR_PRIMARY_FILL', {'accounts': [aid]})])
    assert newest_wins['status'] == 'REJECTED' and newest_wins['reason'] == 'margin'

    dispatching = resolve_copy_status_from_events(aid, [('COPY_DISPATCH_READY', {'broker_account_ids': [aid]})])
    assert dispatching['status'] == 'DISPATCHING'


# --- adapter mechanism behind the root cause ---------------------------------------

class FakeRedis:
    def __init__(self): self.keys = {}
    async def set(self, key, value, px=None, nx=False):
        if nx and key in self.keys:
            return False
        self.keys[key] = value
        return True
    async def exists(self, key): return int(key in self.keys)


def test_background_read_is_deferred_but_order_context_read_is_not(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(tl, 'redis_manager', SimpleNamespace(client=redis))
    adapter = tl.TradeLockerAdapter.__new__(tl.TradeLockerAdapter)
    adapter.environment = 'demo'
    redis.keys['tradelocker:entry-priority:demo'] = '1'  # set by primary order POST
    with pytest.raises(RuntimeError, match='background read deferred'):
        asyncio.run(adapter._yield_background())

    async def in_context():
        token = order_request_context.set(OrderRequestContext(
            datetime.now().timestamp() + 20, str(SIGNAL_ID), str(PRIMARY_ID), 0))
        try:
            await adapter._yield_background()
        finally:
            order_request_context.reset(token)
    asyncio.run(in_context())  # must not raise

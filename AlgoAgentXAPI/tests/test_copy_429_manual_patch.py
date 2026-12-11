"""Offline, no broker access: copy 429 & manual entry regression checks.

Run: cd AlgoAgentXAPI && python -m pytest tests/test_copy_429_manual_patch.py -q
These tests intentionally DO NOT place any orders. Confirm DEMO fills separately.
"""
import ast
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
import os
from pathlib import Path
import time
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.live_trading import ManualDeploymentSignalIn

ROOT = Path(__file__).resolve().parents[1]


def isolate_functions(relative, *names):
    """Exercise real source helper bodies without needing Redis/broker imports."""
    source = (ROOT / relative).read_text()
    module = ast.parse(source)
    functions = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert len(functions) == len(names)
    local = {'os': os, 'time': time, 'parsedate_to_datetime': parsedate_to_datetime}
    exec(compile(ast.Module(body=functions, type_ignores=[]), relative, 'exec'), local)
    return local


def test_zero_retry_after_enforces_cooldown(monkeypatch):
    monkeypatch.delenv('TRADELOCKER_429_MIN_COOLDOWN_SECONDS', raising=False)
    f = isolate_functions('app/services/brokers/tradelocker.py', '_retry_after_seconds', '_bounded_429_cooldown')
    assert f['_bounded_429_cooldown']('0') >= 8
    assert f['_bounded_429_cooldown']('2') >= 8
    assert f['_bounded_429_cooldown']('19') >= 19
    assert f['_bounded_429_cooldown'](None) >= 10


def test_retry_after_http_date_honored():
    f = isolate_functions('app/services/brokers/tradelocker.py', '_retry_after_seconds', '_bounded_429_cooldown')
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=100))
    assert f['_bounded_429_cooldown'](future) > 90


def test_copy_pre_submit_only_retry_when_proven_unsent():
    helper = isolate_functions('app/services/live/execution_engine.py', '_is_recoverable_copy_pre_submit_throttle')['_is_recoverable_copy_pre_submit_throttle']
    opts = {'is_tradelocker': True, 'is_copy': True, 'submitted_at': None, 'success': False}
    assert helper(**opts, message='TradeLocker API rate limit cooldown exceeds request budget')
    assert helper(**opts, message='TradeLocker HTTP 429 before sending')
    assert not helper(**{**opts, 'submitted_at': '2026-11-17T00:00:00Z'}, message='TradeLocker HTTP 429')
    assert not helper(**opts, message='Insufficient margin')
    assert not helper(**{**opts, 'is_copy': False}, message='429')
    assert not helper(**{**opts, 'success': True}, message='429')


def test_manual_signal_requires_sl_tp_uuid_confirmation():
    valid = {'signal_type': 'BUY', 'price': '3857.33', 'stop_loss': '3852.33',
             'target': '3867.33', 'request_id': uuid4(), 'confirmation': 'PLACE DEMO ORDER'}
    parsed = ManualDeploymentSignalIn.model_validate(valid)
    assert parsed.signal_type == 'BUY'
    for candidate in (
        {**valid, 'signal_type': 'EXIT'},
        {**valid, 'stop_loss': '3860'},
        {**valid, 'price': '0'},
        {**valid, 'target': '3800'},
        {**valid, 'request_id': 'not-a-uuid'},
        {k: v for k, v in valid.items() if k != 'target'},
    ):
        with pytest.raises(ValidationError):
            ManualDeploymentSignalIn.model_validate(candidate)
    sell = {**valid, 'signal_type': 'SELL', 'stop_loss': '3862', 'target': '3848'}
    assert ManualDeploymentSignalIn.model_validate(sell).signal_type == 'SELL'


def test_manual_endpoint_durable_queue_uses_original_execution_pipeline():
    source = (ROOT / 'app/api/v1/live_deployments.py').read_text()
    worker_source = (ROOT / 'app/services/live/live_reconcile_worker.py').read_text()
    mod = ast.parse(source)
    fn = next(node for node in mod.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'create_deployment_manual_signal')
    calls = [node for node in ast.walk(fn) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'execute_signal']
    assert not calls, 'HTTP must commit intent and return before broker execution'
    worker = ast.parse(worker_source)
    handler = next(node for node in ast.walk(worker) if isinstance(node, ast.AsyncFunctionDef) and node.name == '_drain_one_manual_signal')
    routed = [node for node in ast.walk(handler) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'execute_signal']
    assert len(routed) == 1, 'Existing live worker must invoke the exact same execution pipeline once'
    assert "'strategy_stop_loss': str(payload.stop_loss)" in source
    assert "'strategy_target': str(payload.target)" in source
    assert "pg_try_advisory_xact_lock" in source
    assert "LIVE_MANUAL_ORDER_TEST_ENABLED" in source
    assert "LiveSignal.status == 'RECEIVED'" in worker_source
    assert "status='PROCESSING'" not in source


def test_copy_reliability_defaults_and_ui_placement():
    api = (ROOT / 'app/core/config.py').read_text()
    broker = (ROOT / 'app/services/brokers/tradelocker.py').read_text()
    ui = (ROOT.parent / 'AlgoAgentXApp/app/(user)/live-trading/[deploymentId]/page.tsx').read_text(encoding='utf-8')
    assert 'live_copy_max_concurrency: int = Field(default=1' in api
    assert "'TRADELOCKER_SHARED_REQUEST_SPACING_MS', '600'" in broker
    assert 'ManualSignalVerificationPanel' in ui
    assert ui.index('Market Data Snapshot') < ui.index('<ManualSignalVerificationPanel') < ui.index('Recent Signals')


# --------------------------------------------------------------------------- close-trades-history pacing / 429

LIVE_RATE_LIMITS = {'rateLimits': [  # as advertised by a live TradeLocker /trade/config (no report route)
    {'rateLimitType': 'GET_POSITIONS', 'measure': 'SECONDS', 'intervalNum': 1, 'limit': 1},
    {'rateLimitType': 'GET_ACCOUNTS_STATE', 'measure': 'SECONDS', 'intervalNum': 2, 'limit': 4},
    {'rateLimitType': 'QUOTES_HISTORY', 'measure': 'SECONDS', 'intervalNum': 1, 'limit': 3},
]}


def _tl():
    from app.services.brokers.tradelocker import TradeLockerAdapter
    return TradeLockerAdapter


def test_close_trades_history_has_its_own_route():
    tl = _tl()
    assert tl._route_for('GET', '/trade/reports/close-trades-history') == 'CLOSE_TRADES_HISTORY'
    assert tl._route_for('GET', '/trade/history') == 'QUOTES_HISTORY'          # unchanged
    assert tl._route_for('GET', '/trade/accounts/1/positions') == 'GET_POSITIONS'
    assert tl._route_for('POST', '/trade/accounts/1/orders') == 'PLACE_ORDER'


def test_report_pacing_uses_shared_conservative_fallback_when_not_advertised(monkeypatch):
    tl = _tl()
    monkeypatch.delenv('TRADELOCKER_REPORTS_SPACING_MS', raising=False)
    assert tl._route_spacing_ms('CLOSE_TRADES_HISTORY', LIVE_RATE_LIMITS) == (5000, True)
    monkeypatch.setenv('TRADELOCKER_REPORTS_SPACING_MS', '10')              # never below the 1 req/s floor
    assert tl._route_spacing_ms('CLOSE_TRADES_HISTORY', LIVE_RATE_LIMITS)[0] >= 1100
    # Existing advertised routes are unchanged (per-login allowance).
    assert tl._route_spacing_ms('GET_POSITIONS', LIVE_RATE_LIMITS) == (1100, False)
    assert tl._route_spacing_ms('GET_ACCOUNTS_STATE', LIVE_RATE_LIMITS) == (550, False)
    assert tl._route_spacing_ms('GET_ORDERS', LIVE_RATE_LIMITS) == (0, False)


def test_report_pacing_prefers_a_broker_advertised_rule():
    tl = _tl()
    cfg = {'rateLimits': [{'rateLimitType': 'GET_REPORTS', 'measure': 'MINUTES', 'intervalNum': 1, 'limit': 20}]}
    assert tl._route_spacing_ms('CLOSE_TRADES_HISTORY', cfg) == (3300, False)
    with pytest.raises(RuntimeError, match='invalid broker rate-limit'):
        tl._route_spacing_ms('CLOSE_TRADES_HISTORY', {'rateLimits': [{'rateLimitType': 'GET_REPORTS', 'limit': 0}]})


class _FakeRedis:
    def __init__(self, busy_rounds):
        self.busy_rounds, self.keys = busy_rounds, []

    async def set(self, key, value, nx=False, px=None):
        self.keys.append((key, px))
        if self.busy_rounds:
            self.busy_rounds -= 1
            return False
        return True

    async def pttl(self, key):
        return 20

    async def exists(self, key):
        return 0


def _paced_adapter(monkeypatch, busy_rounds):
    import asyncio
    from app.services.brokers import tradelocker as mod
    adapter = mod.TradeLockerAdapter.__new__(mod.TradeLockerAdapter)
    adapter.environment, adapter._session_key, adapter._login_key = 'demo', 's', 'login'
    adapter._config_cache = LIVE_RATE_LIMITS
    fake = _FakeRedis(busy_rounds)
    monkeypatch.setattr(mod.redis_manager, '_redis_client', fake, raising=False)
    monkeypatch.setattr(mod.redis_manager, '_is_connected', True, raising=False)

    async def no_cooldown(wait=None):
        return 0
    adapter._cooldown = no_cooldown
    return adapter, fake, asyncio


def test_history_pages_wait_for_the_shared_slot_instead_of_abandoning_the_walk(monkeypatch):
    adapter, fake, asyncio = _paced_adapter(monkeypatch, busy_rounds=2)
    asyncio.run(adapter._pace_route('GET', '/trade/reports/close-trades-history', time.time() + 5))
    keys = {k for k, _ in fake.keys}
    assert keys == {'tradelocker:route:demo:shared:CLOSE_TRADES_HISTORY'}    # one slot for every worker/login
    assert all(px == 5000 for _, px in fake.keys)


def test_other_background_routes_still_defer_immediately(monkeypatch):
    adapter, fake, asyncio = _paced_adapter(monkeypatch, busy_rounds=1)
    with pytest.raises(RuntimeError, match='route allowance unavailable'):
        asyncio.run(adapter._pace_route('GET', '/trade/accounts/1/positions', time.time() + 5))
    assert fake.keys[0][0] == 'tradelocker:route:demo:login:GET_POSITIONS'


def test_history_429_mid_walk_fails_closed_and_derivation_is_not_verified(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.services.brokers import tradelocker as mod
    import app.services.brokers.factory as factory
    from app.services.live import funded_in_progress_state as fip

    adapter = mod.TradeLockerAdapter.__new__(mod.TradeLockerAdapter)
    adapter.account_id, adapter.acc_num = '1', 1
    calls = []

    async def fake_config():
        return {}

    async def fake_request(method, path, *, params=None, body=None, auth=True):
        calls.append(params)
        if params:
            raise RuntimeError('TradeLocker HTTP 429; bounded request budget exhausted')
        return {'data': [{'closeTradeId': '9'}], 'links': {'next': {'params': {'lastTradeId': '9'}}}}

    async def no_cooldown(wait=None):
        return 0

    async def instant(_):
        return None

    adapter._config, adapter._request, adapter._cooldown = fake_config, fake_request, no_cooldown
    monkeypatch.setenv('TRADELOCKER_HISTORY_WALK_BUDGET_SECONDS', '30')
    clock = [time.time()]
    monkeypatch.setattr(mod.time, 'time', lambda: clock[0])

    async def tick(seconds):
        clock[0] += seconds
    monkeypatch.setattr(mod.asyncio, 'sleep', tick)
    with pytest.raises(RuntimeError, match='429'):
        asyncio.run(adapter.get_closed_trades_history())                  # never a partial "complete"
    assert calls[0] is None and all(c == {'lastTradeId': '9'} for c in calls[1:])   # page 1 read once
    monkeypatch.undo()

    class Fake:
        async def get_account_info(self):
            return {'connected': True, 'balance': '5000', 'equity': '5000', 'currency': 'USD'}

        async def get_closed_trades_history(self):
            raise RuntimeError('TradeLocker close-trades-history rate limited (HTTP 429) beyond the walk budget')

        async def get_open_positions_raw(self):
            return []

    async def no_sleep(_):
        return None

    monkeypatch.setattr(factory, 'get_broker_adapter', lambda broker, db: Fake())
    monkeypatch.setattr(factory, 'get_broker_code', lambda broker: 'TRADELOCKER')
    monkeypatch.setattr(fip.asyncio, 'sleep', no_sleep)
    snap = {'profile': {'account_size': '5000', 'account_currency': 'USD', 'challenge_type': 'TWO_STEP',
                        'rules_json': {'rule_timezone': 'UTC', 'daily_reset_time': '03:30'}},
            'phases': [{'phase_number': 1, 'daily_drawdown_mode': 'STATIC_INITIAL_BALANCE',
                        'max_drawdown_mode': 'STATIC_INITIAL_BALANCE'}]}
    sink = {}
    out = asyncio.run(fip.derive_in_progress_state(None, SimpleNamespace(id='b1'), snap, 1, info_sink=sink))
    assert out['status'] == 'INCOMPLETE' and out['values'] == {}
    assert sink == {}                                                     # no reusable read from a failed derivation


def test_concurrent_identical_history_walks_share_one_read():
    import asyncio
    from app.services.brokers import tradelocker as mod
    adapter = mod.TradeLockerAdapter.__new__(mod.TradeLockerAdapter)
    adapter.account_id, adapter.acc_num = '1', 1
    calls = []

    async def fake_config():
        return {}

    async def fake_request(method, path, *, params=None, body=None, auth=True):
        calls.append(params)
        await asyncio.sleep(0.01)
        return {'data': [{'closeTradeId': '9'}], 'links': {}}

    adapter._config, adapter._request = fake_config, fake_request

    async def both():
        return await asyncio.gather(adapter.get_closed_trades_history(), adapter.get_closed_trades_history())

    a, b = asyncio.run(both())
    assert len(calls) == 1 and a['complete'] and b['complete'] and a['rows'] is not b['rows']
    assert not mod._HISTORY_INFLIGHT                                     # never kept as a cache
    asyncio.run(adapter.get_closed_trades_history())
    assert len(calls) == 2                                               # a later call reads fresh history


def test_rate_limited_page_is_retried_in_place_and_walk_completes(monkeypatch):
    import asyncio
    from app.services.brokers import tradelocker as mod
    adapter = mod.TradeLockerAdapter.__new__(mod.TradeLockerAdapter)
    adapter.account_id, adapter.acc_num = '1', 1
    calls, fail = [], {'9': 2}

    async def fake_config():
        return {}

    async def fake_request(method, path, *, params=None, body=None, auth=True):
        calls.append(params)
        cursor = (params or {}).get('lastTradeId')
        if cursor and fail.get(cursor):
            fail[cursor] -= 1
            raise RuntimeError('TradeLocker HTTP 429; bounded request budget exhausted')
        if cursor is None:
            return {'data': [{'closeTradeId': '9'}], 'links': {'next': {'params': {'lastTradeId': '9'}}}}
        return {'data': [{'closeTradeId': '8'}], 'links': {}}

    async def no_cooldown(wait=None):
        return 0

    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    adapter._config, adapter._request, adapter._cooldown = fake_config, fake_request, no_cooldown
    monkeypatch.setattr(mod.asyncio, 'sleep', fake_sleep)
    out = asyncio.run(adapter.get_closed_trades_history())
    assert out['complete'] is True and [r['closeTradeId'] for r in out['rows']] == ['9', '8']
    assert calls == [None, {'lastTradeId': '9'}, {'lastTradeId': '9'}, {'lastTradeId': '9'}]   # page 1 never re-read
    assert len(slept) == 2 and all(s >= 5 for s in slept)


def test_derivation_does_not_restart_the_whole_history_walk():
    src = (ROOT / 'app/services/live/funded_in_progress_state.py').read_text()
    assert 'await _read(adapter.get_closed_trades_history, attempts=1)' in src

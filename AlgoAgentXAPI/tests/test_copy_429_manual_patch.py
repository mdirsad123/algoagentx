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

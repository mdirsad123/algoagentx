"""Mode-neutral TradeLocker session recovery gate regressions (no brokers/network)."""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / 'app' / 'services' / 'live'


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('mode,expected', [('DEMO', True), ('LIVE', True), ('PAPER', False)])
def test_observed_gap_policy_identical_across_real_broker_modes(mode, expected):
    policy = _load('test_gap_resume_policy', LIVE / 'gap_resume_policy.py')
    assert policy.eligible_for_demo_cold_reseed(
        mode=mode, enabled=True, timeframe_seconds=300,
        missing_slots=4, min_missing_slots=2, attempts=3,
        successful_refetches=2, broker_source_verified=True,
        last_two_broker_bars_consecutive=True,
    ) is expected


@pytest.mark.parametrize('mode', ['DEMO', 'LIVE'])
def test_observed_gap_requires_broker_evidence(mode):
    policy = _load('test_gap_resume_policy', LIVE / 'gap_resume_policy.py')
    assert not policy.eligible_for_demo_cold_reseed(
        mode=mode, enabled=True, timeframe_seconds=300,
        missing_slots=4, min_missing_slots=2, attempts=3,
        successful_refetches=2, broker_source_verified=False,
        last_two_broker_bars_consecutive=True,
    )


def test_source_pin_adapter_required_matches_demo_and_live():
    path = LIVE / 'incremental_adapter_registry.py'
    tree = ast.parse(path.read_text())
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == 'adapter_required_for_instrument')
    code = compile(ast.Module(body=[function], type_ignores=[]), str(path), 'exec')
    names = {}
    exec(code, names)
    required = names['adapter_required_for_instrument']
    settings = SimpleNamespace(live_incremental_require_adapter_instruments='NAS100,XAUUSD')
    for mode in ('DEMO', 'LIVE'):
        assert required(settings, mode=mode, instrument='NAS100.X')
        assert required(settings, mode=mode, instrument='XAUUSD.X')
    assert not required(settings, mode='PAPER', instrument='NAS100.X')
    assert not required(settings, mode='LIVE', instrument='GBPUSD.X')


def test_runtime_recovery_and_celery_accept_real_broker_modes():
    # Static integration guard for two entry points; no broker or DB side effects.
    task = (ROOT / 'app/tasks.py').read_text()
    runner = (LIVE / 'auto_runner_service.py').read_text()
    strategy = (LIVE / 'strategy_runner.py').read_text()
    assert "str(deployment.mode or '').upper() not in {'DEMO', 'LIVE'}" in task
    assert "if (not force and str(deployment.mode or '').upper() in {'DEMO', 'LIVE'}" in runner
    assert "str(deployment.mode or '').upper() in {'DEMO', 'LIVE'}" in strategy
    assert 'suppress_broker_order_for_catchup=True' in task
    assert 'recovery_cursor_valid' in task
    assert 'broker_calendar_result=CLOSED' in runner


def test_essential_execution_guards_remain():
    strategy = (LIVE / 'strategy_runner.py').read_text()
    cap = (LIVE / 'gap_reseed_capability.py').read_text()
    assert 'HOLD_CANDLE_GAP' in strategy
    assert 'HOLD_RECOVERY_EVIDENCE_MISMATCH' in strategy
    assert 'not suppressed' in cap
    assert 'GAP_RESEED_SOURCE_CHECKS.get' in cap

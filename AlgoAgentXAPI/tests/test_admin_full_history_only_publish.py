"""Admin Verify Code / Publish policy for generate()-only (FULL_HISTORY_ONLY) strategies.

A safe generate()-only source may pass Verify Code and the *public* Publish
workflow as FULL_HISTORY_ONLY. Native incremental stays NOT_READY, every
native approval flag stays False, private deployment keeps the native
requirement, and required-adapter instruments stay fail-closed in LIVE.
"""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import admin_strategy_requests as m
from app.services.dynamic_strategy_loader import load_dynamic_strategy_class
from app.services.live.incremental_adapter_registry import adapter_required_hold
from app.services.live.retained_strategy_state import is_opted_in

ROOT = Path(__file__).resolve().parents[1]

GENERATE_ONLY = '''
import pandas as pd


class _Helper:
    pass


class Strategy:
    def __init__(self, df=None, **kwargs):
        self.df = df

    def generate(self):
        return self.df
'''
UNSAFE = GENERATE_ONLY.replace("import pandas as pd", "import os\nos.system('echo unsafe')")
INVALID_PYTHON = "class Strategy:\n    def generate(self)\n        return []\n"
NATIVE = GENERATE_ONLY + '''
    def initialize(self, history, context):
        return {"ready": True}

    def on_closed_bar(self, bar):
        return []

    def snapshot(self):
        return {}

    def restore(self, snapshot, context):
        return None
'''

NATIVE_FLAGS = (
    "live_incremental_enabled",
    "live_incremental_parity_verified",
    "live_incremental_extended_parity_verified",
)


class FakeDB:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1

    async def refresh(self, _obj):
        return None


def _strategy(source: str, **extra):
    return SimpleNamespace(
        id="sid", name="GBPUSD generate-only", parameters={"source_code": source, **extra},
        verified_at=None, lifecycle_status="DRAFT", visibility=m.PRIVATE_VISIBILITY,
        published_by=None, source_request_id=None,
    )


@pytest.fixture
def patched(monkeypatch):
    """Route endpoint lookups to an in-memory strategy; no DB or Docker."""
    holder = {}

    async def fake_get(_db, _sid):
        return holder["strategy"]

    async def fake_preset(*_a, **_kw):
        return None

    monkeypatch.setattr(m, "_get_strategy_or_404", fake_get)
    monkeypatch.setattr(m, "_ensure_default_runtime_preset", fake_preset)
    monkeypatch.setattr(m, "_ensure_strategy_runtime_resolvable", lambda _s: None)
    monkeypatch.setattr(m, "_serialize_strategy", lambda s: {"visibility": s.visibility})
    return holder


def _body(resp):
    return json.loads(resp.body) if hasattr(resp, "body") else resp


def _verify(holder, strategy):
    holder["strategy"] = strategy
    resp = asyncio.run(m.validate_strategy_code("sid", m.StrategyValidationIn(), admin_user={}, db=FakeDB()))
    body = _body(resp)
    return body.get("data", body)


def _sandbox_pass(strategy):
    """Record a Sandbox success exactly as _execute_sandbox_backtest persists it."""
    params = dict(strategy.parameters)
    strategy.parameters = m._set_workflow_state(params, sandbox={
        "ok": True, "message": "Sandbox backtest completed successfully",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "source_hash": m._strategy_hash_from_params(params), "summary": {},
    })


def _publish(holder, strategy):
    holder["strategy"] = strategy
    return asyncio.run(m.publish_strategy("sid", admin_user={"user_id": "00000000-0000-0000-0000-000000000001"}, db=FakeDB()))


def _blocked(fn, *args):
    with pytest.raises(HTTPException) as exc:
        fn(*args)
    assert exc.value.status_code == 400
    return str(exc.value.detail)


# 1
def test_generate_only_verify_sandbox_then_publish_passes(patched):
    s = _strategy(GENERATE_ONLY)
    data = _verify(patched, s)
    assert data["validation_ok"] is True and data["execution_mode"] == "FULL_HISTORY_ONLY"
    assert data["native_incremental_status"] == "NOT_READY" and data["native_live_approved"] is False
    _sandbox_pass(s)
    _publish(patched, s)
    assert s.visibility == m.PUBLIC_VISIBILITY and s.lifecycle_status == "PUBLISHED"
    assert all(s.parameters[f] is False for f in NATIVE_FLAGS)
    assert s.parameters["live_incremental_contract"]["native_status"] == "NOT_READY"


def test_verify_message_is_short_and_names_the_entrypoint(patched):
    many = GENERATE_ONLY + "".join(f"\n\nclass Helper{i}:\n    pass\n" for i in range(85))
    data = _verify(patched, _strategy(many))
    assert "Strategy class: Strategy (87 class definitions scanned)." in data["message"]
    assert "Helper42" not in data["message"]


# 2
def test_generate_only_missing_sandbox_blocks_publish(patched):
    s = _strategy(GENERATE_ONLY)
    _verify(patched, s)
    assert "Sandbox" in _blocked(_publish, patched, s)
    assert s.visibility == m.PRIVATE_VISIBILITY


# 3
def test_generate_only_outdated_source_hash_blocks_publish(patched):
    s = _strategy(GENERATE_ONLY)
    _verify(patched, s)
    _sandbox_pass(s)
    s.parameters["source_code"] = GENERATE_ONLY + "\n# edited after verify\n"
    assert "Verify Code" in _blocked(_publish, patched, s)
    # A changed risk/config value is part of the hash as well.
    s2 = _strategy(GENERATE_ONLY)
    _verify(patched, s2)
    _sandbox_pass(s2)
    s2.parameters["rr_ratio"] = 9
    assert "Verify Code" in _blocked(_publish, patched, s2)


def test_manually_supplied_full_history_marker_is_not_trusted(patched):
    s = _strategy(GENERATE_ONLY)
    params = s.parameters
    params["live_incremental_contract"] = {"execution_mode": "FULL_HISTORY_ONLY", "native_status": "NOT_READY"}
    m._set_workflow_state(params, validation={
        "ok": True, "execution_mode": "FULL_HISTORY_ONLY", "native_incremental_status": "NOT_READY",
        "source_hash": "not-the-current-hash",
    })
    _sandbox_pass(s)
    assert "Verify Code" in _blocked(_publish, patched, s)


def test_native_approval_flags_on_full_history_source_block_publish(patched):
    s = _strategy(GENERATE_ONLY)
    _verify(patched, s)
    _sandbox_pass(s)
    s.parameters["live_incremental_enabled"] = True
    assert "approval flags" in _blocked(_publish, patched, s)


# 4
@pytest.mark.parametrize("flag", ["native_incremental_required", "live_incremental_required"])
def test_generate_only_with_native_required_flag_blocks(patched, flag):
    s = _strategy(GENERATE_ONLY)
    _verify(patched, s)          # passes as FULL_HISTORY_ONLY first
    _sandbox_pass(s)
    s.parameters[flag] = True    # requirement added afterwards (not hash-relevant)
    assert "explicitly required" in _blocked(_publish, patched, s)
    # And Verify Code itself fails once the requirement is set.
    data = _verify(patched, s)
    assert data["validation_ok"] is False


# 5
def test_unsafe_source_blocks_verify_and_publish(patched):
    s = _strategy(UNSAFE)
    data = _verify(patched, s)
    assert data["validation_ok"] is False and data["syntax_ok"] is False
    # Even with forged evidence for the current hash, the source is re-checked.
    params = s.parameters
    m._set_workflow_state(params, validation={
        "ok": True, "execution_mode": "FULL_HISTORY_ONLY", "native_incremental_status": "NOT_READY",
        "source_hash": m._strategy_hash_from_params(params),
    })
    params["live_incremental_contract"] = {"execution_mode": "FULL_HISTORY_ONLY", "native_status": "NOT_READY"}
    _sandbox_pass(s)
    assert "security" in _blocked(_publish, patched, s)


# 6
def test_invalid_python_blocks_verify_and_publish(patched):
    s = _strategy(INVALID_PYTHON)
    data = _verify(patched, s)
    assert data["validation_ok"] is False and data["syntax_ok"] is False
    _sandbox_pass(s)
    _blocked(_publish, patched, s)


# 7
def test_native_strategy_keeps_existing_requirements(patched):
    s = _strategy(NATIVE)
    data = _verify(patched, s)
    assert data["incremental_compatible"] is True and "execution_mode" not in data
    assert data["incremental_contract"]["activation_status"] == "extended_parity_required"
    assert all(s.parameters[f] is False for f in NATIVE_FLAGS)  # verify never approves
    assert "Sandbox" in _blocked(_publish, patched, s)
    _sandbox_pass(s)
    _publish(patched, s)
    assert s.visibility == m.PUBLIC_VISIBILITY


def test_native_gate_without_full_history_option_is_unchanged():
    s = _strategy(GENERATE_ONLY)
    detail = _blocked(m._ensure_publish_gate, s.parameters)
    assert "not native incremental compatible" in detail


# 8
def test_full_history_only_never_enables_native_execution(patched):
    s = _strategy(GENERATE_ONLY, live_incremental_enabled=True, live_incremental_parity_verified=True,
                  live_incremental_approved_source_sha256="stale")
    _verify(patched, s)
    _sandbox_pass(s)
    _publish(patched, s)
    params = s.parameters
    assert all(params[f] is False for f in NATIVE_FLAGS)
    assert "live_incremental_approved_source_sha256" not in params
    assert "live_incremental_extended_parity_report" not in params
    cls = load_dynamic_strategy_class(GENERATE_ONLY)
    assert is_opted_in(cls, params, global_enabled=True) is False


# 9
def test_private_deployment_keeps_native_requirement(patched):
    s = _strategy(GENERATE_ONLY)
    _verify(patched, s)
    _sandbox_pass(s)
    before = copy.deepcopy(s.parameters)
    patched["strategy"] = s
    with pytest.raises(HTTPException) as exc:
        asyncio.run(m.deploy_private_strategy("sid", admin_user={"user_id": "u"}, db=FakeDB()))
    assert "not native incremental compatible" in str(exc.value.detail)
    assert s.lifecycle_status != "PRIVATE_DEPLOYED" and s.parameters == before


# 10
@pytest.mark.parametrize("instrument", ["XAUUSD.X", "NAS100.X", "NAS100"])
def test_required_adapter_instruments_stay_fail_closed(patched, instrument):
    s = _strategy(GENERATE_ONLY)
    _verify(patched, s)
    _sandbox_pass(s)
    _publish(patched, s)
    native = is_opted_in(load_dynamic_strategy_class(GENERATE_ONLY), s.parameters, global_enabled=True)
    settings = SimpleNamespace(live_incremental_require_adapter_instruments="XAUUSD,XAUUSD.X,NAS100,USTECH",
                               live_incremental_no_live_full_history=False)
    assert adapter_required_hold(settings, mode="LIVE", instrument=instrument,
                                 execute=True, incremental_selected=native) is True

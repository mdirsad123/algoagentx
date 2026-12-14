"""AC-4A: global new-order kill switch hardening, risk-settings validation and the Trading
Operations overview.

Static tests always run. PostgreSQL tests run only when USER_STRATEGY_TEST_DATABASE_URL (or
FEATURE_ACCESS_TEST_DATABASE_URL) points at a DISPOSABLE database; each test builds and drops its
own schema. No broker is ever called: adapters are replaced by recorders that fail the test if used.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException

from app.api.v1 import admin_live, admin_live_settings as als
from app.services.live import execution_engine as ee
from app.services.live import trading_safety as ts
from app.services.live_trading import final_qa_service as qa

DB_URL = os.getenv("USER_STRATEGY_TEST_DATABASE_URL") or os.getenv("FEATURE_ACCESS_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="USER_STRATEGY_TEST_DATABASE_URL not set")


def run(coro):
    return asyncio.run(coro)


class _Result:
    def __init__(self, value=None):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalar(self):
        return self.value

    def scalars(self):
        return SimpleNamespace(all=lambda: [] if self.value is None else list(self.value))


class _DB:
    """Minimal async session: returns queued results, records adds, can be told to fail."""

    def __init__(self, results=(), fail=False):
        self.results = list(results)
        self.fail = fail
        self.added = []
        self.queries = 0

    async def execute(self, *_a, **_k):
        self.queries += 1
        if self.fail:
            raise RuntimeError("database unavailable")
        return self.results.pop(0) if self.results else _Result(None)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        return None

    @property
    def is_active(self):
        return True


def _platform(kill=False):
    return SimpleNamespace(global_kill_switch=kill, paper_trading_enabled=True, demo_trading_enabled=True,
                           live_trading_enabled=False, max_global_demo_orders_per_day=None, max_user_demo_orders_per_day=None)


def _deployment(**kw):
    base = dict(id=uuid.uuid4(), user_id=uuid.uuid4(), mode="PAPER", status="RUNNING", auto_trade_enabled=True,
                broker_account_id=None, account_policy_type="STANDARD")
    base.update(kw)
    return SimpleNamespace(**base)


def _signal(kind):
    return SimpleNamespace(id=uuid.uuid4(), signal_type=kind, candle_time=datetime.now(timezone.utc), source="ENGINE",
                           trace_id=None, raw_payload={}, status="RECEIVED", rejection_reason=None, price=Decimal("100"))


def _switch(monkeypatch, state):
    """state: True/False, or an Exception instance to simulate an unreadable switch."""
    async def read(db):
        if isinstance(state, Exception):
            raise state
        return state

    async def settings_row(db):
        return _platform(kill=bool(state is True))

    monkeypatch.setattr(ts, "read_kill_switch_state", read)
    monkeypatch.setattr(ts, "get_platform_trading_settings", settings_row)


# ---------------------------------------------------------------- gate semantics (static)

def test_gate_blocks_when_on_and_allows_when_off(monkeypatch):
    _switch(monkeypatch, True)
    decision = run(ts.check_new_order_gate(_DB()))
    assert not decision.allowed and "kill switch is ON" in decision.reason
    _switch(monkeypatch, False)
    assert run(ts.check_new_order_gate(_DB())).allowed


def test_gate_fails_safe_when_state_cannot_be_verified():
    # Real read_kill_switch_state against a session whose query raises.
    decision = run(ts.check_new_order_gate(_DB(fail=True)))
    assert not decision.allowed and decision.reason == ts.KILL_SWITCH_UNVERIFIED_REASON


def test_missing_settings_row_means_platform_default_off():
    assert run(ts.read_kill_switch_state(_DB([_Result(None)]))) is False
    assert run(ts.read_kill_switch_state(_DB([_Result(True)]))) is True


@pytest.mark.parametrize("kind", ["BUY", "SELL"])
def test_new_entries_are_blocked_by_execution_safety(monkeypatch, kind):
    _switch(monkeypatch, True)
    decision = run(ts.check_execution_safety(_DB(), _deployment(), _signal(kind)))
    assert not decision.allowed and "kill switch" in decision.reason.lower()


def test_exit_close_is_not_blocked_by_the_kill_switch(monkeypatch):
    _switch(monkeypatch, True)
    decision = run(ts.check_execution_safety(_DB(), _deployment(), _signal("EXIT")))
    assert decision.allowed  # risk-reducing close keeps every OTHER existing check


def test_exit_still_obeys_the_other_existing_checks(monkeypatch):
    _switch(monkeypatch, True)
    paused = run(ts.check_execution_safety(_DB(), _deployment(status="PAUSED"), _signal("EXIT")))
    assert not paused.allowed and paused.reason == "Deployment is PAUSED"


def test_unverifiable_switch_blocks_entries_but_not_exits(monkeypatch):
    _switch(monkeypatch, RuntimeError("db down"))
    assert not run(ts.check_execution_safety(_DB(), _deployment(), _signal("BUY"))).allowed
    assert run(ts.check_execution_safety(_DB(), _deployment(), _signal("EXIT"))).allowed


def test_start_blocked_but_runner_keeps_evaluating_in_close_only_mode(monkeypatch):
    """Deployment start stays blocked. The auto runner keeps evaluating while the switch is ON
    (risk_reducing=True still honours the PAPER/DEMO platform flags) so EXITs and reversal closes
    can run; new entries are refused inside execute_signal."""
    _switch(monkeypatch, True)
    assert not run(ts.check_platform_mode_allowed(_DB(), "DEMO")).allowed
    assert run(ts.check_platform_mode_allowed(_DB(), "DEMO", risk_reducing=True)).allowed
    from app.api.v1 import live_deployments
    from app.services.live import auto_runner_service

    assert "check_platform_mode_allowed(db, row.mode)" in inspect.getsource(live_deployments.start_deployment)
    src = inspect.getsource(auto_runner_service)
    assert 'check_platform_mode_allowed(db, str(deployment.mode or ""), risk_reducing=True)' in src
    assert "global_kill_switch" not in src  # no cycle-wide skip any more


def test_runner_still_honours_disabled_demo_trading(monkeypatch):
    async def read(db):
        return True

    async def settings_row(db):
        return SimpleNamespace(**{**vars(_platform(kill=True)), "demo_trading_enabled": False})

    monkeypatch.setattr(ts, "read_kill_switch_state", read)
    monkeypatch.setattr(ts, "get_platform_trading_settings", settings_row)
    assert not run(ts.check_platform_mode_allowed(_DB(), "DEMO", risk_reducing=True)).allowed


# ---------------------------------------------------------------- engine / worker entry points (static)

class _Trace:
    async def mark(self, *a, **k):
        return None


def test_engine_worker_path_rejects_entry_without_reaching_a_broker(monkeypatch):
    """execute_signal is the shared path for the strategy runner, reconcile worker, webhooks and
    manual signals; with the switch ON the signal is rejected before any adapter call."""
    _switch(monkeypatch, True)
    monkeypatch.setattr(ee, "_trace_service", lambda: _Trace())

    def adapter_forbidden(*a, **k):
        raise AssertionError("broker adapter must not be reached")

    monkeypatch.setattr(ee, "get_broker_adapter", adapter_forbidden)
    db, dep, sig = _DB(), _deployment(mode="DEMO", broker_account_id=None), _signal("BUY")
    assert run(ee._execute_signal_for_account_inner(db, dep, sig)) is None
    assert sig.status == "REJECTED" and "kill switch" in sig.rejection_reason.lower()
    assert any(getattr(x, "event_type", "") == "SAFETY_REJECTED" for x in db.added)


def test_copy_recovery_worker_dispatches_nothing_while_switch_on(monkeypatch):
    monkeypatch.setattr(ee.settings, "live_copy_trading_enabled", True, raising=False)
    dep = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), status="RUNNING", auto_trade_enabled=True,
                          copy_trading_enabled=True, account_policy_type="STANDARD", broker_account_id=uuid.uuid4())

    async def gate_closed(db):
        return ts.SafetyDecision(False, ts.KILL_SWITCH_ON_REASON)

    monkeypatch.setattr(ee, "check_new_order_gate", gate_closed)
    sessions = []

    @contextlib.asynccontextmanager
    async def session():
        db = _DB([_Result(dep)])
        sessions.append(db)
        yield db

    async def forbidden(**kw):
        raise AssertionError("no copy account may be dispatched")

    monkeypatch.setattr(ee, "async_session", session)
    monkeypatch.setattr(ee, "_dispatch_copy_account", forbidden)
    counts = run(ee.dispatch_confirmed_copy_orders(dep.id))
    assert counts == {"eligible": 0, "submitted": 0, "skipped": 0, "errors": 0}
    assert sessions[0].queries == 1  # stopped right after loading the deployment


def test_copy_accounts_share_the_gated_execution_path():
    src = inspect.getsource(ee._dispatch_copy_account)
    # `executor` is a test-only seam; production callers never pass it -> check_execution_safety -> kill switch
    assert "(executor or _execute_signal_for_account)(copy_db, target, copy_signal)" in src
    assert inspect.signature(ee._dispatch_copy_account).parameters["executor"].default is None


def test_demo_micro_order_qa_path_is_gated(monkeypatch):
    async def gate_closed(db):
        return ts.SafetyDecision(False, ts.KILL_SWITCH_ON_REASON)

    monkeypatch.setattr(qa, "check_new_order_gate", gate_closed)
    monkeypatch.setattr(qa, "get_broker_adapter", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no broker call")))
    dep = _deployment(mode="DEMO", broker_account_id=uuid.uuid4())
    with pytest.raises(ValueError, match="kill switch"):
        run(qa.run_demo_micro_order_test(_DB(), dep, confirm_demo_micro_order=True))


def test_close_and_reconcile_paths_do_not_consult_the_switch():
    """Monitoring, reconciliation and risk-reducing closes stay available."""
    from app.services.live import live_partial_exit_service, position_service

    for module in (live_partial_exit_service, position_service):
        assert "kill_switch" not in inspect.getsource(module) and "check_new_order_gate" not in inspect.getsource(module)
    for fn in (ee._execute_demo_close, ee._execute_ctrader_close, ee._execute_upstox_close):
        src = inspect.getsource(fn)
        assert "check_new_order_gate" not in src and "kill_switch" not in src


def test_strategy_and_execution_calculations_untouched():
    """Regression guard: the kill-switch work added only the gate calls listed here."""
    src = inspect.getsource(ee)
    # import + reversal close-only detection + pre-entry gate + copy recovery dispatcher
    assert src.count("check_new_order_gate") == 4
    from app.services.live import risk_manager

    assert "kill_switch" not in inspect.getsource(risk_manager)


def test_readiness_still_honours_the_switch():
    # live_approval_service was removed in final QA: it imported the deleted LiveTradingApproval
    # model and was never mounted. Readiness remains the user-facing pre-start check.
    from app.services.live_trading import readiness_service

    assert "global_kill_switch_off" in inspect.getsource(readiness_service)


# ---------------------------------------------------------------- admin API contract (static)

def _route(router, path, method):
    return next(r for r in router.routes if r.path == path and method in r.methods)


@pytest.mark.parametrize("path,method", [("/kill-switch/on", "POST"), ("/kill-switch/off", "POST"), ("/kill-switch", "GET"), ("", "PATCH"), ("", "GET")])
def test_kill_switch_routes_require_admin(path, method):
    from app.core.dependencies import get_admin_user

    deps = [d.call for d in _route(als.router, path, method).dependant.dependencies]
    assert get_admin_user in deps


def test_overview_route_requires_admin():
    from app.core.dependencies import get_admin_user

    deps = [d.call for d in _route(admin_live.router, "/operations-overview", "GET").dependant.dependencies]
    assert get_admin_user in deps


@pytest.mark.parametrize("payload", [
    {"confirmation": "ACTIVATE KILL SWITCH"},                       # no reason
    {"confirmation": "ACTIVATE KILL SWITCH", "reason": "   short  "},  # too short after trimming
    {"reason": "Broker outage at provider X"},                       # no confirmation
])
def test_kill_switch_payload_requires_reason_and_confirmation(payload):
    with pytest.raises(Exception):
        als.KillSwitchActionIn(**payload)


@pytest.mark.parametrize("field,value", [("max_global_demo_orders_per_day", -1), ("max_user_demo_orders_per_day", 100_001),
                                         ("min_broker_sync_interval_seconds", 2)])
def test_platform_risk_settings_hard_limits(field, value):
    with pytest.raises(Exception):
        als.PlatformTradingSettingsIn(**{field: value})


def test_risk_controls_listed_are_only_those_enforced():
    from app.services.live_trading.operations_overview import RISK_CONTROLS

    supported = {c["key"] for c in RISK_CONTROLS if c["supported"]}
    assert supported == {"risk_per_trade", "max_daily_loss", "max_open_positions", "max_trades_per_day",
                         "max_global_demo_orders_per_day", "max_user_demo_orders_per_day"}
    assert {c["key"] for c in RISK_CONTROLS if not c["supported"]} == {"max_exposure", "instrument_restrictions"}
    # The documented hard limit matches the existing server-side validator.
    from app.api.v1.live_deployments import _validate_safe_deployment_values

    with pytest.raises(HTTPException):
        _validate_safe_deployment_values({"risk_per_trade": Decimal("0.11")})
    _validate_safe_deployment_values({"risk_per_trade": Decimal("0.10")})


# ---------------------------------------------------------------- PostgreSQL

def _no_fk_metadata():
    from sqlalchemy import ForeignKeyConstraint, MetaData

    from app.db.base import Base

    metadata = MetaData()
    for table in Base.metadata.sorted_tables:
        copy = table.to_metadata(metadata)
        for fk in [c for c in copy.constraints if isinstance(c, ForeignKeyConstraint)]:
            copy.constraints.discard(fk)
        for column in copy.columns:
            column.foreign_keys.clear()
    return metadata


def _admin(fresh=True):
    return {"user_id": str(ADMIN_ID), "role": "admin", "mfa": True, "mfa_at": time.time() - (10 if fresh else 10**6)}


ADMIN_ID = uuid.uuid4()
ON = {"confirmation": "ACTIVATE KILL SWITCH", "reason": "Broker outage reported by provider"}
OFF = {"confirmation": "DEACTIVATE KILL SWITCH", "reason": "Provider confirmed the outage is resolved"}


@pytest_asyncio.fixture
async def pg():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.main  # noqa: F401

    schema = f"ac4a_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_no_fk_metadata().create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield Session
    finally:
        await engine.dispose()
        async with admin_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin_engine.dispose()


async def _on(Session, payload=ON, user=None):
    async with Session() as db:
        return await als.kill_switch_on(als.KillSwitchActionIn(**payload), db=db, current_user=user or _admin())


async def _off(Session, payload=OFF, user=None):
    async with Session() as db:
        return await als.kill_switch_off(als.KillSwitchActionIn(**payload), db=db, current_user=user or _admin())


def _body(response):
    if isinstance(response, dict):
        return response["data"]
    import json

    return json.loads(response.body)["data"]


@requires_pg
@pytest.mark.asyncio
async def test_pg_activation_requires_recent_mfa_and_exact_confirmation(pg):
    with pytest.raises(HTTPException) as stale:
        await _on(pg, user=_admin(fresh=False))
    assert stale.value.status_code == 403 and stale.value.detail["code"] == "ADMIN_REAUTH_REQUIRED"
    with pytest.raises(HTTPException) as wrong:
        await _on(pg, payload={**ON, "confirmation": "yes"})
    assert wrong.value.status_code == 400
    async with pg() as db:
        assert await ts.read_kill_switch_state(db) is False


@requires_pg
@pytest.mark.asyncio
async def test_pg_activation_and_deactivation_are_audited_with_reason(pg):
    data = _body(await _on(pg))
    assert data["global_kill_switch"] is True and data["kill_switch"]["state"] == "ACTIVE"
    assert data["kill_switch"]["reason"] == ON["reason"]
    with pytest.raises(HTTPException) as again:
        await _on(pg)
    assert again.value.status_code == 409
    _body(await _off(pg))
    async with pg() as db:
        status = _body(await als.get_kill_switch(limit=10, db=db, current_user=_admin()))
        from app.services.support_kb.audit import verify_chain

        chain = await verify_chain(db)
    assert status["state"] == "INACTIVE" and status["reason"] == OFF["reason"]
    assert [h["action"] for h in status["history"]] == ["live.kill_switch.deactivate", "live.kill_switch.activate"]
    assert all(h["actor_id"] == str(ADMIN_ID) for h in status["history"])
    assert chain["ok"] is True and chain["checked"] == 2  # hash-chained, append-only audit


@requires_pg
@pytest.mark.asyncio
async def test_pg_patch_cannot_toggle_the_switch_but_accepts_current_value(pg):
    async with pg() as db:
        with pytest.raises(HTTPException) as blocked:
            await als.update_live_settings(als.PlatformTradingSettingsIn(global_kill_switch=True), db=db, current_user=_admin())
    assert blocked.value.status_code == 409
    async with pg() as db:
        data = _body(await als.update_live_settings(
            als.PlatformTradingSettingsIn(global_kill_switch=False, max_global_demo_orders_per_day=50), db=db, current_user=_admin()))
    assert data["global_kill_switch"] is False and data["max_global_demo_orders_per_day"] == 50


@requires_pg
@pytest.mark.asyncio
async def test_pg_invalid_risk_configuration_is_rejected(pg):
    async with pg() as db:
        with pytest.raises(HTTPException) as caps:
            await als.update_live_settings(als.PlatformTradingSettingsIn(max_global_demo_orders_per_day=10, max_user_demo_orders_per_day=11), db=db, current_user=_admin())
    assert caps.value.status_code == 422
    async with pg() as db:
        with pytest.raises(HTTPException) as interval:
            await als.update_live_settings(als.PlatformTradingSettingsIn(min_broker_sync_interval_seconds=200, max_broker_sync_interval_seconds=100), db=db, current_user=_admin())
    assert interval.value.status_code == 422
    async with pg() as db:
        row = await ts.get_platform_trading_settings(db)
        assert row.max_global_demo_orders_per_day is None  # nothing partially saved


@requires_pg
@pytest.mark.asyncio
async def test_pg_concurrent_activations_produce_one_change_and_one_audit(pg):
    async with pg() as db:  # the settings row exists on every installed platform
        await ts.get_platform_trading_settings(db)
        await db.commit()
    results = await asyncio.gather(_on(pg), _on(pg), _on(pg), return_exceptions=True)
    ok = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, HTTPException) and r.status_code == 409]
    assert len(ok) == 1 and len(conflicts) == 2
    async with pg() as db:
        status = _body(await als.get_kill_switch(limit=10, db=db, current_user=_admin()))
    assert [h["action"] for h in status["history"]] == ["live.kill_switch.activate"]


@requires_pg
@pytest.mark.asyncio
async def test_pg_in_flight_worker_session_sees_activation_without_reload(pg):
    """A worker session that already loaded the settings row (OFF) must not submit after an
    admin activates the switch from another session."""
    async with pg() as worker:
        cached = await ts.get_platform_trading_settings(worker)
        await worker.commit()
        assert cached.global_kill_switch is False
        assert (await ts.check_new_order_gate(worker)).allowed
        await _on(pg)
        decision = await ts.check_new_order_gate(worker)
        assert not decision.allowed and decision.reason == ts.KILL_SWITCH_ON_REASON
        dep = _deployment(mode="PAPER")
        assert not (await ts.check_execution_safety(worker, dep, _signal("BUY"))).allowed


@requires_pg
@pytest.mark.asyncio
async def test_pg_activation_leaves_open_positions_and_orders_untouched(pg):
    from sqlalchemy import select

    from app.db.models import LiveOrder, LivePosition

    dep_id, user_id = uuid.uuid4(), uuid.uuid4()
    async with pg() as db:
        db.add(LivePosition(deployment_id=dep_id, user_id=user_id, symbol="XAUUSD", side="LONG", qty=Decimal("0.1"), avg_entry_price=Decimal("2000")))
        db.add(LiveOrder(deployment_id=dep_id, user_id=user_id, symbol="XAUUSD", side="BUY", qty=Decimal("0.1"), status="PLACED"))
        await db.commit()
    data = _body(await _on(pg))
    assert data["kill_switch"]["in_flight_orders"] == 1  # reported, not cancelled
    async with pg() as db:
        position = (await db.execute(select(LivePosition))).scalar_one()
        order = (await db.execute(select(LiveOrder))).scalar_one()
    assert position.status == "OPEN" and position.closed_at is None and order.status == "PLACED"


@requires_pg
@pytest.mark.asyncio
async def test_pg_operations_overview_reports_real_counts(pg, monkeypatch):
    from app.db.models import BrokerAccount, LiveExecutionTrace, LiveOrder, LivePosition, LiveTradeLog, StrategyDeployment
    from app.services.live_trading import operations_overview as ov

    async def no_workers():
        return {"available": False, "reason": "Redis is not available; worker heartbeats cannot be read.", "roles": {}}

    monkeypatch.setattr(ov, "_workers", no_workers)
    now = datetime.now(timezone.utc)
    user = uuid.uuid4()
    async with pg() as db:
        ok_broker = BrokerAccount(user_id=user, account_label="A", status="CONNECTED")
        bad_broker = BrokerAccount(user_id=user, account_label="B", status="ERROR")
        db.add_all([ok_broker, bad_broker])
        await db.flush()
        running = StrategyDeployment(user_id=user, strategy_id="s", name="d1", instrument="XAUUSD", timeframe="M5", mode="DEMO", status="RUNNING",
                                     auto_runner_enabled=True, last_runner_at=now - timedelta(minutes=10), broker_account_id=bad_broker.id,
                                     copy_trading_enabled=True, runner_error_count=2)
        fresh = StrategyDeployment(user_id=user, strategy_id="s", name="d2", instrument="NAS100", timeframe="M5", mode="DEMO", status="RUNNING",
                                   auto_runner_enabled=True, last_runner_at=now, broker_account_id=ok_broker.id)
        paused = StrategyDeployment(user_id=user, strategy_id="s", name="d3", instrument="NAS100", timeframe="M5", mode="DEMO", status="PAUSED")
        db.add_all([running, fresh, paused])
        await db.flush()
        for status in ("FILLED", "FILLED", "PLACED", "ERROR", "REJECTED", "WEIRD"):
            db.add(LiveOrder(deployment_id=running.id, user_id=user, symbol="XAUUSD", side="BUY", qty=Decimal("1"), status=status))
        db.add(LivePosition(deployment_id=running.id, user_id=user, symbol="XAUUSD", side="LONG", qty=Decimal("1"),
                            avg_entry_price=Decimal("1"), unrealized_pnl=Decimal("12.5")))
        db.add(LiveTradeLog(deployment_id=running.id, user_id=user, event_type="COPY_ACCOUNT_ERROR", message="margin"))
        db.add(LiveTradeLog(deployment_id=running.id, user_id=user, event_type="COPY_ACCOUNT_RESULT", message="ok"))
        db.add(LiveExecutionTrace(trace_id="t1", deployment_id=running.id, candle_open_time=now, expected_close_at=now, symbol="XAUUSD",
                                  timeframe="M5", t0_expected_close_at=now - timedelta(seconds=2), t9_execution_started_at=now - timedelta(milliseconds=400),
                                  t13_broker_order_accepted_at=now))
        await db.commit()
    async with pg() as db:
        data = _body(await admin_live.get_trading_operations_overview(db=db, current_user=_admin()))
    assert data["kill_switch"] == {"verified": True, "active": False}
    assert data["deployments"]["active"] == 2 and data["deployments"]["paused"] == 1
    assert data["runner_health"]["runner_stale"] == 1 and data["runner_health"]["runner_errors"] == 1
    assert data["runner_health"]["workers"]["available"] is False  # unknown is reported, never invented
    assert data["brokers"]["connected"] == 1 and data["brokers"]["used_by_running_not_connected"] == 1
    assert data["positions"]["open"] == 1 and data["positions"]["unrealized_pnl"] == 12.5
    orders = data["orders"]
    assert (orders["successful"], orders["pending"], orders["failed"], orders["rejected"], orders["other"]) == (2, 1, 1, 1, 1)
    assert orders["pending_confirmations"]["awaiting_broker_confirmation"] == 1
    latency = data["execution_latency"]
    assert latency["samples"] == 1 and latency["execution_to_broker_accept_ms"]["avg"] == pytest.approx(400, abs=1)
    copy = data["copy_trading"]
    assert copy["deployments_enabled"] == 1 and copy["failures"] == 1 and copy["account_results"] == 1
    assert copy["recent_failures"][0]["message"] == "margin"


@requires_pg
@pytest.mark.asyncio
async def test_pg_overview_on_empty_platform_has_no_fabricated_values(pg, monkeypatch):
    from app.services.live_trading import operations_overview as ov

    async def no_workers():
        return {"available": False, "reason": "x", "roles": {}}

    monkeypatch.setattr(ov, "_workers", no_workers)
    async with pg() as db:
        data = _body(await admin_live.get_trading_operations_overview(db=db, current_user=_admin()))
    assert data["orders"]["total"] == 0 and data["positions"]["open"] == 0
    assert data["execution_latency"]["samples"] == 0
    assert data["execution_latency"]["execution_to_broker_accept_ms"] == {"avg": None, "p95": None, "max": None}


# ---------------------------------------------------------------- CLOSE_ONLY execution (PostgreSQL + mocked broker)


class _FakeAdapter:
    """Broker double: confirms closes as FILLED; any new order fails the test."""

    def __init__(self):
        self.closes, self.entries = [], []

    async def close_position(self, ref, side, qty):
        self.closes.append((ref, side, qty))
        return SimpleNamespace(success=True, broker_order_id=f"close-{len(self.closes)}", executed_price=Decimal("2001"),
                               status="FILLED", raw_response={}, message=None, filled_qty=qty, volume=qty)

    async def place_market_order(self, request):
        self.entries.append(request)
        raise AssertionError("no new order may reach the broker while the kill switch is ON")


async def _close_only_world(Session, *, kill_switch, position_side="LONG"):
    from app.db.models import BrokerAccount, LivePosition, PlatformTradingSettings, StrategyDeployment, User

    user = uuid.uuid4()
    async with Session() as db:
        db.add(User(id=user, email=f"{user.hex}@x.io", password_hash="h", role="user"))
        db.add(PlatformTradingSettings(global_kill_switch=kill_switch, paper_trading_enabled=True, demo_trading_enabled=True))
        broker = BrokerAccount(user_id=user, account_label="demo", status="CONNECTED", mode="DEMO")
        db.add(broker)
        await db.flush()
        dep = StrategyDeployment(user_id=user, strategy_id="s", name="d", instrument="XAUUSD", timeframe="M5", mode="DEMO",
                                 status="RUNNING", auto_trade_enabled=True, allow_short=True, max_open_positions=1,
                                 broker_account_id=broker.id)
        db.add(dep)
        await db.flush()
        if position_side:
            db.add(LivePosition(deployment_id=dep.id, user_id=user, broker_account_id=broker.id, symbol="XAUUSD",
                                side=position_side, qty=Decimal("0.10"), avg_entry_price=Decimal("2000"),
                                broker_position_id="P-1"))
        await db.commit()
        return dep.id, user


async def _fire(Session, monkeypatch, dep_id, user, kind, adapter, *, entries=None):
    from sqlalchemy import select

    from app.db.models import LiveSignal, StrategyDeployment

    monkeypatch.setattr(ee, "_trace_service", lambda: _Trace())
    monkeypatch.setattr(ee, "get_broker_adapter", lambda *a, **k: adapter)

    async def no_sync(*a, **k):
        return {}

    monkeypatch.setattr(ee, "sync_deployment_broker_state", no_sync)
    # Entry functions record instead of trading: the switch-OFF control proves they WOULD run.
    record = entries if entries is not None else []

    async def entry_spy(*a, **k):
        record.append(a[3] if len(a) > 3 else k)
        return None

    for name in ("_execute_demo_entry", "_execute_ctrader_entry", "_execute_upstox_entry"):
        monkeypatch.setattr(ee, name, entry_spy)
    async with Session() as db:
        dep = (await db.execute(select(StrategyDeployment).where(StrategyDeployment.id == dep_id))).scalar_one()
        sig = LiveSignal(deployment_id=dep_id, user_id=user, strategy_id="s", timeframe="M5", symbol="XAUUSD", signal_type=kind, price=Decimal("2001"),
                         candle_time=datetime.now(timezone.utc), source="ENGINE", status="RECEIVED", raw_payload={})
        db.add(sig)
        await db.flush()
        order = await ee._execute_signal_for_account_inner(db, dep, sig)
        await db.commit()
        return order, sig, record


async def _state(Session, dep_id):
    from sqlalchemy import select

    from app.db.models import LiveOrder, LivePosition, LiveTradeLog

    async with Session() as db:
        positions = (await db.execute(select(LivePosition).where(LivePosition.deployment_id == dep_id))).scalars().all()
        orders = (await db.execute(select(LiveOrder).where(LiveOrder.deployment_id == dep_id))).scalars().all()
        events = [r.event_type for r in (await db.execute(select(LiveTradeLog).where(LiveTradeLog.deployment_id == dep_id))).scalars().all()]
    return positions, orders, events


@requires_pg
@pytest.mark.asyncio
async def test_pg_kill_switch_reversal_closes_exposure_but_opens_nothing(pg, monkeypatch):
    from app.services.subscriptions import expiry

    async def entitled(db, deployment):
        return None

    monkeypatch.setattr(expiry, "live_entry_block_reason", entitled)
    dep_id, user = await _close_only_world(pg, kill_switch=True, position_side="LONG")
    adapter = _FakeAdapter()
    order, sig, entries = await _fire(pg, monkeypatch, dep_id, user, "SELL", adapter)
    positions, orders, events = await _state(pg, dep_id)
    assert len(adapter.closes) == 1 and adapter.entries == [] and entries == []
    assert [p.status for p in positions] == ["CLOSED"]  # existing exposure flattened
    assert [o.action for o in orders] == ["FULL_EXIT"] and orders[0].status == "FILLED"
    assert sig.status == "EXECUTED" and "KILL_SWITCH_ENTRY_BLOCKED" in events


@requires_pg
@pytest.mark.asyncio
async def test_pg_kill_switch_exit_signal_still_closes(pg, monkeypatch):
    dep_id, user = await _close_only_world(pg, kill_switch=True, position_side="SHORT")
    adapter = _FakeAdapter()
    await _fire(pg, monkeypatch, dep_id, user, "EXIT", adapter)
    positions, orders, _events = await _state(pg, dep_id)
    assert len(adapter.closes) == 1 and adapter.entries == []
    assert [p.status for p in positions] == ["CLOSED"] and [o.action for o in orders] == ["FULL_EXIT"]


@requires_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("position_side", [None, "LONG"])
async def test_pg_kill_switch_rejects_entries_without_opposite_exposure(pg, monkeypatch, position_side):
    dep_id, user = await _close_only_world(pg, kill_switch=True, position_side=position_side)
    adapter = _FakeAdapter()
    order, sig, entries = await _fire(pg, monkeypatch, dep_id, user, "BUY", adapter)
    positions, orders, events = await _state(pg, dep_id)
    assert order is None and sig.status == "REJECTED" and "kill switch" in sig.rejection_reason.lower()
    assert adapter.closes == [] and adapter.entries == [] and entries == [] and orders == []
    assert all(p.status == "OPEN" for p in positions)  # activation never closes positions by itself
    assert "SAFETY_REJECTED" in events


@requires_pg
@pytest.mark.asyncio
async def test_pg_switch_activated_mid_flight_still_blocks_the_entry(pg, monkeypatch):
    from app.services.subscriptions import expiry

    async def entitled(db, deployment):
        return None

    monkeypatch.setattr(expiry, "live_entry_block_reason", entitled)
    dep_id, user = await _close_only_world(pg, kill_switch=False, position_side="LONG")
    calls = []

    async def gate(db):
        calls.append(1)  # OFF when the signal starts, ON by the time the entry would be sent
        return ts.SafetyDecision(len(calls) == 1, None if len(calls) == 1 else ts.KILL_SWITCH_ON_REASON)

    monkeypatch.setattr(ee, "check_new_order_gate", gate)
    adapter = _FakeAdapter()
    _order, sig, entries = await _fire(pg, monkeypatch, dep_id, user, "SELL", adapter)
    positions, _orders, events = await _state(pg, dep_id)
    assert len(adapter.closes) == 1 and entries == [] and adapter.entries == []
    assert [p.status for p in positions] == ["CLOSED"] and "KILL_SWITCH_ENTRY_BLOCKED" in events


@requires_pg
@pytest.mark.asyncio
async def test_pg_control_switch_off_reversal_proceeds_to_entry(pg, monkeypatch):
    """Control: with the switch OFF the same reversal reaches the entry step, so the gate above is
    what stops new exposure (not an unrelated failure)."""
    from app.services.subscriptions import expiry

    async def entitled(db, deployment):
        return None  # the owner's plan includes Live Trading

    monkeypatch.setattr(expiry, "live_entry_block_reason", entitled)
    dep_id, user = await _close_only_world(pg, kill_switch=False, position_side="LONG")
    adapter = _FakeAdapter()
    _order, _sig, entries = await _fire(pg, monkeypatch, dep_id, user, "SELL", adapter)
    _positions, _orders, events = await _state(pg, dep_id)
    # The control passes the kill-switch gate and reaches the entry stage (order preview/sizing);
    # here it then stops at sizing because the test has no instrument spec, which is unrelated.
    assert len(adapter.closes) == 1 and adapter.entries == []
    assert "ORDER_PREVIEW_BUILT" in events and "KILL_SWITCH_ENTRY_BLOCKED" not in events, ",".join(events)


# ---------------------------------------------------------------- settings singleton (PostgreSQL)


@requires_pg
@pytest.mark.asyncio
async def test_pg_concurrent_first_use_creates_exactly_one_settings_row(pg):
    from sqlalchemy import func, select

    from app.db.models import PlatformTradingSettings

    async def first_use():
        async with pg() as db:
            row = await ts.get_platform_trading_settings(db)
            await asyncio.sleep(0.05)  # hold the transaction open so the racers overlap
            await db.commit()
            return row.id

    ids = await asyncio.gather(*(first_use() for _ in range(8)))
    async with pg() as db:
        count = (await db.execute(select(func.count()).select_from(PlatformTradingSettings))).scalar()
    assert count == 1 and len(set(ids)) == 1  # every API/worker process sees the same row


@requires_pg
@pytest.mark.asyncio
async def test_pg_second_settings_row_is_rejected_by_the_database(pg):
    from sqlalchemy.exc import IntegrityError

    from app.db.models import PlatformTradingSettings

    async with pg() as db:
        await ts.get_platform_trading_settings(db)
        await db.commit()
    async with pg() as db:
        db.add(PlatformTradingSettings(global_kill_switch=False))
        with pytest.raises(IntegrityError):
            await db.flush()


@requires_pg
@pytest.mark.asyncio
async def test_pg_existing_row_is_returned_unchanged(pg):
    from app.db.models import PlatformTradingSettings

    async with pg() as db:
        db.add(PlatformTradingSettings(global_kill_switch=True, demo_trading_enabled=False))
        await db.commit()
    async with pg() as db:
        row = await ts.get_platform_trading_settings(db)
    assert row.global_kill_switch is True and row.demo_trading_enabled is False

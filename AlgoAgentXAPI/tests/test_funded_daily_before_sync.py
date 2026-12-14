"""Daily reset ordering: the new rule day is reconciled before the first post-reset sync.

Production (DEMO 2026-12-12 and 2026-12-13, reset 03:30 UTC): the first deployment sync ran at
03:30:05-11, before initialization_loop reconciled the new rule day (03:30:36-40). The SYNC guard
correctly blocked, but its auto-pause left the deployment PAUSED with auto-trade OFF all day.

Worker ordering uses fakes. Lock/backoff outcomes run on PostgreSQL when
FUNDED_RECON_TEST_DATABASE_URL is set (own schema, dropped afterwards; no existing table is used).
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest

DB_URL = os.getenv("FUNDED_RECON_TEST_DATABASE_URL")
needs_pg = pytest.mark.skipif(not DB_URL, reason="FUNDED_RECON_TEST_DATABASE_URL not set")


# --------------------------------------------------------------------------- worker ordering


async def _run_sync_one(monkeypatch, outcome, broker_code="TRADELOCKER"):
    """Run the real _sync_one up to (and including) the primary sync and record the call order."""
    from app.services.live import funded_initialization_worker as init_worker
    from app.services.live import live_reconcile_worker as worker

    calls = []

    class StopAfterPrimary(BaseException):
        pass

    async def lock(_db, _deployment_id):
        return True

    async def preflight(account_id):
        calls.append("daily")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def sync(_db, _deployment_id):
        calls.append("sync")
        raise StopAfterPrimary

    class Result:
        def scalar_one_or_none(self):
            return None

    monkeypatch.setattr(worker, "try_deployment_xact_lock", lock)
    monkeypatch.setattr(worker, "sync_deployment_broker_state", sync)
    monkeypatch.setattr(init_worker, "reconcile_daily_before_sync", preflight)
    instance = worker.LiveReconcileWorker(object())

    async def due(*_a, **_k):
        return True

    monkeypatch.setattr(instance, "_tradelocker_poll_due", due)

    class DB:
        async def execute(self, _q):
            return Result()

    @asynccontextmanager
    async def session_with_db():
        calls.append("session")
        yield DB()

    monkeypatch.setattr(worker, "async_session", session_with_db)
    result = None
    try:
        result = await instance._sync_one("dep-1", broker_code, "acct-1")
    except StopAfterPrimary:
        pass
    return calls, result


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["DAILY_RECONCILED", "UP_TO_DATE", "BACKOFF", "SYNC_PENDING", "BLOCKED"])
async def test_daily_reconciliation_runs_before_the_sync_transaction_opens(monkeypatch, outcome):
    """Failed/backoff outcomes still sync: the unchanged guard then blocks exactly as before."""
    calls, _ = await _run_sync_one(monkeypatch, outcome)
    assert calls == ["daily", "session", "sync"]


@pytest.mark.asyncio
async def test_sync_is_deferred_while_another_worker_reconciles_the_day(monkeypatch):
    calls, result = await _run_sync_one(monkeypatch, "IN_PROGRESS")
    assert calls == ["daily"]
    assert result["synced"] is False and result["skipped"] == "FUNDED_DAILY_RECONCILIATION_IN_PROGRESS"


@pytest.mark.asyncio
async def test_preflight_error_never_stops_the_normal_sync(monkeypatch):
    calls, _ = await _run_sync_one(monkeypatch, RuntimeError("db unavailable"))
    assert calls == ["daily", "session", "sync"]


@pytest.mark.asyncio
async def test_other_brokers_are_untouched(monkeypatch):
    calls, _ = await _run_sync_one(monkeypatch, "DAILY_RECONCILED", broker_code="MT5")
    assert calls == ["session", "sync"]


# --------------------------------------------------------------------------- claim outcomes on PostgreSQL


@asynccontextmanager
async def _pg(monkeypatch, *, rule_date, qualification=None, status="ACTIVE"):
    from sqlalchemy import Column, MetaData, Table, insert, text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.db.models import BrokerAccount, FundedBrokerAccountState, StrategyDeployment
    from app.services.live import funded_initialization_worker as worker

    schema = f"daily_test_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    meta, tables = MetaData(), {}
    for model in (FundedBrokerAccountState, StrategyDeployment, BrokerAccount):
        tables[model] = None
    for source in FundedBrokerAccountState.metadata.sorted_tables:  # eager joins reach related tables
        # same column names/types, without cross-table constraints
        model = next((m for m in list(tables) if getattr(m, "__table__", None) is source), source)
        tables[model] = Table(source.name, meta, *[Column(c.name, c.type, primary_key=c.primary_key) for c in source.columns])
    async with engine.begin() as conn:
        await conn.run_sync(meta.create_all)
    account_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with engine.begin() as conn:
        await conn.execute(insert(tables[FundedBrokerAccountState]).values(
            id=uuid.uuid4(), broker_account_id=account_id, user_id=uuid.uuid4(), profile_id=uuid.uuid4(),
            phase_number=1, status=status, state_version=1, rule_timezone="UTC", daily_reset_time="00:00",
            daily_rule_date=rule_date, broker_snapshot_at=now - timedelta(minutes=1),
            qualification_json=qualification or {}, updated_at=now))
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    reconciled = []

    async def reconcile(_db, state, _deployment, _broker, at):
        reconciled.append(state.broker_account_id)
        state.daily_rule_date = at.date()
        return {"outcome": "DAILY_RECONCILED"}

    async def ready(_db, **_k):
        return True

    monkeypatch.setattr(worker, "async_session", sessions)
    monkeypatch.setattr(worker, "_reconcile_daily_one", reconcile)
    monkeypatch.setattr(worker, "account_state_schema_ready", ready)
    try:
        yield worker, account_id, sessions, reconciled
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


def _today():
    return datetime.now(timezone.utc).date()


@needs_pg
@pytest.mark.asyncio
async def test_due_rule_day_is_reconciled_once_and_committed(monkeypatch):
    async with _pg(monkeypatch, rule_date=_today() - timedelta(days=1)) as (worker, account, _s, reconciled):
        assert await worker.reconcile_daily_before_sync(account) == "DAILY_RECONCILED"
        assert await worker.reconcile_daily_before_sync(account) == "UP_TO_DATE"  # committed, so nothing is due
        assert await worker.reconcile_daily_before_sync(uuid.uuid4()) == "UP_TO_DATE"  # no funded state
        assert reconciled == [account]


@needs_pg
@pytest.mark.asyncio
async def test_account_locked_by_another_worker_reports_in_progress(monkeypatch):
    from sqlalchemy import select
    from app.db.models import FundedBrokerAccountState

    async with _pg(monkeypatch, rule_date=_today() - timedelta(days=1)) as (worker, account, sessions, reconciled):
        async with sessions() as other:
            await other.execute(select(FundedBrokerAccountState.id).where(
                FundedBrokerAccountState.broker_account_id == account).with_for_update())
            assert await worker.reconcile_daily_before_sync(account) == "IN_PROGRESS"
            await other.rollback()
        assert reconciled == []
        assert await worker.reconcile_daily_before_sync(account) == "DAILY_RECONCILED"


@needs_pg
@pytest.mark.asyncio
async def test_failed_attempt_backoff_is_respected(monkeypatch):
    retry = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    async with _pg(monkeypatch, rule_date=_today() - timedelta(days=1),
                   qualification={"daily_sync": {"next_retry_at": retry}}) as (worker, account, _s, reconciled):
        assert await worker.reconcile_daily_before_sync(account) == "BACKOFF"
        assert reconciled == []


@needs_pg
@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [{"status": "READY"}, {"status": "SYNC_PENDING", "last_attempt_at": -2}])
async def test_retry_time_of_an_earlier_day_never_delays_the_new_day(monkeypatch, stale):
    """14 Dec 2026: the reset clock was corrected, but a wait stored under the old clock kept three accounts
    without a daily baseline (entries blocked) for 5.5 hours after the reset."""
    moment = datetime.now(timezone.utc)
    meta = {**stale, "next_retry_at": (moment + timedelta(hours=5)).isoformat()}
    if "last_attempt_at" in meta:
        meta["last_attempt_at"] = (moment - timedelta(days=2)).isoformat()
    async with _pg(monkeypatch, rule_date=_today() - timedelta(days=1),
                   qualification={"daily_sync": meta}) as (worker, account, _s, reconciled):
        assert await worker.reconcile_daily_before_sync(account) == "DAILY_RECONCILED"
        assert reconciled == [account]


@needs_pg
@pytest.mark.asyncio
async def test_breached_account_is_never_daily_reconciled(monkeypatch):
    async with _pg(monkeypatch, rule_date=_today() - timedelta(days=1), status="BREACHED") as (worker, account, _s, reconciled):
        assert await worker.reconcile_daily_before_sync(account) == "UP_TO_DATE"
        assert reconciled == []

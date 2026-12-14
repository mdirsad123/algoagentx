"""PostgreSQL-backed: the published broker observation is monotonic under concurrent writers.

Runs only when FUNDED_RECON_TEST_DATABASE_URL points at a *disposable* PostgreSQL
(postgresql+asyncpg://...). Every test creates its own schema containing a minimal
broker_accounts table, puts it first on search_path, and drops the schema afterwards,
so no existing table is read or written.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

DB_URL = os.getenv("FUNDED_RECON_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="FUNDED_RECON_TEST_DATABASE_URL not set")


async def _setup():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    schema = f"recon_test_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(DB_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.execute(text(f'CREATE TABLE "{schema}".broker_accounts '
                                "(id uuid PRIMARY KEY, metadata_json jsonb, updated_at timestamptz)"))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    return admin, engine, schema


async def _teardown(admin, engine, schema):
    from sqlalchemy import text
    await engine.dispose()
    async with admin.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin.dispose()


def _snap(at, equity="4628.51"):
    return {"balance": "4628.51", "account_equity": equity, "currency": "USD", "snapshot_at": at.isoformat(),
            "source": "TRADELOCKER_ACCOUNT_STATE"}


async def _stored(engine, account_id):
    from sqlalchemy import text
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT metadata_json FROM broker_accounts WHERE id = :id"),
                                   {"id": account_id})).scalar_one()


@pytest.mark.asyncio
async def test_older_observation_is_rejected_equal_is_idempotent_newer_applies():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.services.live.account_snapshot_service import observation_fingerprint, persist_account_snapshot

    admin, engine, schema = await _setup()
    try:
        account_id = uuid.uuid4()
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO broker_accounts (id, metadata_json) VALUES "
                                    "(:id, '{\"last_test\": {\"balance\": \"1\"}}'::jsonb)"), {"id": account_id})
        t = datetime.now(timezone.utc).replace(microsecond=159878)
        async with AsyncSession(engine) as db:
            assert await persist_account_snapshot(db, account_id, _snap(t)) is True
            await db.commit()
        async with AsyncSession(engine) as db:
            assert await persist_account_snapshot(db, account_id, _snap(t - timedelta(milliseconds=1), "1.00")) is False
            assert await persist_account_snapshot(db, account_id, _snap(t)) is True  # idempotent rewrite
            await db.commit()
        stored = await _stored(engine, account_id)
        assert stored["last_test"] == {"balance": "1"}  # other metadata keys untouched
        assert stored["account_snapshot"]["account_equity"] == "4628.51"
        assert stored["account_snapshot"]["observation_id"] == observation_fingerprint(account_id, t, "4628.51", "4628.51")
        async with AsyncSession(engine) as db:
            assert await persist_account_snapshot(db, account_id, _snap(t + timedelta(microseconds=1), "4600")) is True
            await db.commit()
        assert (await _stored(engine, account_id))["account_snapshot"]["account_equity"] == "4600"
    finally:
        await _teardown(admin, engine, schema)


@pytest.mark.asyncio
async def test_concurrent_workers_cannot_publish_an_older_observation_over_a_newer_one():
    """Worker A holds the row lock with a newer observation; worker B's older write waits, re-checks, and loses."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.services.live.account_snapshot_service import persist_account_snapshot

    admin, engine, schema = await _setup()
    try:
        account_id = uuid.uuid4()
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO broker_accounts (id, metadata_json) VALUES (:id, NULL)"), {"id": account_id})
        newer = datetime.now(timezone.utc)
        older = newer - timedelta(milliseconds=400)
        a, b = AsyncSession(engine), AsyncSession(engine)
        try:
            assert await persist_account_snapshot(a, account_id, _snap(newer, "4620.00")) is True  # row locked by A
            b_task = asyncio.create_task(persist_account_snapshot(b, account_id, _snap(older, "4625.00")))
            await asyncio.sleep(0.3)
            assert not b_task.done()  # B is waiting on A's row lock
            await a.commit()
            assert await asyncio.wait_for(b_task, 5) is False
            await b.commit()
        finally:
            await a.close()
            await b.close()
        assert (await _stored(engine, account_id))["account_snapshot"]["account_equity"] == "4620.00"
    finally:
        await _teardown(admin, engine, schema)

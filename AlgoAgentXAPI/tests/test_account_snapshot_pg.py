"""PostgreSQL-backed regression: account snapshots are stored as JSONB objects.

Runs only when ACCOUNT_SNAPSHOT_TEST_DATABASE_URL points at a disposable
PostgreSQL (postgresql+asyncpg://...). Each test uses a session-local TEMP
table named broker_accounts (pg_temp shadows any real table) inside a
transaction that is rolled back, so no persistent data is touched.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

DB_URL = os.getenv("ACCOUNT_SNAPSHOT_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="ACCOUNT_SNAPSHOT_TEST_DATABASE_URL not set")

# Sanitized values from a stored TradeLocker /state accountDetailsData response.
VERIFIED_STATE = {
    "balance": "4811.52", "projectedBalance": "4806.62", "openNetPnL": "-5.25", "openGrossPnL": "-4.9",
    "todayNet": "-0.35", "todayGross": "0.0", "todayFees": "0.35", "positionsCount": "1",
    "availableFunds": "3528.0805", "todayTradesCount": "1",
}
UNRELATED_META = {"mt5_agent": {"last_heartbeat_at": "2026-12-01T00:00:00+00:00"},
                  "trading_day_timezone": "America/New_York", "last_test": {"balance": "4700"}}


async def _with_temp_table(fn):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    engine = create_async_engine(DB_URL)
    try:
        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                await conn.execute(text(
                    "CREATE TEMP TABLE broker_accounts (id uuid PRIMARY KEY, metadata_json jsonb, "
                    "updated_at timestamptz) ON COMMIT DROP"))
                db = AsyncSession(bind=conn)
                await fn(db, conn)
            finally:
                await trans.rollback()
    finally:
        await engine.dispose()


async def _read(conn, account_id):
    from sqlalchemy import text
    row = (await conn.execute(text(
        "SELECT metadata_json, jsonb_typeof(metadata_json->'account_snapshot') AS kind "
        "FROM broker_accounts WHERE id = :id"), {"id": account_id})).one()
    return row.metadata_json, row.kind


def _snapshot():
    from app.services.brokers.tradelocker import TradeLockerAdapter
    from app.services.live.account_snapshot_service import build_account_snapshot

    now = datetime.now(timezone.utc)
    info = {"connected": True, "balance": Decimal(VERIFIED_STATE["balance"]), "currency": "USD",
            "snapshot_at": now.isoformat(), **TradeLockerAdapter.financial_snapshot(VERIFIED_STATE)}
    return build_account_snapshot(info, provider="TRADELOCKER", now=now)


@pytest.mark.asyncio
async def test_snapshot_is_stored_as_jsonb_object_and_preserves_other_metadata():
    from sqlalchemy import text
    from app.api.v1.live_deployments import _account_financial_view
    from app.services.live.account_snapshot_service import persist_account_snapshot, snapshot_from_metadata

    async def body(db, conn):
        account_id = uuid4()
        await conn.execute(text("INSERT INTO broker_accounts (id, metadata_json) VALUES (:id, CAST(:m AS jsonb))"),
                           {"id": account_id, "m": json.dumps(UNRELATED_META)})
        await persist_account_snapshot(db, account_id, _snapshot())
        meta, kind = await _read(conn, account_id)

        assert kind == "object"
        assert isinstance(meta["account_snapshot"], dict)
        for key, value in UNRELATED_META.items():  # merge left unrelated keys untouched
            assert meta[key] == value

        snap = snapshot_from_metadata(meta)
        assert snap["balance"] == "4811.52"
        assert snap["account_equity"] == "4806.62"          # projectedBalance
        assert snap["open_gross_pnl"] == "-4.9"             # openGrossPnL
        assert snap["today_net_pnl"] == "-0.35"             # todayNet
        assert Decimal(snap["balance"]) + Decimal(snap["open_gross_pnl"]) == Decimal(snap["account_equity"])
        assert Decimal(snap["today_pnl"]) == Decimal("-0.35") + Decimal("-4.9")  # fee counted once

        row = SimpleNamespace(broker_provider=None, broker_code="TRADELOCKER", broker_name="TRADELOCKER")
        view = _account_financial_view(row, meta, {"balance": "4700", "equity": None})
        assert view["equity"] == Decimal("4806.62") and view["balance"] == Decimal("4811.52")
        assert view["account_open_pnl"] == Decimal("-4.9")
        assert view["account_today_realized_pnl"] == Decimal("-0.35")

    await _with_temp_table(body)


@pytest.mark.asyncio
async def test_null_metadata_and_legacy_string_snapshot_are_handled():
    from sqlalchemy import text
    from app.services.live.account_snapshot_service import persist_account_snapshot, snapshot_from_metadata

    async def body(db, conn):
        null_id, legacy_id = uuid4(), uuid4()
        legacy_snap = {"balance": "1", "account_equity": "2", "snapshot_at": "2026-12-01T00:00:00+00:00"}
        legacy_meta = {**UNRELATED_META, "account_snapshot": json.dumps(legacy_snap)}  # old double-encoded form
        await conn.execute(text("INSERT INTO broker_accounts (id, metadata_json) VALUES (:a, NULL), "
                                "(:b, CAST(:m AS jsonb))"), {"a": null_id, "b": legacy_id, "m": json.dumps(legacy_meta)})

        meta, kind = await _read(conn, legacy_id)
        assert kind == "string"                      # what pre-fix rows look like
        assert snapshot_from_metadata(meta) == legacy_snap   # readers still get a dict
        assert snapshot_from_metadata({"account_snapshot": "not json"}) is None
        assert snapshot_from_metadata({"account_snapshot": "[1]"}) is None

        fresh = _snapshot()
        await persist_account_snapshot(db, legacy_id, fresh)
        await persist_account_snapshot(db, null_id, fresh)
        for account_id in (legacy_id, null_id):
            meta, kind = await _read(conn, account_id)
            stored = dict(meta["account_snapshot"])
            # persist stamps the observation identity (account + fingerprint) onto the stored snapshot
            assert stored.pop("broker_account_id") == str(account_id)
            assert stored.pop("observation_id", "").startswith("obs_")
            assert kind == "object" and stored == fresh
        meta, _ = await _read(conn, legacy_id)
        assert all(meta[k] == v for k, v in UNRELATED_META.items())

    await _with_temp_table(body)

"""AC-5: admin customer overview (read-only composition of existing services).

Static tests always run. PostgreSQL tests run only when FEATURE_ACCESS_TEST_DATABASE_URL (or
USER_STRATEGY_TEST_DATABASE_URL) points at a DISPOSABLE database; each test builds and drops its
own schema. Individual feature overrides (grant/block/clear, expiry, reason, history, precedence)
are pre-existing AC-1 behaviour and stay covered by test_ac1_feature_entitlements.py.
"""
from __future__ import annotations

import inspect
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException

from app.api.v1 import admin as admin_api
from app.services import admin_user_overview as overview

DB_URL = os.getenv("FEATURE_ACCESS_TEST_DATABASE_URL") or os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="FEATURE_ACCESS_TEST_DATABASE_URL not set")


# ---------------------------------------------------------------- static

def test_overview_route_is_admin_only():
    from app.core.dependencies import get_admin_user

    route = next(r for r in admin_api.router.routes if getattr(r, "path", "") == "/users/{user_id}/overview")
    assert route.methods == {"GET"}  # read-only: nothing financial is editable here
    assert get_admin_user in [d.call for d in route.dependant.dependencies]


def test_overview_reuses_existing_services_and_never_writes():
    src = inspect.getsource(overview)
    for reused in ("count_backtests_today", "count_active_backtests", "funded_limit_state", "gateway.status",
                   "get_feature_states", "get_user_entitlements", "_get_credit_balance_map"):
        assert reused in src, reused
    for forbidden in ("db.add(", "db.commit(", "update(", "delete(", "add_credits", "deduct", "razorpay", "password_hash",
                      "encrypted_"):
        assert forbidden not in src, forbidden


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


@pytest_asyncio.fixture
async def pg():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.main  # noqa: F401

    schema = f"ac5_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_no_fk_metadata().create_all)
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active boolean DEFAULT true"))
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield Session
    finally:
        await engine.dispose()
        async with admin_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin_engine.dispose()


ADMIN = {"user_id": str(uuid.uuid4()), "role": "admin", "mfa": True}


async def _seed(Session):
    from sqlalchemy import text

    from app.db.models import (CreditTransaction, FundedBacktestRun, PerformanceMetric, Plan, SupportTicket, User,
                               UserCredit, UserFeatureAccess, UserSubscription)
    from app.db.models.backtest_ai_analysis import BacktestAIAnalysis
    from app.db.models.credit_transactions import CreditTransactionType

    now = datetime.now(timezone.utc)
    alice, bob = uuid.uuid4(), uuid.uuid4()
    async with Session() as db:
        db.add_all([
            User(id=alice, email="alice@example.com", password_hash="secret-hash", role="user", email_verified=True,
                 fullname="Alice", last_login_at=now),
            User(id=bob, email="bob@example.com", password_hash="secret-hash", role="user"),
        ])
        plan = Plan(id=uuid.uuid4(), code="PRO", billing_period="MONTHLY", price_inr=0, is_active=True,
                    features={"daily_backtests": 20, "daily_funded_backtests": 4, "max_concurrent_funded_backtests": 2})
        db.add(plan)
        db.add(UserSubscription(id=uuid.uuid4(), user_id=alice, plan_id=plan.id, status="ACTIVE", start_at=now - timedelta(days=5),
                                end_at=now + timedelta(days=25), plan_code_snapshot="PRO", billing_period_snapshot="MONTHLY",
                                razorpay_subscription_id="sub_SECRET", razorpay_customer_id="cust_SECRET"))
        db.add(UserCredit(user_id=alice, balance=42))
        db.add(UserCredit(user_id=bob, balance=7))
        for i, (kind, amount) in enumerate([(CreditTransactionType.CREDIT, 50), (CreditTransactionType.DEBIT, -8)]):
            db.add(CreditTransaction(id=str(uuid.uuid4()), user_id=alice, transaction_type=kind, amount=Decimal(amount),
                                     balance_after=Decimal(50 if i == 0 else 42), description=f"tx{i}",
                                     created_at=now - timedelta(minutes=10 - i)))
        db.add(CreditTransaction(id=str(uuid.uuid4()), user_id=bob, transaction_type=CreditTransactionType.CREDIT,
                                 amount=Decimal(7), balance_after=Decimal(7), description="bob-only"))
        bt_id = str(uuid.uuid4())
        db.add(PerformanceMetric(id=bt_id, user_id=alice, strategy_id="gold", instrument_id=1, timeframe="5m",
                                 status="completed", net_profit=Decimal("12.5"), total_trades=3))
        db.add(PerformanceMetric(id=str(uuid.uuid4()), user_id=bob, strategy_id="nas", instrument_id=2, timeframe="5m", status="completed"))
        snap = {"x": 1}
        db.add(FundedBacktestRun(id=uuid.uuid4(), user_id=alice, profile_id=uuid.uuid4(), strategy_id="gold", instrument_id=1,
                                 timeframe="5m", start_date=date(2026, 1, 1), end_date=date(2026, 2, 1),
                                 initial_capital=Decimal("10000"), status="RUNNING", runtime_config_snapshot=snap,
                                 instrument_spec_snapshot=snap, funded_profile_snapshot=snap, risk_plan_snapshot=snap,
                                 rule_engine_version="t"))
        db.add(SupportTicket(id=uuid.uuid4(), user_id=alice, subject="Login issue", message="help", status="open"))
        db.add(SupportTicket(id=uuid.uuid4(), user_id=bob, subject="bob ticket", message="x", status="open"))
        db.add(BacktestAIAnalysis(id=uuid.uuid4(), user_id=alice, backtest_id=bt_id, status="completed",
                                  prompt_version="v1", input_fingerprint="f", created_at=now))
        # A lapsed temporary grant must not show as effective.
        db.add(UserFeatureAccess(user_id=alice, feature_key="brokers", enabled=True, expires_at=now - timedelta(minutes=1)))
        await db.commit()
        await db.execute(text(
            "INSERT INTO job_status (id, user_id, job_type, status, created_at) VALUES (:id, :uid, 'backtest', 'running', now())"
        ), {"id": str(uuid.uuid4()), "uid": str(alice)})
        await db.commit()
    return alice, bob


async def _overview(Session, user_id):
    from app.services.ai.providers import get_provider_router

    async with Session() as db:
        res = await admin_api.get_admin_user_overview(str(user_id), db=db, current_user=ADMIN, provider_router=get_provider_router())
    return res["data"] if isinstance(res, dict) else res


@requires_pg
@pytest.mark.asyncio
async def test_pg_overview_shows_only_this_customers_data(pg):
    alice, bob = await _seed(pg)
    data = await _overview(pg, alice)

    acct = data["account"]
    assert acct["email"] == "alice@example.com" and acct["email_verified"] is True and acct["is_active"] is True
    sub = data["subscription"]
    assert sub["plan_code"] == "PRO" and sub["active"] is True and sub["end_at"]
    assert len(sub["history"]) == 1 and sub["history"][0]["plan_code"] == "PRO"

    assert data["credits"]["balance"] == 42
    assert [t["description"] for t in data["credits"]["transactions"]] == ["tx1", "tx0"]  # newest first, bob excluded

    std = data["backtests"]["standard"]
    assert std["total"] == 1 and std["recent"][0]["strategy_id"] == "gold" and std["daily_limit"] == 20
    assert std["used_today"] == 1 and std["active"] == 1  # from the same job_status counters the limit uses
    funded = data["backtests"]["funded"]
    assert funded["total"] == 1 and funded["daily_limit"] == 4 and funded["active"] == 1 and funded["used_today"] == 1

    assert len(data["ai"]["recent_analyses"]) == 1
    assert set(data["ai"]["usage"]) == {"backtest_ai_analysis", "support_ai"}

    assert data["support"]["total"] == 1 and data["support"]["recent"][0]["subject"] == "Login issue"
    assert data["feature_access"]["effective_details"]["brokers"]["admin_allowed"] is False  # expired grant ignored

    blob = repr(data)
    for secret in ("secret-hash", "sub_SECRET", "cust_SECRET", "bob-only", "bob ticket"):
        assert secret not in blob, secret


@requires_pg
@pytest.mark.asyncio
async def test_pg_overview_for_new_customer_is_empty_not_invented(pg):
    alice, bob = await _seed(pg)
    data = await _overview(pg, bob)
    assert data["subscription"]["plan_code"] == "FREE" and data["subscription"]["history"] == []
    assert data["backtests"]["funded"]["total"] == 0 and data["ai"]["recent_analyses"] == []
    assert data["credits"]["balance"] == 7


@requires_pg
@pytest.mark.asyncio
async def test_pg_overview_unknown_or_invalid_user(pg):
    with pytest.raises(HTTPException) as missing:
        await _overview(pg, uuid.uuid4())
    assert missing.value.status_code == 404
    with pytest.raises(HTTPException) as bad:
        await _overview(pg, "not-a-uuid")
    assert bad.value.status_code == 400

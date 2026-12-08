"""Phase E: free starter credits, backtest charging, purchases, reports, admin billing.

Static tests always run. PostgreSQL tests run only when PHASE_E_TEST_DATABASE_URL (or
USER_STRATEGY_TEST_DATABASE_URL) points at a DISPOSABLE database. Every test gets its own
random schema built from the ORM models (FKs stripped, as in the Phase D suite).

Payments run in sandbox mode only: Razorpay test credentials generated for the test, the
real razorpay SDK signature utility (offline HMAC), and a fake order/payment API. Nothing
reaches Razorpay; no real purchase is possible. Webhooks are signed with a test secret.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace
import os
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio

from test_user_strategy_backtests import (  # noqa: E402 - shared Phase D harness
    BACKTEST_EXECUTION_DDL,
    RUN_END,
    RUN_START,
    TIMEFRAME,
    _candles,
    _no_fk_metadata,
    paid_export_plan,
)

DB_URL = os.getenv("PHASE_E_TEST_DATABASE_URL") or os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="PHASE_E_TEST_DATABASE_URL not set")

INSUFFICIENT = "Your backtest credits are insufficient."
TEMPLATE_ID = "tpl-ema-crossover"
KEY_ID = "rzp_test_phase_e"
KEY_SECRET = "phase_e_test_key_secret"  # generated for the test; not a real credential
WEBHOOK_SECRET = "phase_e_test_webhook_secret"


# =========================================================================== static

def test_insufficient_message_is_exact_everywhere():
    from app.api.v1 import backtests

    assert backtests.INSUFFICIENT_CREDITS_MESSAGE == INSUFFICIENT
    detail = backtests._insufficient_credits_detail(12, {"total_available": 3, "wallet_balance": 3})
    assert detail["code"] == "INSUFFICIENT_CREDITS" and detail["message"] == INSUFFICIENT
    assert detail["needed"] == 12 and detail["balance"] == 3.0
    assert {"plans_url", "topup_url", "balance_url"} <= set(detail["action"])


def test_starter_migration_is_additive_and_chained():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261207_user_starter_credit_grants.py").read_text()
    assert 'down_revision = "20261206_strategy_version_snapshot"' in src
    upgrade = src.split("def upgrade")[1].split("def downgrade")[0]
    for forbidden in ("DELETE", "UPDATE ", "TRUNCATE", "drop_table", "INSERT"):
        assert forbidden not in upgrade, forbidden
    assert 'drop_table("user_starter_credit_grants")' in src.split("def downgrade")[1]


# =========================================================================== fixture

class _FakeOrders:
    def __init__(self, store):
        self.store = store

    def create(self, data):
        order_id = f"order_test_{uuid.uuid4().hex[:14]}"
        self.store["orders"][order_id] = dict(data)
        return {"id": order_id, "amount": data["amount"], "currency": data.get("currency", "INR")}


class _FakePayments:
    def __init__(self, store):
        self.store = store

    def fetch(self, payment_id):
        return dict(self.store["payments"][payment_id])


class FakeRazorpay:
    """Sandbox client: real SDK signature verification, fake order/payment API."""

    def __init__(self, store):
        import razorpay

        self.utility = razorpay.Client(auth=(KEY_ID, KEY_SECRET)).utility
        self.order = _FakeOrders(store)
        self.payment = _FakePayments(store)


def checkout_signature(order_id: str, payment_id: str) -> str:
    return hmac.new(KEY_SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


@pytest_asyncio.fixture
async def pe(monkeypatch):
    import httpx
    from sqlalchemy import insert, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    import app.main  # noqa: F401 - registers every model
    from app import tasks as tasks_module
    from app.api.v1 import auth as auth_module
    from app.api.v1 import backtests as backtests_module
    from app.api.v1 import billing as billing_module
    from app.api.v1 import payments as payments_module
    from app.api.v1 import subscriptions as subscriptions_module
    from app.core.config import settings
    from app.core.dependencies import get_db
    from app.db.models import Instrument, MarketData, Plan, Strategy, Timeframe, User
    from app.main import app as fastapi_app
    from app.services import backtest_jobs

    schema = f"pe_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    connect_args = {"server_settings": {"search_path": schema}}
    engine = create_async_engine(DB_URL, connect_args=connect_args)
    async with engine.begin() as conn:
        await conn.run_sync(_no_fk_metadata().create_all)
        await conn.execute(text(BACKTEST_EXECUTION_DDL))
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active boolean DEFAULT true"))

    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {name: uuid.uuid4() for name in ("alice", "bob", "admin")}
    plan_ids = {"FREE": uuid.uuid4(), "PRO": uuid.uuid4()}
    async with Session() as db:
        for name, uid in ids.items():
            db.add(User(id=uid, email=f"{name}@example.com", password_hash="x", fullname=name.title(),
                        role="admin" if name == "admin" else "user"))
        db.add(Plan(id=plan_ids["FREE"], code="FREE", billing_period="NONE", price_inr=0, price_usd=Decimal("0"),
                    included_credits=50, features={}, is_active=True))
        db.add(Plan(id=plan_ids["PRO"], code="PRO", billing_period="MONTHLY", price_inr=999, price_usd=Decimal("12"),
                    included_credits=500, features={}, is_active=True))
        db.add(Instrument(id=1, symbol="PHETEST", name="Phase E Test Coin", exchange="GLOBAL", market="CRYPTO",
                          asset_class="CRYPTO", account_currency="USD", currency_symbol="$", quantity_mode="UNITS",
                          tick_size=Decimal("0.01"), pip_size=Decimal("0.01"), min_quantity=Decimal("0.001"),
                          quantity_step=Decimal("0.001"), max_quantity=Decimal("1000"), price_precision=2,
                          quantity_precision=3))
        db.add(Timeframe(id=1, code=TIMEFRAME, label="15 Minutes", minutes=15, is_intraday=True, display_order=1))
        db.add(Strategy(id=TEMPLATE_ID, name="EMA Crossover", visibility="PUBLIC", lifecycle_status="PUBLISHED",
                        parameters={"market": "CRYPTO", "timeframe": TIMEFRAME}))
        await db.commit()
        await db.execute(insert(MarketData), list(_candles(1)))
        await db.commit()
        # Production already has the lazily created pricing table; create it up front so
        # concurrent workers in a fresh test schema do not race its CREATE TABLE IF NOT EXISTS.
        from app.services.billing.credit_cost_service import CreditCostService

        await CreditCostService.ensure_table(db)
        await db.commit()

    async def _get_db():
        session = Session()
        try:
            yield session
        finally:
            await session.close()

    dispatched: list[str] = []

    async def record_dispatch(job_id):
        dispatched.append(str(job_id))

    def worker_engine_and_factory():
        worker = create_async_engine(DB_URL, connect_args=connect_args)
        return worker, async_sessionmaker(worker, expire_on_commit=False)

    store = {"orders": {}, "payments": {}}
    fake_client = FakeRazorpay(store)
    for module in (billing_module, payments_module, subscriptions_module):
        monkeypatch.setattr(module, "_get_razorpay_client", lambda: fake_client)
    monkeypatch.setattr(settings, "razorpay_key_id", KEY_ID, raising=False)
    monkeypatch.setattr(settings, "razorpay_key_secret", KEY_SECRET, raising=False)
    monkeypatch.setattr(settings, "razorpay_webhook_secret", WEBHOOK_SECRET, raising=False)

    fastapi_app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(auth_module, "async_session", Session)
    monkeypatch.setattr(backtests_module, "dispatch_job", record_dispatch)
    monkeypatch.setattr(backtest_jobs, "execution_engine",
                        lambda: create_async_engine(DB_URL, poolclass=NullPool, connect_args=connect_args))
    monkeypatch.setattr(tasks_module, "_fresh_async_engine_and_sessionmaker", worker_engine_and_factory)

    transport = httpx.ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=300) as client:
        tokens = {}
        async with Session() as db:
            for name in ids:
                tokens[name] = auth_module._create_access_token(await db.get(User, ids[name]), mfa_verified=True)
        yield {"client": client, "Session": Session, "ids": ids, "tokens": tokens, "engine": engine,
               "dispatched": dispatched, "tasks": tasks_module, "store": store, "plan_ids": plan_ids,
               "connect_args": connect_args}

    fastapi_app.dependency_overrides.pop(get_db, None)
    await engine.dispose()
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin_engine.dispose()


# =========================================================================== helpers

def H(pe, who):
    return {"Authorization": f"Bearer {pe['tokens'][who]}"}


async def scalar(pe, sql, **params):
    from sqlalchemy import text

    async with pe["engine"].connect() as conn:
        return (await conn.execute(text(sql), params)).scalar()


async def wallet(pe, user_id) -> int:
    value = await scalar(pe, "SELECT balance FROM user_credits WHERE CAST(user_id AS TEXT)=:u", u=str(user_id))
    return int(value or 0)


async def set_wallet(pe, who, amount):
    from sqlalchemy import text

    async with pe["engine"].begin() as conn:
        await conn.execute(text("""
            INSERT INTO user_credits (user_id, balance) VALUES (:u, :b)
            ON CONFLICT (user_id) DO UPDATE SET balance = EXCLUDED.balance
        """), {"u": pe["ids"][who], "b": amount})


async def ledger(pe, user_id):
    from sqlalchemy import text

    async with pe["engine"].connect() as conn:
        rows = (await conn.execute(text("""
            SELECT transaction_type::text AS t, amount, balance_after, source, job_id, description
            FROM credit_transactions WHERE CAST(user_id AS TEXT)=:u ORDER BY created_at, id
        """), {"u": str(user_id)})).mappings().all()
    return [dict(r) for r in rows]


def run_body(**extra):
    body = {"strategy_id": TEMPLATE_ID, "instrument_id": 1, "timeframe": TIMEFRAME, "timeframe_id": 1,
            "start_date": RUN_START.isoformat(), "end_date": RUN_END.isoformat(), "capital": 10000}
    body.update(extra)
    return body


async def quoted_cost(pe, who) -> int:
    body = {k: v for k, v in run_body().items() if k in {"strategy_id", "instrument_id", "timeframe", "start_date", "end_date", "capital"}}
    res = await pe["client"].post("/api/v1/backtests/cost-preview", json=body, headers=H(pe, who))
    assert res.status_code == 200, res.text
    return int(res.json()["data"]["total_cost"])


async def queue(pe, who):
    res = await pe["client"].post("/api/v1/backtests/run", json=run_body(), headers=H(pe, who))
    return res


async def run_worker(pe, job_id):
    try:
        await pe["tasks"]._run_backtest_v2_async(job_id)
    except Exception:  # noqa: BLE001 - execute_job persists the terminal state, then re-raises
        pass


async def job_row(pe, job_id):
    from sqlalchemy import text

    async with pe["engine"].connect() as conn:
        return (await conn.execute(text("SELECT status, message, debit_txn_id FROM job_status WHERE id=:j"),
                                   {"j": job_id})).mappings().one()


def signed_webhook(event: str, entity: dict) -> tuple[bytes, dict]:
    body = json.dumps({"event": event, "payload": {"payment": {"entity": entity}}}).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return body, {"X-Razorpay-Signature": signature, "Content-Type": "application/json"}


async def create_checkout(pe, who, **body):
    payload = {"payment_method": "RAZORPAY_UPI", **body}
    res = await pe["client"].post("/api/v1/billing/checkout/create-order", json=payload, headers=H(pe, who))
    assert res.status_code == 200, res.text
    data = res.json()
    data = data.get("data", data)
    order_id = data["razorpay_order_id"]
    return order_id, int(data["amount_paise"])


def captured_payment(pe, order_id, amount_paise, status="captured"):
    payment_id = f"pay_test_{uuid.uuid4().hex[:14]}"
    pe["store"]["payments"][payment_id] = {"id": payment_id, "order_id": order_id, "amount": amount_paise,
                                           "status": status, "currency": "INR"}
    return payment_id


# =========================================================================== starter credits

@requires_pg
@pytest.mark.asyncio
async def test_signup_grants_configured_starter_credits_exactly_once(pe):
    c = pe["client"]
    res = await c.post("/api/v1/auth/signup", json={"email": "new1@example.com", "password": "Passw0rd!x", "fullname": "New"})
    assert res.status_code == 200, res.text
    uid = res.json()["user"]["id"]

    assert await wallet(pe, uid) == 50  # live FREE plan included_credits
    rows = await ledger(pe, uid)
    assert len(rows) == 1 and rows[0]["t"] == "CREDIT" and rows[0]["source"] == "starter_grant" and int(rows[0]["amount"]) == 50
    grant = await scalar(pe, "SELECT source FROM user_starter_credit_grants WHERE CAST(user_id AS TEXT)=:u", u=uid)
    assert grant == "signup"

    # Repeat provisioning (any path) is a no-op.
    from app.services.credits.starter_credits import ensure_starter_credits

    async with pe["Session"]() as db:
        again = await ensure_starter_credits(db, uid, source="signup")
        await db.commit()
    assert again.granted is False and again.already_provisioned is True
    assert await wallet(pe, uid) == 50 and len(await ledger(pe, uid)) == 1

    # Duplicate signup is rejected and grants nothing.
    dup = await c.post("/api/v1/auth/signup", json={"email": "new1@example.com", "password": "Passw0rd!x"})
    assert dup.status_code == 400
    assert await scalar(pe, "SELECT count(*) FROM user_starter_credit_grants") == 1


@requires_pg
@pytest.mark.asyncio
async def test_starter_amount_follows_admin_plan_config(pe):
    from sqlalchemy import text

    async with pe["engine"].begin() as conn:
        await conn.execute(text("UPDATE plans SET included_credits=75 WHERE code='FREE'"))
    res = await pe["client"].post("/api/v1/auth/signup", json={"email": "cfg@example.com", "password": "Passw0rd!x"})
    uid = res.json()["user"]["id"]
    assert await wallet(pe, uid) == 75

    # FREE tier disabled by admin: no grant, and the one-time claim is NOT consumed.
    async with pe["engine"].begin() as conn:
        await conn.execute(text("UPDATE plans SET is_active=false WHERE code='FREE'"))
    res = await pe["client"].post("/api/v1/auth/signup", json={"email": "off@example.com", "password": "Passw0rd!x"})
    uid2 = res.json()["user"]["id"]
    assert await wallet(pe, uid2) == 0
    assert await scalar(pe, "SELECT count(*) FROM user_starter_credit_grants WHERE CAST(user_id AS TEXT)=:u", u=uid2) == 0


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_provisioning_grants_once(pe):
    from app.services.credits.starter_credits import ensure_starter_credits

    uid = str(pe["ids"]["bob"])

    async def attempt():
        async with pe["Session"]() as db:
            result = await ensure_starter_credits(db, uid, source="signup")
            await db.commit()
            return result

    results = await asyncio.gather(*(attempt() for _ in range(6)))
    assert sum(1 for r in results if r.granted) == 1
    assert await wallet(pe, uid) == 50
    assert len([r for r in await ledger(pe, uid) if r["source"] == "starter_grant"]) == 1


@requires_pg
@pytest.mark.asyncio
async def test_admin_created_user_gets_starter_credits(pe):
    c = pe["client"]
    forbidden = await c.post("/api/v1/admin/users", json={"email": "x@example.com", "password": "Secret-Pass-123"}, headers=H(pe, "alice"))
    assert forbidden.status_code == 403
    res = await c.post("/api/v1/admin/users", json={"email": "made@example.com", "password": "Secret-Pass-123", "fullname": "Made"},
                       headers=H(pe, "admin"))
    assert res.status_code == 201, res.text
    uid = res.json()["data"]["user"]["id"]
    assert await wallet(pe, uid) == 50
    assert await scalar(pe, "SELECT source FROM user_starter_credit_grants WHERE CAST(user_id AS TEXT)=:u", u=uid) == "admin_create"
    assert await scalar(pe, "SELECT granted_by FROM user_starter_credit_grants WHERE CAST(user_id AS TEXT)=:u", u=uid) == str(pe["ids"]["admin"])


@requires_pg
@pytest.mark.asyncio
async def test_google_signup_gets_starter_credits_once(pe, monkeypatch):
    google_id_token = pytest.importorskip("google.oauth2.id_token")
    from app.core.config import settings

    monkeypatch.setattr(settings, "google_auth_enabled", True, raising=False)
    monkeypatch.setattr(settings, "google_client_id", "test-client.apps.googleusercontent.com", raising=False)
    monkeypatch.setattr(settings, "google_allowed_email_domain", "", raising=False)
    import time as _time

    claims = {"aud": "test-client.apps.googleusercontent.com", "iss": "https://accounts.google.com",
              "exp": int(_time.time()) + 600, "iat": int(_time.time()),
              "email": "g@example.com", "email_verified": True,
              "sub": "google-sub-123", "name": "G User"}
    monkeypatch.setattr(google_id_token, "verify_oauth2_token", lambda *a, **k: dict(claims))

    for _ in range(2):  # second login is an existing user: no new grant
        res = await pe["client"].post("/api/v1/auth/google", json={"credential": "test"})
        assert res.status_code == 200, res.text
    uid = res.json()["user"]["id"]
    assert await wallet(pe, uid) == 50
    assert len(await ledger(pe, uid)) == 1


@requires_pg
@pytest.mark.asyncio
async def test_free_plan_reactivation_loop_is_closed(pe):
    """cancel -> activate FREE used to reset included credits to the full FREE allowance."""
    c = pe["client"]
    alice = pe["ids"]["alice"]  # existing user, never provisioned, no FREE history

    first = await c.post("/api/v1/subscriptions/upgrade", json={"plan_code": "FREE", "billing_period": "NONE"}, headers=H(pe, "alice"))
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert data["starter_credits"]["granted"] is True and data["included_credits_remaining"] == 0
    assert await wallet(pe, alice) == 50

    for _ in range(3):
        sub_id = (await c.get("/api/v1/subscriptions/me", headers=H(pe, "alice"))).json()["data"]
        sub_id = (sub_id.get("subscription") or sub_id).get("id") if isinstance(sub_id, dict) else None
        assert sub_id
        assert (await c.post(f"/api/v1/subscriptions/cancel/{sub_id}", headers=H(pe, "alice"))).status_code == 200
        again = await c.post("/api/v1/subscriptions/upgrade", json={"plan_code": "FREE", "billing_period": "NONE"}, headers=H(pe, "alice"))
        assert again.status_code == 200, again.text
        assert again.json()["data"]["included_credits_remaining"] == 0

    cap = (await c.get("/api/v1/credits/balance", headers=H(pe, "alice"))).json()
    assert await wallet(pe, alice) == 50
    assert len(await ledger(pe, alice)) == 1, cap


@requires_pg
@pytest.mark.asyncio
async def test_legacy_free_subscription_user_gets_no_second_allocation(pe):
    from datetime import datetime, timedelta, timezone

    from app.db.models import UserSubscription

    bob = pe["ids"]["bob"]
    async with pe["Session"]() as db:
        now = datetime.now(timezone.utc)
        db.add(UserSubscription(user_id=bob, plan_id=pe["plan_ids"]["FREE"], status="EXPIRED", start_at=now - timedelta(days=60),
                                end_at=now - timedelta(days=30), renews=False, plan_code_snapshot="FREE",
                                included_credits_total=50, included_credits_remaining=7))
        await db.commit()
    res = await pe["client"].post("/api/v1/subscriptions/upgrade", json={"plan_code": "FREE", "billing_period": "NONE"}, headers=H(pe, "bob"))
    assert res.status_code == 200, res.text
    assert res.json()["data"]["starter_credits"]["granted"] is False
    assert await wallet(pe, bob) == 0 and await ledger(pe, bob) == []
    marker = await scalar(pe, "SELECT source || ':' || amount FROM user_starter_credit_grants WHERE CAST(user_id AS TEXT)=:u", u=str(bob))
    assert marker == "legacy_free_plan:0"


# =========================================================================== backtest charging

@requires_pg
@pytest.mark.asyncio
async def test_backtest_charged_once_at_finalization_with_audit_trail(pe):
    alice = pe["ids"]["alice"]
    await set_wallet(pe, "alice", 10_000)
    cost = await quoted_cost(pe, "alice")
    assert cost > 0

    res = await queue(pe, "alice")
    assert res.status_code == 202, res.text
    job_id = res.json()["data"]["job_id"]
    assert await wallet(pe, alice) == 10_000  # queueing never charges
    await run_worker(pe, job_id)
    row = await job_row(pe, job_id)
    assert row["status"] == "completed", row
    assert await wallet(pe, alice) == 10_000 - cost

    debits = [r for r in await ledger(pe, alice) if r["t"] == "DEBIT"]
    assert len(debits) == 1 and int(debits[0]["amount"]) == cost and debits[0]["job_id"] == job_id
    assert debits[0]["source"] == "backtest_wallet_debit" and row["debit_txn_id"]

    # Redelivery of the same job (broker retry) can neither re-run nor re-charge.
    await run_worker(pe, job_id)
    assert await wallet(pe, alice) == 10_000 - cost
    assert len([r for r in await ledger(pe, alice) if r["t"] == "DEBIT"]) == 1


@requires_pg
@pytest.mark.asyncio
async def test_failed_backtest_is_never_charged(pe, monkeypatch):
    from app.services.backtest_service import BacktestService

    alice = pe["ids"]["alice"]
    await set_wallet(pe, "alice", 10_000)

    async def boom(*args, **kwargs):
        raise RuntimeError("engine crashed mid-run")

    monkeypatch.setattr(BacktestService, "run_backtest", staticmethod(boom))
    job_id = (await queue(pe, "alice")).json()["data"]["job_id"]
    await run_worker(pe, job_id)
    row = await job_row(pe, job_id)
    assert row["status"] == "failed", row
    assert await wallet(pe, alice) == 10_000
    assert await ledger(pe, alice) == []


@requires_pg
@pytest.mark.asyncio
async def test_insufficient_credits_blocked_with_exact_message(pe):
    alice = pe["ids"]["alice"]
    await set_wallet(pe, "alice", 0)
    res = await queue(pe, "alice")
    assert res.status_code == 402, res.text
    detail = res.json().get("detail") or res.json()
    assert detail["message"] == INSUFFICIENT and detail["code"] == "INSUFFICIENT_CREDITS"
    assert detail["action"]["plans_url"] == "/pricing" and detail["action"]["balance_url"] == "/credits"
    assert pe["dispatched"] == []

    # Positive balance below the exact cost: queued, then the worker refuses before running.
    cost = await quoted_cost(pe, "alice")
    await set_wallet(pe, "alice", max(cost - 1, 1))
    res = await queue(pe, "alice")
    assert res.status_code == 202
    job_id = res.json()["data"]["job_id"]
    await run_worker(pe, job_id)
    row = await job_row(pe, job_id)
    assert row["status"] == "failed" and row["message"] == INSUFFICIENT, row
    assert await wallet(pe, alice) == max(cost - 1, 1) and await ledger(pe, alice) == []

    preview = await pe["client"].post("/api/v1/backtests/cost-preview", json={
        "strategy_id": TEMPLATE_ID, "instrument_id": 1, "timeframe": TIMEFRAME,
        "start_date": RUN_START.isoformat(), "end_date": RUN_END.isoformat()}, headers=H(pe, "alice"))
    assert preview.json()["data"]["can_run"] is False


@requires_pg
@pytest.mark.asyncio
async def test_concurrent_jobs_cannot_overdraw(pe, monkeypatch):
    from app.core import dependencies as deps

    alice = pe["ids"]["alice"]
    await set_wallet(pe, "alice", 10_000)
    cost = await quoted_cost(pe, "alice")
    await set_wallet(pe, "alice", cost + cost // 2)  # affords exactly one run

    # The FREE plan's concurrent-backtest limit (1) now rejects a second queued job up front.
    first = await queue(pe, "alice")
    second = await queue(pe, "alice")
    assert second.status_code == 429 and second.json()["detail"]["code"] == "PLAN_CONCURRENT_BACKTEST_LIMIT"

    # The worker-side charge must still never overdraw even if two jobs race (defence in depth),
    # so bypass only the queue-time concurrency count to get a second job into the worker.
    async def no_active(*args, **kwargs):
        return 0

    monkeypatch.setattr(deps, "count_active_backtests", no_active)
    job_ids = [first.json()["data"]["job_id"], (await queue(pe, "alice")).json()["data"]["job_id"]]
    await asyncio.gather(*(run_worker(pe, j) for j in job_ids))
    statuses = sorted([(await job_row(pe, j))["status"] for j in job_ids])
    assert statuses == ["completed", "failed"], statuses
    rows = {j: await job_row(pe, j) for j in job_ids}
    failed = next(j for j, r in rows.items() if r["status"] == "failed")
    assert (await job_row(pe, failed))["message"] == INSUFFICIENT
    assert await wallet(pe, alice) == cost // 2 >= 0
    assert len([r for r in await ledger(pe, alice) if r["t"] == "DEBIT"]) == 1


@requires_pg
@pytest.mark.asyncio
async def test_wallet_is_not_locked_while_the_engine_runs(pe, monkeypatch):
    """The charge used to lock users/user_credits for the whole engine run, blocking
    logins, payment verification and admin adjustments for hours."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.services.backtest_service import BacktestService

    alice = pe["ids"]["alice"]
    await set_wallet(pe, "alice", 10_000)
    original = BacktestService.run_backtest
    probe: dict = {}

    async def observing(*args, **kwargs):
        other = create_async_engine(DB_URL, connect_args=pe["connect_args"])
        try:
            async with other.begin() as conn:
                await conn.execute(text("SET LOCAL lock_timeout = '2s'"))
                await conn.execute(text("SELECT 1 FROM users WHERE id=:u FOR UPDATE NOWAIT"), {"u": alice})
                await conn.execute(text("SELECT 1 FROM user_credits WHERE user_id=:u FOR UPDATE NOWAIT"), {"u": alice})
                probe["unlocked"] = True
        except Exception as exc:  # noqa: BLE001
            probe["error"] = repr(exc)
        finally:
            await other.dispose()
        return await original(*args, **kwargs)

    monkeypatch.setattr(BacktestService, "run_backtest", staticmethod(observing))
    job_id = (await queue(pe, "alice")).json()["data"]["job_id"]
    await run_worker(pe, job_id)
    assert probe.get("unlocked") is True, probe
    assert (await job_row(pe, job_id))["status"] == "completed"


# =========================================================================== reports

@requires_pg
@pytest.mark.asyncio
async def test_report_contents_and_ownership(pe, monkeypatch):
    c = pe["client"]
    await set_wallet(pe, "alice", 10_000)
    job_id = (await queue(pe, "alice")).json()["data"]["job_id"]
    await run_worker(pe, job_id)
    result = (await c.get(f"/api/v1/jobs/{job_id}", headers=H(pe, "alice"))).json()
    result = result.get("result") or result.get("result_data")
    result = json.loads(result) if isinstance(result, str) else result
    backtest_id = result["backtest_id"]

    report = await c.get(f"/api/v1/backtests/{backtest_id}/detail", headers=H(pe, "alice"))
    assert report.status_code == 200
    data = report.json()["data"]
    summary = data["summary"]
    for key in ("total_trades", "win_rate", "net_profit", "profit_factor", "max_drawdown", "strategy_name",
                "instrument_symbol", "timeframe", "start_date", "end_date", "initial_capital", "final_capital"):
        assert key in summary, key
    assert summary["total_trades"] == len(data["trades"]) and len(data["equity_curve"]) > 0
    assert summary["instrument_symbol"] == "PHETEST" and summary["timeframe"] == TIMEFRAME
    wins = [Decimal(str(t["pnl"])) for t in data["trades"] if Decimal(str(t["pnl"] or 0)) > 0]
    if summary["total_trades"]:
        # win_rate is stored as a fraction (the UI renders <= 1 as a percentage).
        assert abs(float(summary["win_rate"]) - len(wins) / summary["total_trades"]) < 0.006
        net = sum(Decimal(str(t["pnl"] or 0)) for t in data["trades"])
        assert abs(float(net) - float(summary["net_profit"])) < 0.05 * max(1.0, abs(float(net)))
    assert result["avg_win"] is not None and result["avg_loss"] is not None
    paid_export_plan(monkeypatch)  # AC-3: exports follow the plan's export_results flag
    export = await c.get(f"/api/v1/backtests/{backtest_id}/export/excel", headers=H(pe, "alice"))
    assert export.status_code == 200 and len(export.content) > 1000

    # Another user cannot read, export or poll it by guessing ids.
    for path in (f"/api/v1/backtests/{backtest_id}/detail", f"/api/v1/backtests/{backtest_id}",
                 f"/api/v1/backtests/{backtest_id}/export/excel", f"/api/v1/backtests/{backtest_id}/export/pdf",
                 f"/api/v1/jobs/{job_id}"):
        res = await c.get(path, headers=H(pe, "bob"))
        assert res.status_code in (403, 404), (path, res.status_code)
    history = (await c.get("/api/v1/backtests/history", headers=H(pe, "bob"))).json()["data"]
    assert history["backtests"] == []

    # Job cleanup is admin-only.
    assert (await c.delete("/api/v1/jobs/cleanup?days_to_keep=0", headers=H(pe, "bob"))).status_code == 403


# =========================================================================== purchases (sandbox)

@requires_pg
@pytest.mark.asyncio
async def test_credit_pack_purchase_verify_idempotent_and_signature_enforced(pe):
    c = pe["client"]
    alice = pe["ids"]["alice"]
    order_id, paise = await create_checkout(pe, "alice", purchase_type="CREDITS", pack_code="BASIC_250")
    payment_id = captured_payment(pe, order_id, paise)

    bad = await c.post("/api/v1/payments/verify", json={"order_id": order_id, "razorpay_payment_id": payment_id,
                                                          "razorpay_signature": "0" * 64}, headers=H(pe, "alice"))
    assert bad.status_code == 400 and await wallet(pe, alice) == 0

    body = {"order_id": order_id, "razorpay_payment_id": payment_id, "razorpay_signature": checkout_signature(order_id, payment_id)}
    other = await c.post("/api/v1/payments/verify", json=body, headers=H(pe, "bob"))
    assert other.status_code == 404  # cannot claim someone else's order

    ok = await c.post("/api/v1/payments/verify", json=body, headers=H(pe, "alice"))
    assert ok.status_code == 200, ok.text
    assert await wallet(pe, alice) == 250
    again = await c.post("/api/v1/payments/verify", json=body, headers=H(pe, "alice"))
    assert again.status_code == 200 and again.json()["data"]["idempotent"] is True

    # Razorpay's webhook for the same capture afterwards: no double credit.
    raw, headers = signed_webhook("payment.captured", {"id": payment_id, "order_id": order_id, "amount": paise})
    hook = await c.post("/api/v1/payments/razorpay/webhook", content=raw, headers=headers)
    assert hook.status_code == 200, hook.text
    assert await wallet(pe, alice) == 250
    credits = [r for r in await ledger(pe, alice) if r["t"] == "CREDIT"]
    assert len(credits) == 1 and payment_id in credits[0]["description"]


@requires_pg
@pytest.mark.asyncio
async def test_payment_failure_and_unsuccessful_capture_grant_nothing(pe):
    c = pe["client"]
    alice = pe["ids"]["alice"]
    order_id, paise = await create_checkout(pe, "alice", purchase_type="CREDITS", pack_code="BASIC_250")
    res = await c.post("/api/v1/payments/failure", json={"order_id": order_id, "reason": "user_cancelled"}, headers=H(pe, "alice"))
    assert res.status_code == 200
    assert await scalar(pe, "SELECT status FROM payments WHERE razorpay_order_id=:o", o=order_id) == "FAILED"

    # A correctly signed callback whose payment Razorpay reports as failed grants nothing.
    payment_id = captured_payment(pe, order_id, paise, status="failed")
    body = {"order_id": order_id, "razorpay_payment_id": payment_id, "razorpay_signature": checkout_signature(order_id, payment_id)}
    assert (await c.post("/api/v1/payments/verify", json=body, headers=H(pe, "alice"))).status_code == 400
    # Amount tampering is rejected.
    order2, paise2 = await create_checkout(pe, "alice", purchase_type="CREDITS", pack_code="BASIC_250")
    cheap = captured_payment(pe, order2, 100)
    body = {"order_id": order2, "razorpay_payment_id": cheap, "razorpay_signature": checkout_signature(order2, cheap)}
    assert (await c.post("/api/v1/payments/verify", json=body, headers=H(pe, "alice"))).status_code == 400
    assert await wallet(pe, alice) == 0 and await ledger(pe, alice) == []


@requires_pg
@pytest.mark.asyncio
async def test_topup_webhook_after_authorized_event_still_credits_once(pe):
    """Regression: an IGNORED payment.authorized row shared the payment-id dedupe key and
    made the later payment.captured look 'already processed' (paid, never credited)."""
    c = pe["client"]
    alice = pe["ids"]["alice"]
    order_id, paise = await create_checkout(pe, "alice", purchase_type="CREDITS", pack_code="BASIC_250")
    entity = {"id": f"pay_test_{uuid.uuid4().hex[:12]}", "order_id": order_id, "amount": paise}

    raw, headers = signed_webhook("payment.captured", entity)
    forged = await c.post("/api/v1/payments/razorpay/webhook", content=raw,
                          headers={**headers, "X-Razorpay-Signature": "f" * 64})
    assert forged.status_code == 400 and await wallet(pe, alice) == 0

    for event in ("payment.authorized", "payment.captured", "payment.captured"):
        raw, headers = signed_webhook(event, entity)
        res = await c.post("/api/v1/payments/razorpay/webhook", content=raw, headers=headers)
        assert res.status_code == 200, res.text
    assert await wallet(pe, alice) == 250
    assert len([r for r in await ledger(pe, alice) if r["t"] == "CREDIT"]) == 1


@requires_pg
@pytest.mark.asyncio
async def test_subscription_purchase_verify_then_webhook(pe):
    c = pe["client"]
    order_id, paise = await create_checkout(pe, "alice", purchase_type="SUBSCRIPTION", plan_code="PRO", billing_period="MONTHLY")
    payment_id = captured_payment(pe, order_id, paise)
    body = {"order_id": order_id, "razorpay_payment_id": payment_id, "razorpay_signature": checkout_signature(order_id, payment_id)}

    bad = await c.post("/api/v1/subscriptions/razorpay/verify", json={**body, "razorpay_signature": "1" * 64}, headers=H(pe, "alice"))
    assert bad.status_code == 400
    ok = await c.post("/api/v1/subscriptions/razorpay/verify", json=body, headers=H(pe, "alice"))
    assert ok.status_code == 200, ok.text
    sub = ok.json()["data"]["subscription"]
    assert sub["plan_code"] == "PRO" and sub["status"] == "ACTIVE" and sub["included_credits_remaining"] == 500
    again = await c.post("/api/v1/subscriptions/razorpay/verify", json=body, headers=H(pe, "alice"))
    assert again.json()["data"]["idempotent"] is True

    raw, headers = signed_webhook("payment.captured", {"id": payment_id, "order_id": order_id, "amount": paise})
    hook = await c.post("/api/v1/subscriptions/razorpay/webhook", content=raw, headers=headers)
    assert hook.status_code == 200 and hook.json()["data"]["status"] == "already_processed"
    assert await scalar(pe, "SELECT count(*) FROM user_subscriptions WHERE CAST(user_id AS TEXT)=:u", u=str(pe["ids"]["alice"])) == 1

    me = (await c.get("/api/v1/subscriptions/me", headers=H(pe, "alice"))).json()["data"]
    assert "PRO" in json.dumps(me)


@requires_pg
@pytest.mark.asyncio
async def test_subscription_activated_by_webhook_alone(pe):
    """Regression: the captured-subscription webhook referenced checkout_metadata without
    loading it (NameError -> 500 -> rollback on every delivery), and compared the charged
    amount against amount_inr*100 instead of the exact checkout amount."""
    c = pe["client"]
    order_id, paise = await create_checkout(pe, "bob", purchase_type="SUBSCRIPTION", plan_code="PRO", billing_period="MONTHLY")
    entity = {"id": f"pay_test_{uuid.uuid4().hex[:12]}", "order_id": order_id, "amount": paise}
    raw, headers = signed_webhook("payment.captured", entity)
    res = await c.post("/api/v1/subscriptions/razorpay/webhook", content=raw, headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "processed"
    status = await scalar(pe, "SELECT status FROM user_subscriptions WHERE CAST(user_id AS TEXT)=:u", u=str(pe["ids"]["bob"]))
    assert status == "ACTIVE"
    assert await scalar(pe, "SELECT status FROM payments WHERE razorpay_order_id=:o", o=order_id) == "PAID"

    failed_order, failed_paise = await create_checkout(pe, "bob", purchase_type="SUBSCRIPTION", plan_code="PRO", billing_period="MONTHLY")
    raw, headers = signed_webhook("payment.failed", {"id": "pay_x", "order_id": failed_order, "amount": failed_paise})
    assert (await c.post("/api/v1/subscriptions/razorpay/webhook", content=raw, headers=headers)).status_code == 200
    assert await scalar(pe, "SELECT status FROM payments WHERE razorpay_order_id=:o", o=failed_order) == "FAILED"


# =========================================================================== admin billing

@requires_pg
@pytest.mark.asyncio
async def test_admin_credit_management_is_audited_and_admin_only(pe):
    c = pe["client"]
    alice = pe["ids"]["alice"]
    body = {"user_id": str(alice), "amount": 40, "reason": "support goodwill"}
    assert (await c.post("/api/v1/credits/admin/add", json=body, headers=H(pe, "alice"))).status_code == 403
    res = await c.post("/api/v1/credits/admin/add", json=body, headers=H(pe, "admin"))
    assert res.status_code == 200, res.text
    assert await wallet(pe, alice) == 40
    over = await c.post("/api/v1/credits/admin/deduct", json={**body, "amount": 41}, headers=H(pe, "admin"))
    assert over.status_code == 400 and await wallet(pe, alice) == 40
    ok = await c.post("/api/v1/credits/admin/deduct", json={**body, "amount": 15}, headers=H(pe, "admin"))
    assert ok.status_code == 200 and await wallet(pe, alice) == 25
    rows = await ledger(pe, alice)
    assert [(r["t"], int(r["amount"]), int(r["balance_after"])) for r in rows] == [("CREDIT", 40, 40), ("DEBIT", 15, 25)]

    for path in ("/api/v1/admin/billing/summary", "/api/v1/admin/billing/orders", "/api/v1/admin/billing/payments"):
        assert (await c.get(path, headers=H(pe, "alice"))).status_code == 403, path
        assert (await c.get(path, headers=H(pe, "admin"))).status_code == 200, path


# =========================================================================== subscription tiers (BASIC, custom top-up, lifecycle)

def _load_basic_migration():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261212_basic_plan_tier.py"
    spec = importlib.util.spec_from_file_location("migration_20261212_basic_plan_tier", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _run_migration(pe, fn):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    def inner(sync_conn):
        with Operations.context(MigrationContext.configure(sync_conn)):
            fn()

    async with pe["engine"].begin() as conn:
        await conn.run_sync(inner)


async def _buy_plan(pe, who, plan_code, period="MONTHLY"):
    order_id, paise = await create_checkout(pe, who, purchase_type="SUBSCRIPTION", plan_code=plan_code, billing_period=period)
    payment_id = captured_payment(pe, order_id, paise)
    body = {"order_id": order_id, "razorpay_payment_id": payment_id, "razorpay_signature": checkout_signature(order_id, payment_id)}
    res = await pe["client"].post("/api/v1/subscriptions/razorpay/verify", json=body, headers=H(pe, who))
    assert res.status_code == 200, res.text
    return res.json()["data"]["subscription"]


def _plans_fingerprint_sql(where: str) -> str:
    return (
        "SELECT string_agg(code || ':' || billing_period || ':' || COALESCE(price_usd::text, '') || ':' || "
        f"included_credits::text || ':' || is_active::text, ',' ORDER BY code, billing_period) FROM plans WHERE {where}"
    )


@requires_pg
@pytest.mark.asyncio
async def test_basic_migration_is_idempotent_preserves_plans_and_downgrades_safely(pe):
    mig = _load_basic_migration()
    existing_before = await scalar(pe, _plans_fingerprint_sql("code <> 'BASIC'"))

    await _run_migration(pe, mig.upgrade)
    await _run_migration(pe, mig.upgrade)  # re-running inserts nothing
    assert await scalar(pe, "SELECT count(*) FROM plans WHERE code = 'BASIC'") == 2
    assert await scalar(pe, _plans_fingerprint_sql("code = 'BASIC'")) == "BASIC:MONTHLY:7.99:50:true,BASIC:YEARLY:79.90:600:true"
    assert await scalar(pe, _plans_fingerprint_sql("code <> 'BASIC'")) == existing_before  # FREE/PRO untouched

    # A real BASIC monthly purchase references the monthly row.
    await _buy_plan(pe, "alice", "BASIC", "MONTHLY")

    await _run_migration(pe, mig.downgrade)
    # Referenced row is deactivated (history kept); the unreferenced yearly row is removed.
    assert await scalar(pe, _plans_fingerprint_sql("code = 'BASIC'")) == "BASIC:MONTHLY:7.99:50:false"
    assert await scalar(pe, _plans_fingerprint_sql("code <> 'BASIC'")) == existing_before
    assert await scalar(pe, "SELECT count(*) FROM user_subscriptions WHERE plan_code_snapshot = 'BASIC'") == 1


@requires_pg
@pytest.mark.asyncio
async def test_basic_purchase_entitlements_and_downgrade_waits_for_renewal(pe):
    from app.services.subscriptions.entitlements import ENT_BROKERS, ENT_LIVE_TRADING, get_user_entitlements
    from app.services.subscriptions.expiry import live_entry_block_reason

    await _run_migration(pe, _load_basic_migration().upgrade)
    sub = await _buy_plan(pe, "alice", "BASIC")
    assert sub["plan_code"] == "BASIC" and sub["status"] == "ACTIVE" and sub["included_credits_remaining"] == 50

    async with pe["Session"]() as db:
        ent = await get_user_entitlements(db, pe["ids"]["alice"])
        assert ent.plan_code == "BASIC" and ent.allows(ENT_BROKERS) and not ent.allows(ENT_LIVE_TRADING)
        assert ent.limit("max_broker_connections") == 1 and ent.limit("max_active_alerts") == 5
        # BASIC never unlocks live entries, in DEMO or LIVE.
        for mode in ("DEMO", "LIVE"):
            dep = SimpleNamespace(user_id=pe["ids"]["alice"], mode=mode, account_policy_type="STANDARD")
            assert await live_entry_block_reason(db, dep)

    states = (await pe["client"].get("/api/v1/users/me/features", headers=H(pe, "alice"))).json()["data"]["states"]
    assert states["live_trading"]["plan_allowed"] is False and states["brokers"]["plan_allowed"] is True

    # PRO subscriber cannot buy BASIC mid-period: downgrade applies at renewal (preview and order).
    await _buy_plan(pe, "bob", "PRO")
    body = {"payment_method": "RAZORPAY_UPI", "purchase_type": "SUBSCRIPTION", "plan_code": "BASIC", "billing_period": "MONTHLY"}
    for path in ("/api/v1/billing/checkout/preview", "/api/v1/billing/checkout/create-order"):
        res = await pe["client"].post(path, json=body, headers=H(pe, "bob"))
        assert res.status_code == 409 and res.json()["detail"]["code"] == "DOWNGRADE_AT_RENEWAL", res.text
    assert await scalar(pe, "SELECT count(*) FROM payments WHERE CAST(user_id AS TEXT)=:u", u=str(pe["ids"]["bob"])) == 1


@requires_pg
@pytest.mark.asyncio
async def test_custom_topup_credits_once_and_rejects_invalid_amounts(pe):
    c = pe["client"]
    alice = pe["ids"]["alice"]
    for bad in ("4.99", "5.001", "abc", "1000.01"):
        res = await c.post("/api/v1/billing/checkout/create-order",
                           json={"payment_method": "RAZORPAY_UPI", "purchase_type": "CREDITS", "custom_amount_usd": bad},
                           headers=H(pe, "alice"))
        assert res.status_code == 422, (bad, res.text)
    assert await scalar(pe, "SELECT count(*) FROM payments") == 0

    order_id, paise = await create_checkout(pe, "alice", purchase_type="CREDITS", custom_amount_usd="7.55")
    payment_id = captured_payment(pe, order_id, paise)
    body = {"order_id": order_id, "razorpay_payment_id": payment_id, "razorpay_signature": checkout_signature(order_id, payment_id)}
    assert (await c.post("/api/v1/payments/verify", json=body, headers=H(pe, "alice"))).status_code == 200
    assert await wallet(pe, alice) == 75  # floor(7.55 x 10 credits per USD), computed server-side
    again = await c.post("/api/v1/payments/verify", json=body, headers=H(pe, "alice"))
    assert again.status_code == 200 and again.json()["data"]["idempotent"] is True
    raw, headers = signed_webhook("payment.captured", {"id": payment_id, "order_id": order_id, "amount": paise})
    assert (await c.post("/api/v1/payments/razorpay/webhook", content=raw, headers=headers)).status_code == 200
    assert await wallet(pe, alice) == 75
    assert len([r for r in await ledger(pe, alice) if r["t"] == "CREDIT"]) == 1


@requires_pg
@pytest.mark.asyncio
async def test_expiry_sweep_and_renewal_lifecycle(pe):
    from app.services.subscriptions.entitlements import ENT_LIVE_TRADING, get_user_entitlements
    from app.services.subscriptions.expiry import live_entry_block_reason, run_subscription_lifecycle_sweep

    alice, bob = pe["ids"]["alice"], pe["ids"]["bob"]
    dep = SimpleNamespace(user_id=alice, mode="DEMO", account_policy_type="STANDARD")
    await _buy_plan(pe, "alice", "PRO")
    await set_wallet(pe, "alice", 123)  # purchased wallet credits
    await _buy_plan(pe, "bob", "PRO")

    async with pe["engine"].begin() as conn:
        from sqlalchemy import text

        await conn.execute(text("UPDATE user_subscriptions SET end_at = NOW() - INTERVAL '1 minute' WHERE CAST(user_id AS TEXT)=:u"), {"u": str(alice)})
        await conn.execute(text("UPDATE user_subscriptions SET end_at = NOW() + INTERVAL '2 days' WHERE CAST(user_id AS TEXT)=:u"), {"u": str(bob)})

    async with pe["Session"]() as db:
        first = await run_subscription_lifecycle_sweep(db)
    async with pe["Session"]() as db:
        second = await run_subscription_lifecycle_sweep(db)
    assert first["expired_marked"] == 1 and first["reminders"] == 1
    assert second["expired_marked"] == 0 and second["reminders"] == 0  # idempotent

    assert await scalar(pe, "SELECT status FROM user_subscriptions WHERE CAST(user_id AS TEXT)=:u", u=str(alice)) == "EXPIRED"
    assert await wallet(pe, alice) == 123  # purchased wallet credits survive expiry
    notes = "SELECT count(*) FROM notifications WHERE entity_type='subscription_lifecycle' AND CAST(user_id AS TEXT)=:u AND entity_id LIKE :p"
    assert await scalar(pe, notes, u=str(alice), p="expired:%") == 1
    assert await scalar(pe, notes, u=str(bob), p="reminder:%") == 1

    async with pe["Session"]() as db:
        ent = await get_user_entitlements(db, alice)
        assert not (ent.subscription_active and ent.allows(ENT_LIVE_TRADING))
        assert (await live_entry_block_reason(db, dep)).startswith("SUBSCRIPTION_EXPIRED")

    # Renewal restores entitlements (deployments are never auto-resumed by the sweep).
    sub = await _buy_plan(pe, "alice", "PRO")
    assert sub["status"] == "ACTIVE"
    async with pe["Session"]() as db:
        assert await live_entry_block_reason(db, dep) is None
    assert await wallet(pe, alice) >= 123


@requires_pg
@pytest.mark.asyncio
async def test_plan_price_edit_never_changes_existing_subscriptions_or_payments(pe):
    """Pricing review safety: editing a plan price in Admin Pricing affects only future checkouts."""
    c = pe["client"]
    alice = str(pe["ids"]["alice"])
    sub = await _buy_plan(pe, "alice", "PRO")
    snapshot_sql = ("SELECT status || '|' || end_at::text || '|' || COALESCE(plan_price_inr, 0)::text || '|' || "
                    "COALESCE(included_credits_remaining, 0)::text FROM user_subscriptions WHERE CAST(user_id AS TEXT)=:u")
    sub_before = await scalar(pe, snapshot_sql, u=alice)
    pay_before = await scalar(pe, "SELECT amount_inr::text || '|' || status FROM payments WHERE CAST(user_id AS TEXT)=:u", u=alice)

    plan_id = str(pe["plan_ids"]["PRO"])
    res = await c.patch(f"/api/v1/admin/pricing/plans/{plan_id}", json={"price_usd": 15}, headers=H(pe, "admin"))
    assert res.status_code == 200, res.text

    assert await scalar(pe, snapshot_sql, u=alice) == sub_before
    assert await scalar(pe, "SELECT amount_inr::text || '|' || status FROM payments WHERE CAST(user_id AS TEXT)=:u", u=alice) == pay_before
    assert sub["status"] == "ACTIVE"
    # Only a new checkout sees the new price.
    preview = await c.post("/api/v1/billing/checkout/preview", headers=H(pe, "bob"),
                           json={"payment_method": "RAZORPAY_UPI", "purchase_type": "SUBSCRIPTION", "plan_code": "PRO", "billing_period": "MONTHLY"})
    assert preview.status_code == 200, preview.text
    assert "15" in json.dumps(preview.json())

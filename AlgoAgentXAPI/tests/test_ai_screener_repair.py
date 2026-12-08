"""AI Screener repair: schema/model alignment, authentication, ownership, plan gate, AC-2 quotas,
atomic credit debit, refund-once on failure, mocked news providers and API response shapes.

In-memory SQLite only; every news/announcement provider is a fake. No network, no paid API.
"""
from __future__ import annotations


import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException, Request
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.v1 import ai_screener
from app.core.dependencies import get_current_user, get_db, get_user_entitlements, get_admin_user
from app.db.base import Base
from app.db.models import JobStatus, ScreenerAnnouncements, ScreenerNews, ScreenerRuns, User
from app.db.models.credit_transactions import CreditTransaction, CreditTransactionType
from app.services.ai import control
from app.services.ai.admin_copilot import settings as ai_settings
from app.services.ai.admin_copilot.settings import AdminAISettingsUpdate, FeatureControl, save_config
from app.services.ai_screener import service as screener_service
from app.services.ai_screener.news_fetcher import NewsFetcherService
from app.services.ai_screener.service import AIScreenerService
from app.services.credits.management import CreditManagementService

TABLES = ["users", "credit_transactions", "job_status", "screener_news", "screener_announcements",
          "screener_runs", "admin_ai_settings"]
BASE = "/api/v1/ai-screener"
TODAY = date(2026, 12, 7)


def make_env(**overrides):
    base = dict(
        ai_provider_order="openai,anthropic,cohere", ai_fallback_enabled=True, ai_provider_timeout_seconds=30.0,
        openai_api_key=SecretStr(""), openai_model="gpt-env", openai_base_url="https://api.openai.test/v1",
        anthropic_api_key=SecretStr(""), anthropic_model="claude-env", anthropic_base_url="https://api.anthropic.test/v1",
        cohere_api_key=SecretStr(""), cohere_model="command-env", cohere_base_url="https://api.cohere.test/v2",
        backtest_ai_analysis_enabled=True, backtest_ai_analysis_provider="", backtest_ai_analysis_max_output_tokens=1200,
        support_ai_enabled=True, support_ai_provider="", support_ai_max_output_tokens=600,
        admin_copilot_enabled=True, ai_screener_enabled=True, admin_ai_config_admins="",
        ai_provider_max_retries=0, ai_retry_backoff_seconds=0, ai_max_concurrent_requests=4,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest_asyncio.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in TABLES]))
    yield sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(autouse=True)
def env(monkeypatch):
    value = make_env()
    monkeypatch.setattr(ai_settings, "_env", lambda: value)
    monkeypatch.setattr(control, "_env", lambda: value)
    return value


@pytest_asyncio.fixture
async def users(factory):
    ids = {name: uuid.uuid4() for name in ("alice", "bob", "admin")}
    async with factory() as db:
        for name, uid in ids.items():
            db.add(User(id=uid, email=f"{name}@example.test", role="admin" if name == "admin" else "user", email_verified=True))
        await db.commit()
    return {k: str(v) for k, v in ids.items()}


class LedgerFake:
    """Stand-in for CreditManagementService's balance/debit/refund on SQLite.

    The real ledger matches users with CAST(user_id AS TEXT), which differs between PostgreSQL and
    SQLite's UUID storage. This fake keeps the important property: every movement is a real
    credit_transactions row written in the CALLER's session (flush, commit only if auto_commit), so
    rollbacks and the job/debit atomicity are exercised for real.
    """

    SIGN = {CreditTransactionType.CREDIT: 1, CreditTransactionType.REFUND: 1, CreditTransactionType.DEBIT: -1}

    @classmethod
    async def get_user_balance(cls, db, user_id) -> Decimal:
        rows = (await db.execute(select(CreditTransaction).where(CreditTransaction.user_id == uuid.UUID(str(user_id))))).scalars().all()
        return sum((Decimal(r.amount) * cls.SIGN[r.transaction_type] for r in rows), Decimal(0))

    @classmethod
    async def _move(cls, kind, db, user_id, amount, description, job_id=None, auto_commit=True, **_ignored):
        amount = Decimal(str(amount))
        after = await cls.get_user_balance(db, user_id) + amount * cls.SIGN[kind]
        if after < 0:
            raise ValueError("Insufficient credits")
        txn = CreditTransaction(id=str(uuid.uuid4()), user_id=uuid.UUID(str(user_id)), transaction_type=kind, amount=amount,
                                balance_after=after, description=description, job_id=job_id)
        db.add(txn)
        await db.flush()
        if auto_commit:
            await db.commit()
        return txn

    @classmethod
    def install(cls, monkeypatch):
        async def debit(db, user_id, amount, description, **kw):
            return await cls._move(CreditTransactionType.DEBIT, db, user_id, amount, description, **kw)

        async def refund(db, user_id, amount, description, **kw):
            return await cls._move(CreditTransactionType.REFUND, db, user_id, amount, description, **kw)

        monkeypatch.setattr(CreditManagementService, "get_user_balance", staticmethod(cls.get_user_balance))
        monkeypatch.setattr(CreditManagementService, "debit_credits", staticmethod(debit))
        monkeypatch.setattr(CreditManagementService, "refund_credits", staticmethod(refund))


@pytest.fixture(autouse=True)
def ledger(monkeypatch):
    LedgerFake.install(monkeypatch)


async def seed_balance(factory, user_id, amount):
    async with factory() as db:
        await LedgerFake._move(CreditTransactionType.CREDIT, db, user_id, amount, "seed")


async def balance(factory, user_id) -> Decimal:
    async with factory() as db:
        return await LedgerFake.get_user_balance(db, user_id)


async def seed_news(factory):
    async with factory() as db:
        rows = [
            ("TCS", "TCS wins large deal", "VERY_POSITIVE", 0.9),
            ("INFY", "Infosys growth strong", "POSITIVE", 0.4),
            ("HDFCBANK", "HDFC loss warning", "VERY_NEGATIVE", -0.8),
            ("RELIANCE", "Reliance flat", "NEUTRAL", 0.0),
        ]
        for symbol, title, label, score in rows:
            db.add(ScreenerNews(symbol=symbol, stock_name=symbol, news_date=TODAY, title=title, summary=None,
                                url=f"https://news.test/{symbol}", source="Test", sentiment_label=label, sentiment_score=score))
        db.add(ScreenerAnnouncements(symbol="TCS", stock_name="TCS", exchange="NSE", announce_date=TODAY,
                                     title="Board meeting", url="https://nse.test/tcs", category="Board"))
        await db.commit()


def _screener_deps():
    route = next(r for r in ai_screener.router.routes if r.path == "/run")
    return [d.dependency for d in route.dependencies]


@pytest_asyncio.fixture
async def client(factory, users, monkeypatch):
    monkeypatch.setattr(ai_screener, "_session_factory", factory)
    monkeypatch.setattr(screener_service, "_utcnow", lambda: datetime(2026, 12, 7, 12, tzinfo=timezone.utc))
    app = FastAPI()
    app.include_router(ai_screener.router, prefix=BASE)
    state = {"plan": "PRO", "trial": False, "feature_denied": set()}

    async def override_db():
        async with factory() as db:
            yield db

    def current(request: Request):
        name = request.headers.get("x-test-user")
        if name not in users:
            raise HTTPException(status_code=401, detail="Not authenticated")
        return {"user_id": users[name], "role": "admin" if name == "admin" else "user"}

    def admin(request: Request):
        user = current(request)
        if user["role"] != "admin":
            raise HTTPException(status_code=403, detail="Admin access required")
        return user

    def entitlements():
        return {"plan_code": state["plan"], "is_trial": state["trial"], "features": {}}

    feature_dep, _control_dep = _screener_deps()

    def feature(request: Request):
        if current(request)["user_id"] in state["feature_denied"]:
            raise HTTPException(status_code=403, detail={"code": "FEATURE_DISABLED"})
        return {}

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = current
    app.dependency_overrides[get_admin_user] = admin
    app.dependency_overrides[get_user_entitlements] = entitlements
    app.dependency_overrides[feature_dep] = feature  # the AC-2 control dependency stays REAL
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        http.state = state
        yield http


def as_user(name):
    return {"x-test-user": name}


async def jobs(factory, job_type="AI_SCREENER"):
    async with factory() as db:
        return (await db.execute(select(JobStatus).where(JobStatus.job_type == job_type))).scalars().all()


async def txns(factory):
    async with factory() as db:
        return (await db.execute(select(CreditTransaction).order_by(CreditTransaction.created_at))).scalars().all()


# ------------------------------------------------------------------ schema alignment

def test_migration_adds_exactly_the_columns_the_models_use():
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261228_ai_screener_legacy_columns.py"
    spec = importlib.util.spec_from_file_location("ai_screener_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == "20261226_platform_settings_singleton"
    added = {(t, c) for t, cols in migration.COLUMNS.items() for c, _ in cols}
    assert len(added) == 11
    for table, column in added:
        assert column in Base.metadata.tables[table].c, f"{table}.{column} missing from the model"
    assert Base.metadata.tables["screener_runs"].c.user_id.nullable


# ------------------------------------------------------------------ authentication & routing

@pytest.mark.asyncio
async def test_every_endpoint_requires_authentication(client):
    for method, path in [
        ("post", f"{BASE}/run?mode=basic&depth=light"), ("get", f"{BASE}/history"), ("get", f"{BASE}/status"),
        ("get", f"{BASE}/news/top-positive?date=2026-12-07"), ("get", f"{BASE}/news/top-negative?date=2026-12-07"),
        ("get", f"{BASE}/news/search?query=TCS"), ("get", f"{BASE}/announcements/latest"), ("get", f"{BASE}/{uuid.uuid4()}"),
        ("post", f"{BASE}/admin/run?type=news"),
    ]:
        response = await getattr(client, method)(path)
        assert response.status_code == 401, (path, response.status_code)


@pytest.mark.asyncio
async def test_real_auth_dependency_rejects_anonymous_reads():
    app = FastAPI()
    app.include_router(ai_screener.router, prefix=BASE)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        for path in ("/status", "/news/top-positive?date=2026-12-07", "/announcements/latest", "/history"):
            assert (await http.get(BASE + path)).status_code in (401, 403)


@pytest.mark.asyncio
async def test_status_route_is_not_shadowed_by_job_id(client):
    response = await client.get(f"{BASE}/status", headers=as_user("alice"))
    assert response.status_code == 200
    assert response.json() == {
        "news": {"last_run": None, "status": "never_run", "finished_at": None, "error": None},
        "announcements": {"last_run": None, "status": "never_run", "finished_at": None, "error": None},
    }


def test_run_route_keeps_feature_and_control_dependencies():
    names = [getattr(d, "__qualname__", "") for d in _screener_deps()]
    assert any("require_feature" in n for n in names)
    assert any("build_screener_dependency" in n for n in names)


# ------------------------------------------------------------------ run: credits, plan gate, quotas

@pytest.mark.asyncio
async def test_run_debits_once_and_completes_with_stored_data(client, factory, users):
    await seed_balance(factory, users["alice"], 100)
    await seed_news(factory)
    response = await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("alice"))
    assert response.status_code == 202, response.text
    body = response.json()
    cost = Decimal(str(body["cost"]))
    assert body["status"] == "accepted" and body["poll_url"] == f"{BASE}/{body['job_id']}"
    assert await balance(factory, users["alice"]) == Decimal(100) - cost

    [job] = await jobs(factory)
    debits = [t for t in await txns(factory) if t.transaction_type == CreditTransactionType.DEBIT]
    assert len(debits) == 1 and job.debit_txn_id == debits[0].id and debits[0].job_id == job.id

    status = (await client.get(f"{BASE}/{body['job_id']}", headers=as_user("alice"))).json()
    assert status["status"] == "COMPLETED" and status["mode"] == "basic" and status["cost"] == float(cost)
    result = status["result"]
    assert [n["symbol"] for n in result["top_positive_news"]] == ["TCS", "INFY"]
    assert [n["symbol"] for n in result["top_negative_news"]] == ["HDFCBANK"]
    assert result["latest_announcements"][0]["nse_link"] == "https://nse.test/tcs"
    assert result["analysis_date"] == "2026-12-07"


@pytest.mark.asyncio
async def test_insufficient_credits_is_402_and_writes_nothing(client, factory, users):
    response = await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("alice"))
    assert response.status_code == 402
    assert await jobs(factory) == [] and [t for t in await txns(factory) if t.transaction_type == CreditTransactionType.DEBIT] == []


@pytest.mark.asyncio
async def test_validation_and_plan_gate_errors_keep_their_status(client, factory, users):
    await seed_balance(factory, users["alice"], 100)
    assert (await client.post(f"{BASE}/run?mode=bogus&depth=light", headers=as_user("alice"))).status_code == 400
    client.state["plan"] = "FREE"
    response = await client.post(f"{BASE}/run?mode=advanced&depth=light", headers=as_user("alice"))
    assert response.status_code == 402 and response.json()["detail"]["code"] == "PLAN_REQUIRED"
    client.state.update(plan="PRO", trial=True)
    assert (await client.post(f"{BASE}/run?mode=premium&depth=deep", headers=as_user("alice"))).status_code == 402
    assert await jobs(factory) == [] and await balance(factory, users["alice"]) == Decimal(100)


@pytest.mark.asyncio
async def test_feature_denied_has_no_side_effects(client, factory, users):
    await seed_balance(factory, users["alice"], 100)
    client.state["feature_denied"].add(users["alice"])
    assert (await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("alice"))).status_code == 403
    assert await jobs(factory) == [] and await balance(factory, users["alice"]) == Decimal(100)


@pytest.mark.asyncio
async def test_ac2_daily_quota_is_enforced(client, factory, users, env):
    async with factory() as db:
        await save_config(db, AdminAISettingsUpdate(features={"ai_screener": FeatureControl(enabled=True, daily_per_user=1)}), None, env)
    await seed_balance(factory, users["alice"], 100)
    await seed_balance(factory, users["bob"], 100)
    assert (await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("alice"))).status_code == 202
    second = await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("alice"))
    assert second.status_code == 429 and second.json()["detail"]["code"] == "AI_USER_DAILY_LIMIT"
    assert (await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("bob"))).status_code == 202
    assert len([j for j in await jobs(factory) if str(j.user_id) == users["alice"]]) == 1


@pytest.mark.asyncio
async def test_ac2_runtime_switch_blocks_runs(client, factory, users, env):
    async with factory() as db:
        await save_config(db, AdminAISettingsUpdate(features={"ai_screener": FeatureControl(enabled=False)}), None, env)
    await seed_balance(factory, users["alice"], 100)
    assert (await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("alice"))).status_code == 503
    assert await jobs(factory) == []


# ------------------------------------------------------------------ ownership & history

@pytest.mark.asyncio
async def test_jobs_are_private_to_their_owner(client, factory, users):
    await seed_balance(factory, users["alice"], 100)
    job_id = (await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("alice"))).json()["job_id"]
    assert (await client.get(f"{BASE}/{job_id}", headers=as_user("bob"))).status_code == 404
    bob_history = (await client.get(f"{BASE}/history", headers=as_user("bob"))).json()
    assert bob_history["jobs"] == [] and bob_history["pagination"]["total_count"] == 0
    alice_history = (await client.get(f"{BASE}/history?mode=basic&sort_by=__class__", headers=as_user("alice"))).json()
    assert [j["job_id"] for j in alice_history["jobs"]] == [job_id]
    assert (await client.get(f"{BASE}/history?mode=advanced", headers=as_user("alice"))).json()["jobs"] == []


# ------------------------------------------------------------------ failures: refund exactly once

@pytest.mark.asyncio
async def test_failed_analysis_is_marked_failed_and_refunded_once(client, factory, users, monkeypatch):
    async def broken(*_a, **_k):
        raise RuntimeError("provider exploded with secret detail")

    monkeypatch.setattr(AIScreenerService, "build_analysis", staticmethod(broken))
    await seed_balance(factory, users["alice"], 100)
    job_id = (await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("alice"))).json()["job_id"]
    status = (await client.get(f"{BASE}/{job_id}", headers=as_user("alice"))).json()
    assert status["status"] == "FAILED"
    assert "secret detail" not in json.dumps(status)  # internal errors are not echoed to the user
    assert await balance(factory, users["alice"]) == Decimal(100)
    async with factory() as db:
        assert await AIScreenerService.fail_and_refund(db, job_id, users["alice"], "again") is False
    refunds = [t for t in await txns(factory) if t.transaction_type == CreditTransactionType.REFUND]
    assert len(refunds) == 1 and refunds[0].job_id == job_id


@pytest.mark.asyncio
async def test_job_row_failure_rolls_back_the_debit(client, factory, users, monkeypatch):
    original = CreditManagementService.debit_credits

    async def debit_then_fail(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("db went away")

    monkeypatch.setattr(CreditManagementService, "debit_credits", staticmethod(debit_then_fail))
    await seed_balance(factory, users["alice"], 100)
    response = await client.post(f"{BASE}/run?mode=basic&depth=light", headers=as_user("alice"))
    assert response.status_code == 500
    assert await balance(factory, users["alice"]) == Decimal(100) and await jobs(factory) == []


# ------------------------------------------------------------------ stored data endpoints

@pytest.mark.asyncio
async def test_news_and_announcement_endpoints_return_contract_shapes(client, factory):
    await seed_news(factory)
    headers = as_user("alice")
    positive = (await client.get(f"{BASE}/news/top-positive?date=2026-12-07", headers=headers)).json()
    assert positive["sentiment_type"] == "positive" and [i["symbol"] for i in positive["items"]] == ["TCS", "INFY"]
    assert positive["items"][0]["summary"] == "" and positive["items"][0]["date"] == "2026-12-07"
    negative = (await client.get(f"{BASE}/news/top-negative?date=2026-12-07", headers=headers)).json()
    assert [i["symbol"] for i in negative["items"]] == ["HDFCBANK"]
    search = (await client.get(f"{BASE}/news/search?query=reliance", headers=headers)).json()
    assert search["total"] == 1 and search["items"][0]["symbol"] == "RELIANCE"
    ann = (await client.get(f"{BASE}/announcements/latest?date=2026-12-07", headers=headers)).json()
    assert ann["total"] == 1 and ann["items"][0]["exchange"] == "NSE" and ann["items"][0]["bse_link"] is None
    assert (await client.get(f"{BASE}/news/top-positive?date=07-12-2026", headers=headers)).status_code == 400


# ------------------------------------------------------------------ admin refresh with mocked providers

@pytest.mark.asyncio
async def test_admin_refresh_with_mocked_providers(client, factory, users, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ai_screener_enabled", True, raising=False)
    calls = []

    async def fake_fetch(self, symbols, limit=10):
        calls.append(symbols)
        symbol = symbols[0]
        if symbol == "TCS":
            raise RuntimeError("provider timeout")  # one provider failure must not sink the run
        return [
            {"symbol": symbol, "stock_name": symbol, "news_date": TODAY, "title": f"{symbol} profit growth strong",
             "summary": None, "url": f"https://news.test/{symbol}", "source": "Fake"},
            {"symbol": symbol, "stock_name": symbol, "news_date": TODAY, "title": "no link", "url": None, "source": "Fake"},
        ]

    monkeypatch.setattr(NewsFetcherService, "fetch_and_normalize_news", fake_fetch)
    assert (await client.post(f"{BASE}/admin/run?type=news", headers=as_user("alice"))).status_code == 403
    response = await client.post(f"{BASE}/admin/run?type=news", headers=as_user("admin"))
    assert response.status_code == 202, response.text
    [job] = await jobs(factory, "ADMIN_AI_SCREENER")
    assert job.status == "COMPLETED"
    assert len(calls) == 5
    async with factory() as db:
        news = (await db.execute(select(ScreenerNews))).scalars().all()
        runs = (await db.execute(select(ScreenerRuns))).scalars().all()
    assert len(news) == 4 and all(n.sentiment_label in ("POSITIVE", "VERY_POSITIVE") for n in news)
    assert [(r.run_type, r.status, str(r.user_id)) for r in runs] == [("admin_news_refresh", "completed", users["admin"])]
    status = (await client.get(f"{BASE}/status", headers=as_user("alice"))).json()
    assert status["news"]["status"] == "completed" and status["announcements"]["status"] == "never_run"


@pytest.mark.asyncio
async def test_admin_refresh_failure_ends_failed(client, factory, monkeypatch):
    from app.services.ai_screener.storage import StorageService

    async def broken(*_a, **_k):
        raise RuntimeError("storage down")

    monkeypatch.setattr(StorageService, "store_announcements", broken)
    assert (await client.post(f"{BASE}/admin/run?type=announcements", headers=as_user("admin"))).status_code == 202
    [job] = await jobs(factory, "ADMIN_AI_SCREENER")
    assert job.status == "FAILED"
    async with factory() as db:
        [run] = (await db.execute(select(ScreenerRuns))).scalars().all()
    assert run.status == "failed" and "storage down" in run.error


def test_legacy_job_modules_import_cleanly():
    from app.services.ai_screener import job_handlers

    assert issubclass(job_handlers.AIScreenerError, Exception)
    assert callable(job_handlers._handle_job_failure)

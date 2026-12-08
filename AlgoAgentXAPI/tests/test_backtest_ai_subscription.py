"""Phase 5.1: subscription access + monthly allowance for Backtest AI Analysis.

Unlike the Phase 4 tests, entitlements here are resolved for real from ``plans`` and
``user_subscriptions`` (``get_user_entitlements``): nothing the client sends can change them.
In-memory SQLite, fake providers, no network.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.v1 import backtest_ai_analysis as api_module
from app.core import rate_limit
from app.core.dependencies import get_current_user, get_db
from app.db.base import Base
from app.db.models import Instrument, Plan, Strategy, User
from app.db.models.ai_usage import AIUsageLog, AIUsageStatus
from app.services.ai import gateway as gateway_module
from app.services.ai.backtest_analysis import service as service_module
from app.services.ai.backtest_analysis.service import BacktestAIAnalysisService
from app.services.ai.gateway import FEATURE_BACKTEST_AI_ANALYSIS, AIGateway, period_bounds
from app.services.ai.providers import ProviderRouter
from app.services.subscriptions.entitlements import resolve_plan_features

# Shared fakes/builders from the Phase 4 suite (helpers only; no test functions are imported).
from test_backtest_ai_analysis import FakeCredits, FakeProvider, _add_backtest, _cfg

TABLES = [
    "users", "user_feature_access", "feature_access_global_settings", "plans", "user_subscriptions", "strategies", "instruments", "performance_metrics", "trades",
    "job_status", "credit_transactions", "ai_usage_logs", "backtest_ai_analyses",
]
PREFIX = "/api/v1/backtests"
EXPECTED = {"FREE": (False, 0), "BASIC": (True, 3), "PRO": (True, 15), "PREMIUM": (True, 40), "ULTIMATE": (True, 100)}
NOW = datetime.now(timezone.utc)


@pytest_asyncio.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in TABLES]))
    yield sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def world(factory):
    users = {name: uuid.uuid4() for name in ("alice", "bob")}
    plans: dict[tuple[str, str], uuid.UUID] = {}
    async with factory() as db:
        for name, uid in users.items():
            db.add(User(id=uid, email=f"{name}@private.example", role="user", email_verified=True))
        for code in EXPECTED:
            for period in (("NONE",) if code == "FREE" else ("MONTHLY", "YEARLY")):
                plan_id = uuid.uuid4()
                plans[(code, period)] = plan_id
                db.add(Plan(id=plan_id, code=code, billing_period=period, price_inr=0, price_usd=0, features={}, is_active=True))
        db.add(Strategy(id="strat-1", name="EMA Cross"))
        db.add(Instrument(id=1, symbol="XAUUSD", asset_class="METAL", account_currency="USD", currency_symbol="$"))
        await db.commit()
    backtests = {"alice": await _add_backtest(factory, users["alice"], trades=40)}
    return SimpleNamespace(users=users, plans=plans, backtest_id=backtests["alice"])


async def subscribe(factory, world, user, code, *, period="MONTHLY", status="ACTIVE", end_at=None):
    """Subscription row as the billing code writes it (user_id compared as text by the resolver)."""
    async with factory() as db:
        await db.execute(text(
            "INSERT INTO user_subscriptions (id, user_id, plan_id, status, start_at, end_at, plan_code_snapshot, billing_period_snapshot) "
            "VALUES (:id, :uid, :pid, :status, :start, :end, :code, :period)"
        ), {
            "id": uuid.uuid4().hex, "uid": str(world.users[user]), "pid": world.plans[(code, period)].hex, "status": status,
            "start": NOW - timedelta(days=40), "end": end_at or NOW + timedelta(days=30), "code": code, "period": period,
        })
        await db.commit()


async def set_plan_features(factory, world, code, features, period="MONTHLY"):
    async with factory() as db:
        plan = await db.get(Plan, world.plans[(code, period)])
        plan.features = features
        await db.commit()


async def seed_usage(factory, user_id, count, *, created_at=None, status=AIUsageStatus.SUCCESS):
    async with factory() as db:
        for _ in range(count):
            db.add(AIUsageLog(user_id=user_id, feature=FEATURE_BACKTEST_AI_ANALYSIS, status=status, request_key=uuid.uuid4().hex,
                              created_at=created_at or NOW))
        await db.commit()


@pytest.fixture
def state():
    return SimpleNamespace(cfg=_cfg(), cost=0, credits=FakeCredits(), provider=FakeProvider())


@pytest_asyncio.fixture
async def client(factory, world, state):
    rate_limit.reset_local_limits()
    app = FastAPI()
    app.include_router(api_module.router, prefix=PREFIX)

    async def override_db():
        async with factory() as db:
            yield db

    async def override_user(request: Request):
        name = request.headers.get("x-test-user")
        if name not in world.users:
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")
        return {"user_id": str(world.users[name]), "role": "user"}

    def override_service(db: AsyncSession = Depends(get_db)):
        router = ProviderRouter([state.provider])

        async def cost_lookup(_db, _op):
            return state.cost

        # Real entitlement loader (default) + real plan allowances; only cost and credits are faked.
        gateway = AIGateway(db, router, config=state.cfg, cost_lookup=cost_lookup, credits=state.credits)
        return BacktestAIAnalysisService(db, router, gateway=gateway, config=state.cfg)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[api_module.get_backtest_ai_analysis_service] = override_service
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
    rate_limit.reset_local_limits()


def H(name="alice"):
    return {"x-test-user": name}


async def post(client, world, suffix="", **kw):
    return await client.post(f"{PREFIX}/{world.backtest_id}/ai-analysis{suffix}", headers=H(), **kw)


async def feature(client, world, user="alice"):
    return (await client.get(f"{PREFIX}/{world.backtest_id}/ai-analysis", headers=H(user))).json()["data"]


def detail(resp):
    return resp.json()["detail"]


# ================================================================== plan defaults

def test_default_plan_allowances():
    for code, (access, limit) in EXPECTED.items():
        features = resolve_plan_features(code, {})
        assert (features["backtest_ai_analysis_access"], features["monthly_backtest_ai_analyses"]) == (access, limit)
        assert "backtest_ai_analysis_daily_limit" not in features
    # Missing / legacy keys resolve safely; AI Screener stays independent.
    pro = resolve_plan_features("PRO", {"ai_screener_access": False, "daily_ai_screener_runs": 2})
    assert pro["monthly_backtest_ai_analyses"] == 15 and pro["ai_screener_access"] is False
    assert resolve_plan_features("ADMIN_CUSTOM", {})["backtest_ai_analysis_access"] is False


# ================================================================== FREE / lapsed subscriptions

@pytest.mark.asyncio
async def test_free_user_is_blocked_with_upgrade_details(client, world, state):
    resp = await post(client, world)
    assert resp.status_code == 403
    d = detail(resp)
    assert d["code"] == "AI_FEATURE_NOT_INCLUDED" and d["reason"] == "PLAN_NOT_ELIGIBLE" and d["current_plan"] == "FREE"
    assert d["recommended_upgrade"] == {"plan_code": "BASIC", "limit": 3, "upgrade_url": "/pricing"}
    assert (await post(client, world, "/regenerate")).status_code == 403
    assert state.provider.calls == []

    data = await feature(client, world)
    assert data["feature"]["access"] is False and data["feature"]["reason"] == "PLAN_NOT_ELIGIBLE"
    assert {p["plan_code"]: (p["access"], p["limit"]) for p in data["plans"]} == EXPECTED


@pytest.mark.asyncio
async def test_client_cannot_bypass_with_forged_plan_data(client, world, state):
    forged = {"plan": "ULTIMATE", "monthly_backtest_ai_analyses": 999, "used": 0, "regenerate": True}
    headers = {**H(), "x-plan": "ULTIMATE", "x-remaining": "999"}
    for suffix in ("", "/regenerate"):
        resp = await client.post(f"{PREFIX}/{world.backtest_id}/ai-analysis{suffix}?plan=ULTIMATE&limit=999", json=forged, headers=headers)
        assert resp.status_code == 403
    assert state.provider.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status,end_offset,reason", [
    ("ACTIVE", -1, "SUBSCRIPTION_EXPIRED"),
    ("EXPIRED", -1, "SUBSCRIPTION_EXPIRED"),
    ("CANCELLED", 10, "SUBSCRIPTION_CANCELLED"),
])
async def test_lapsed_subscription_resolves_to_free(client, world, state, factory, status, end_offset, reason):
    await subscribe(factory, world, "alice", "ULTIMATE", status=status, end_at=NOW + timedelta(days=end_offset))
    resp = await post(client, world)
    assert resp.status_code == 403 and detail(resp)["reason"] == reason and detail(resp)["current_plan"] == "FREE"
    assert state.provider.calls == []


@pytest.mark.asyncio
async def test_saved_analysis_stays_viewable_after_expiry_without_model_calls(client, world, state, factory):
    await subscribe(factory, world, "alice", "PRO")
    assert (await post(client, world)).status_code == 201
    async with factory() as db:
        await db.execute(text("UPDATE user_subscriptions SET end_at = :past"), {"past": NOW - timedelta(days=1)})
        await db.commit()

    data = await feature(client, world)
    assert data["analysis"] is not None and data["feature"]["access"] is False
    cached = await post(client, world)  # identical data: served from the saved analysis
    assert cached.status_code == 200 and cached.json()["data"]["cached"] is True
    assert (await post(client, world, "/regenerate")).status_code == 403
    assert len(state.provider.calls) == 1


# ================================================================== per-plan monthly allowances

@pytest.mark.asyncio
async def test_basic_allows_exactly_three_per_month(client, world, state, factory):
    await subscribe(factory, world, "alice", "BASIC")
    assert (await post(client, world)).status_code == 201  # first-time generation = 1 use
    assert (await post(client, world)).status_code == 200  # cached: free
    assert (await post(client, world, "/regenerate")).status_code == 201  # 2
    assert (await post(client, world, "/regenerate")).status_code == 201  # 3
    resp = await post(client, world, "/regenerate")
    assert resp.status_code == 429
    d = detail(resp)
    assert d["code"] == "AI_MONTHLY_LIMIT" and (d["current_plan"], d["limit"], d["used"], d["remaining"]) == ("BASIC", 3, 3, 0)
    _, reset = period_bounds("month")
    assert d["resets_at"] == reset.isoformat() and d["limit_period"] == "month"
    assert d["recommended_upgrade"]["plan_code"] == "PRO" and d["recommended_upgrade"]["limit"] == 15
    assert len(state.provider.calls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("code,limit,upgrade", [("PRO", 15, "PREMIUM"), ("PREMIUM", 40, "ULTIMATE"), ("ULTIMATE", 100, None)])
async def test_paid_tier_limits(client, world, state, factory, code, limit, upgrade):
    await subscribe(factory, world, "alice", code)
    await seed_usage(factory, world.users["alice"], limit - 1)
    status = (await feature(client, world))["feature"]
    assert (status["current_plan"], status["limit"], status["used"], status["remaining"]) == (code, limit, limit - 1, 1)
    assert (await post(client, world)).status_code == 201
    resp = await post(client, world, "/regenerate")
    assert resp.status_code == 429 and detail(resp)["limit"] == limit
    assert (detail(resp)["recommended_upgrade"] or {}).get("plan_code") == upgrade


@pytest.mark.asyncio
async def test_admin_configured_allowance_and_access_are_enforced(client, world, state, factory):
    await subscribe(factory, world, "alice", "PRO")
    await set_plan_features(factory, world, "PRO", {"backtest_ai_analysis_access": True, "monthly_backtest_ai_analyses": 1})
    assert (await post(client, world)).status_code == 201
    assert (await post(client, world, "/regenerate")).status_code == 429

    for period in ("MONTHLY", "YEARLY"):
        await set_plan_features(factory, world, "PRO", {"backtest_ai_analysis_access": False, "monthly_backtest_ai_analyses": 50}, period=period)
    resp = await post(client, world, "/regenerate")
    assert resp.status_code == 403 and detail(resp)["reason"] == "PLAN_NOT_ELIGIBLE"

    await set_plan_features(factory, world, "FREE", {"backtest_ai_analysis_access": True, "monthly_backtest_ai_analyses": 2}, period="NONE")
    plans = {p["plan_code"]: p["limit"] for p in (await feature(client, world))["plans"]}
    assert plans["FREE"] == 2 and plans["PRO"] == 0


@pytest.mark.asyncio
async def test_annual_subscription_gets_the_monthly_allowance(client, world, state, factory):
    await subscribe(factory, world, "alice", "PRO", period="YEARLY", end_at=NOW + timedelta(days=300))
    status = (await feature(client, world))["feature"]
    assert (status["limit"], status["limit_period"], status["remaining"]) == (15, "month", 15)


@pytest.mark.asyncio
async def test_previous_month_usage_does_not_count(client, world, state, factory):
    await subscribe(factory, world, "alice", "BASIC")
    start, _ = period_bounds("month")
    await seed_usage(factory, world.users["alice"], 3, created_at=start - timedelta(seconds=1))
    assert (await feature(client, world))["feature"]["remaining"] == 3
    assert (await post(client, world)).status_code == 201


def test_period_bounds_are_utc_calendar_months():
    assert period_bounds("month", datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)) == (
        datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert period_bounds("month", datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc))[1] == datetime(2026, 3, 1, tzinfo=timezone.utc)
    assert period_bounds("day", datetime(2026, 5, 4, 13, 0, tzinfo=timezone.utc))[1] == datetime(2026, 5, 5, tzinfo=timezone.utc)


# ================================================================== quota accounting

@pytest.mark.asyncio
async def test_reading_and_cache_hits_never_consume_quota(client, world, state, factory):
    await subscribe(factory, world, "alice", "BASIC")
    assert (await post(client, world)).status_code == 201
    for _ in range(3):
        await feature(client, world)
        assert (await post(client, world)).status_code == 200
    assert (await feature(client, world))["feature"]["used"] == 1 and len(state.provider.calls) == 1


@pytest.mark.asyncio
async def test_failed_provider_call_releases_the_reserved_use(client, world, state, factory):
    await subscribe(factory, world, "alice", "BASIC")
    await seed_usage(factory, world.users["alice"], 2)
    state.provider.fail_kind = "server_error"
    assert (await post(client, world)).status_code == 503
    status = (await feature(client, world))["feature"]
    assert (status["used"], status["remaining"]) == (2, 1)
    async with factory() as db:  # the attempt is still logged
        failed = (await db.execute(select(func.count()).select_from(AIUsageLog).where(AIUsageLog.status == AIUsageStatus.FAILED))).scalar()
    assert failed == 1
    state.provider.fail_kind = None
    assert (await post(client, world)).status_code == 201


@pytest.mark.asyncio
async def test_failed_attempts_are_still_rate_limited(client, world, state, factory, monkeypatch):
    monkeypatch.setattr(service_module, "GENERATION_ATTEMPTS", rate_limit.Limit("bt_ai_attempt_test", 2, 3600))
    await subscribe(factory, world, "alice", "BASIC")
    state.provider.fail_kind = "timeout"
    assert [(await post(client, world)).status_code for _ in range(2)] == [503, 503]
    resp = await post(client, world)
    assert resp.status_code == 429 and detail(resp)["code"] == "AI_RATE_LIMITED"
    assert (await feature(client, world))["feature"]["used"] == 0  # failures never used the allowance


@pytest.mark.asyncio
async def test_concurrent_requests_cannot_exceed_the_allowance(client, world, state, factory):
    await subscribe(factory, world, "alice", "BASIC")
    await seed_usage(factory, world.users["alice"], 1)  # 2 of 3 left
    extra = [await _add_backtest(factory, world.users["alice"], trades=12, start_trade_id=10_000 * (i + 1)) for i in range(5)]
    responses = await asyncio.gather(*[client.post(f"{PREFIX}/{bid}/ai-analysis", headers=H()) for bid in extra])
    codes = sorted(r.status_code for r in responses)
    assert codes == [201, 201, 429, 429, 429], codes
    assert (await feature(client, world))["feature"]["used"] == 3


@pytest.mark.asyncio
async def test_gateway_reservations_are_serialised_per_user(factory, world):
    """Direct gateway check: parallel reservations (separate sessions) never exceed the limit."""
    async def loader(_db, _uid):
        return SimpleNamespace(plan_code="BASIC", subscription_active=True, features={"backtest_ai_analysis_access": True, "monthly_backtest_ai_analyses": 3})

    async def reserve(i):
        async with factory() as db:
            gw = AIGateway(db, ProviderRouter([FakeProvider()]), config=_cfg(), entitlements_loader=loader, credits=FakeCredits())
            try:
                await gw.reserve(FEATURE_BACKTEST_AI_ANALYSIS, world.users["bob"], idempotency_key=f"k{i}")
                return "ok"
            except HTTPException as exc:
                return exc.status_code

    results = await asyncio.gather(*[reserve(i) for i in range(8)])
    assert results.count("ok") == 3 and results.count(429) == 5


# ================================================================== ownership & credits

@pytest.mark.asyncio
async def test_cross_user_requests_are_404_and_use_no_quota(client, world, state, factory):
    await subscribe(factory, world, "bob", "ULTIMATE")
    for suffix in ("", "/regenerate"):
        resp = await client.post(f"{PREFIX}/{world.backtest_id}/ai-analysis{suffix}", headers=H("bob"))
        assert resp.status_code == 404
    assert (await client.get(f"{PREFIX}/{world.backtest_id}/ai-analysis", headers=H("bob"))).status_code == 404
    assert state.provider.calls == []
    async with factory() as db:
        assert (await db.execute(select(func.count()).select_from(AIUsageLog))).scalar() == 0


@pytest.mark.asyncio
async def test_included_analyses_never_touch_the_wallet_by_default(client, world, state, factory):
    await subscribe(factory, world, "alice", "PRO")
    assert (await post(client, world)).status_code == 201
    assert (await post(client, world)).status_code == 200
    assert (await post(client, world, "/regenerate")).status_code == 201
    assert state.credits.consumed == [] and state.credits.restored == []
    assert (await feature(client, world))["feature"]["charging_enabled"] is False


@pytest.mark.asyncio
async def test_configured_credit_cost_charged_once_beyond_allowance_and_refunded_on_failure(client, world, state, factory):
    await subscribe(factory, world, "alice", "PRO")
    state.cost = 2
    status = (await feature(client, world))["feature"]
    assert (status["charging_enabled"], status["credits_per_request"]) == (True, 2)  # visible before generating
    assert status["charged_after_allowance"] is True
    # AC-1: the 15 analyses in PRO's monthly allowance are covered by the plan, never charged.
    await seed_usage(factory, world.users["alice"], 15)
    assert (await feature(client, world))["feature"]["remaining"] == 0
    assert (await post(client, world)).status_code == 201  # paid overage
    assert (await post(client, world)).status_code == 200  # cached: no charge
    assert [c[1] for c in state.credits.consumed] == [2]
    state.provider.fail_kind = "server_error"
    assert (await post(client, world, "/regenerate")).status_code == 503
    assert len(state.credits.consumed) == 2 and len(state.credits.restored) == 1
    assert state.credits.restored[0][1] == state.credits.consumed[1][2]  # the failed request's own charge

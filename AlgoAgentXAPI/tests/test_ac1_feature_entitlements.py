"""AC-1: centralized Pricing Master entitlements and the 12-feature access matrix.

Pure tests always run. PostgreSQL tests reuse the disposable-schema fixture of
``test_feature_access`` and run only when FEATURE_ACCESS_TEST_DATABASE_URL is set.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from sqlalchemy import select, text

from app.services.feature_access import (
    FEATURE_DEFAULT_MODES,
    FEATURE_KEYS,
    LEGACY_FEATURE_KEYS,
    STATE_ACCESS_RESTRICTED,
    STATE_AVAILABLE,
    STATE_UNAVAILABLE,
    STATE_UPGRADE_REQUIRED,
    override_is_active,
    resolve_access,
    resolve_feature_state,
)
from app.services.subscriptions.entitlements import FEATURE_TO_ENTITLEMENT, PLAN_ORDER, resolve_plan_features

from test_feature_access import DB_URL, _feature_deps, _h, _signup, env, requires_pg  # noqa: F401  (fixture)

TIERS = ("FREE", "BASIC", "PRO", "PREMIUM", "ULTIMATE")
MATRIX = (
    "backtesting", "funded_backtesting", "backtest_ai_analysis", "ai_screener", "support_ai", "strategy_builder",
    "strategy_publishing", "brokers", "alerts", "live_trading", "advanced_exports", "community_strategies",
)


# ================================================================== plan entitlements (5 tiers)

@pytest.mark.parametrize("code,access,monthly", [
    ("FREE", False, 0), ("BASIC", True, 3), ("PRO", True, 15), ("PREMIUM", True, 40), ("ULTIMATE", True, 100),
])
def test_backtest_ai_defaults_per_tier(code, access, monthly):
    features = resolve_plan_features(code, {})
    assert features["backtest_ai_analysis_access"] is access
    assert features["monthly_backtest_ai_analyses"] == monthly


@pytest.mark.parametrize("code", TIERS)
def test_existing_limits_unchanged_and_new_defaults_never_restrict(code):
    features = resolve_plan_features(code, {})
    # Existing AI Screener and Support AI daily entitlements are preserved exactly.
    assert features["daily_ai_screener_runs"] == {"FREE": 3, "BASIC": 5, "PRO": 20, "PREMIUM": 100, "ULTIMATE": 300}[code]
    assert features["support_ai_daily_messages"] == {"FREE": 10, "BASIC": 30, "PRO": 60, "PREMIUM": 150, "ULTIMATE": 300}[code]
    # New keys default to the pre-AC-1 behaviour: funded backtests on every plan, and a monthly
    # Support AI cap that cannot bind before the daily cap (30 x daily).
    assert features["funded_backtest_access"] is True
    assert features["monthly_support_ai_messages"] == 30 * features["support_ai_daily_messages"]


def test_admin_values_win_and_defaults_apply_only_when_missing():
    stored = {"monthly_backtest_ai_analyses": 7, "monthly_support_ai_messages": 25, "funded_backtest_access": False,
              "max_concurrent_backtests": 4, "max_date_range_days": 45, "monthly_strategy_requests": 1}
    features = resolve_plan_features("PRO", stored)
    assert (features["monthly_backtest_ai_analyses"], features["monthly_support_ai_messages"]) == (7, 25)
    assert features["funded_backtest_access"] is False
    assert (features["max_concurrent_backtests"], features["max_date_range_days"]) == (4, 45)
    assert features["monthly_strategy_requests"] == 1
    # Untouched keys keep the PRO defaults.
    assert features["daily_backtests"] == 50 and features["monthly_backtest_ai_analyses"] != 15
    # Access off forces the allowance to 0, so a stale allowance can never leak through.
    off = resolve_plan_features("PREMIUM", {"backtest_ai_analysis_access": False, "support_ai_access": False})
    assert off["monthly_backtest_ai_analyses"] == 0 and off["monthly_support_ai_messages"] == 0


def test_pricing_master_exposes_every_ac1_setting():
    from app.api.v1.admin_pricing import STRUCTURED_FEATURE_KEYS, PlanCreateRequest, PlanUpdateRequest

    required = {
        "daily_backtests", "max_concurrent_backtests", "max_date_range_days", "max_custom_strategies",
        "monthly_strategy_requests", "strategy_requests_access", "max_broker_connections", "brokers_access",
        "max_active_alerts", "alerts_access", "funded_backtest_access", "report_level", "export_results",
        "live_trading_access", "support_level", "priority_support", "ai_screener_access", "daily_ai_screener_runs",
        "backtest_ai_analysis_access", "monthly_backtest_ai_analyses", "support_ai_access",
        "support_ai_daily_messages", "monthly_support_ai_messages",
    }
    assert required <= STRUCTURED_FEATURE_KEYS
    for model in (PlanCreateRequest, PlanUpdateRequest):
        assert {"monthly_support_ai_messages", "funded_backtest_access", "price_usd", "included_credits"} <= set(model.model_fields)


# ================================================================== feature matrix + resolution policy

def test_matrix_contains_all_twelve_features_with_backward_compatible_defaults():
    assert set(FEATURE_KEYS) == set(MATRIX)
    assert FEATURE_KEYS[:3] == LEGACY_FEATURE_KEYS
    for key in FEATURE_KEYS:
        assert FEATURE_DEFAULT_MODES[key] == ("selected" if key in LEGACY_FEATURE_KEYS else "everyone")
        assert key in FEATURE_TO_ENTITLEMENT
    # Without a global row, a new feature is open and a legacy feature stays opt-in.
    assert resolve_access(None, None, "backtesting") is True
    assert resolve_access(None, None, "brokers") is False
    assert resolve_access(None, None) is False  # unknown feature: safest default


@pytest.mark.parametrize("operational,mode,override,plan_ok,expected", [
    # 1. operational kill switch beats a grant and a paid plan
    (False, "everyone", True, True, STATE_UNAVAILABLE),
    # 2. global disable beats a grant and a paid plan
    (True, "disabled", True, True, STATE_UNAVAILABLE),
    # 3. individual block beats everyone mode and a paid plan
    (True, "everyone", False, True, STATE_ACCESS_RESTRICTED),
    # 4. selected needs an active grant
    (True, "selected", None, True, STATE_ACCESS_RESTRICTED),
    (True, "selected", True, True, STATE_AVAILABLE),
    # 5. a grant never bypasses the plan
    (True, "selected", True, False, STATE_UPGRADE_REQUIRED),
    (True, "everyone", None, False, STATE_UPGRADE_REQUIRED),
    (True, "everyone", None, True, STATE_AVAILABLE),
])
def test_permission_resolution_policy(operational, mode, override, plan_ok, expected):
    state = resolve_feature_state("backtest_ai_analysis", operational=operational, mode=mode, override=override, plan_ok=plan_ok)
    assert state == expected


def test_override_expiry_boundaries():
    now = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
    assert override_is_active(None, now) is True
    assert override_is_active(now + timedelta(seconds=1), now) is True
    assert override_is_active(now, now) is False
    assert override_is_active(now - timedelta(days=1), now) is False
    assert override_is_active(datetime(2026, 12, 7), now) is True  # naive = UTC


def test_override_request_validation():
    from pydantic import ValidationError

    from app.api.v1.admin import UserFeatureAccessUpdateRequest, UserFeatureOverrideRequest

    future = datetime.now(timezone.utc) + timedelta(days=3)
    ok = UserFeatureOverrideRequest(feature="ai_screener", action="grant", expires_at=future, reason="Beta tester")
    assert ok.expires_at == future
    for bad in (
        {"feature": "ai_screener", "action": "grant", "reason": "x"},  # reason too short
        {"feature": "ai_screener", "action": "grant"},  # reason required
        {"feature": "ai_screener", "action": "enable", "reason": "valid reason"},
        {"feature": "ai_screener", "action": "grant", "reason": "valid reason", "expires_at": datetime.now(timezone.utc) - timedelta(minutes=1)},
        {"feature": "ai_screener", "action": "grant", "reason": "valid reason", "extra": 1},
    ):
        with pytest.raises(ValidationError):
            UserFeatureOverrideRequest(**bad)
    assert UserFeatureAccessUpdateRequest(funded_backtesting=False, reason="abuse").model_dump(exclude_none=True) == {
        "funded_backtesting": False, "reason": "abuse"}


# ================================================================== backend enforcement (route coverage)

EXPECTED_GATES = {
    ("POST", "/api/v1/backtests/run"): "backtesting",
    ("GET", "/api/v1/backtests/{backtest_id}/export/excel"): "advanced_exports",
    ("GET", "/api/v1/backtests/{backtest_id}/export/pdf"): "advanced_exports",
    ("POST", "/api/v1/backtests/{backtest_id}/ai-analysis"): "backtest_ai_analysis",
    ("POST", "/api/v1/backtests/{backtest_id}/ai-analysis/regenerate"): "backtest_ai_analysis",
    ("POST", "/api/v1/funded-backtests/run"): "funded_backtesting",
    ("POST", "/api/v1/funded-backtests/preview"): "funded_backtesting",
    ("GET", "/api/v1/funded-backtests/{run_id}/export/trades.csv"): "advanced_exports",
    ("GET", "/api/v1/funded-backtests/{run_id}/export/excel"): "advanced_exports",
    ("GET", "/api/v1/funded-backtests/{run_id}/export/pdf"): "advanced_exports",
    ("POST", "/api/v1/ai-screener/run"): "ai_screener",
    ("POST", "/api/v1/support-ai/conversations"): "support_ai",
    ("POST", "/api/v1/support-ai/conversations/{conversation_id}/messages"): "support_ai",
    ("POST", "/api/v1/user-strategies"): "strategy_builder",
    ("PATCH", "/api/v1/user-strategies/{strategy_id}"): "strategy_builder",
    ("POST", "/api/v1/user-strategies/{strategy_id}/duplicate"): "strategy_builder",
    ("POST", "/api/v1/user-strategies/{strategy_id}/verify"): "strategy_builder",
    ("POST", "/api/v1/user-strategies/{strategy_id}/publish"): "strategy_publishing",
    ("GET", "/api/v1/user-strategies/public"): "community_strategies",
    ("GET", "/api/v1/user-strategies/public/{strategy_id}"): "community_strategies",
}
# Reading / removing own data is never blocked by the matrix.
NEVER_GATED = {
    ("GET", "/api/v1/backtests/{backtest_id}/ai-analysis"),
    ("GET", "/api/v1/support-ai/status"),
    ("GET", "/api/v1/support-ai/conversations"),
    ("POST", "/api/v1/user-strategies/{strategy_id}/unpublish"),
    ("GET", "/api/v1/user-strategies"),
    ("GET", "/api/v1/funded-backtests/runs"),
}


@pytest.fixture(scope="module")
def app_routes():
    from app.main import app

    return {(method, route.path): route for route in app.routes if isinstance(route, APIRoute) for method in route.methods}


def test_every_ac1_usage_route_is_gated(app_routes):
    for (method, path), feature in EXPECTED_GATES.items():
        assert (method, path) in app_routes, f"{method} {path} not mounted"
        assert f"require_feature_{feature}" in _feature_deps(app_routes[(method, path)]), f"{method} {path} missing {feature} gate"
    for key in NEVER_GATED:
        assert key in app_routes and not _feature_deps(app_routes[key]), f"{key} must stay ungated"


def test_new_override_endpoint_is_admin_only(app_routes):
    route = app_routes[("POST", "/api/v1/admin/users/{user_id}/feature-access/overrides")]
    stack, names = list(route.dependant.dependencies), set()
    while stack:
        dep = stack.pop()
        names.add(getattr(dep.call, "__name__", ""))
        stack.extend(dep.dependencies)
    assert "get_admin_user" in names


# ================================================================== AI: monthly limits and no double charge

@pytest.mark.asyncio
@pytest.mark.parametrize("code", TIERS)
async def test_backtest_ai_monthly_limit_enforced_per_tier(code):
    """Real plan defaults through the real gateway (SQLite): exactly ``limit`` analyses a month."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.base import Base
    from app.db.models.ai_usage import AIUsageLog, AIUsageStatus
    from app.db.models.users import User
    from app.services.ai.gateway import FEATURE_BACKTEST_AI_ANALYSIS, AIGateway
    from app.services.ai.providers import ProviderRouter
    from test_ai_infrastructure import FakeCredits, FakeProvider, _cfg, _request

    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in ("users", "ai_usage_logs", "job_status")]))
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    features = resolve_plan_features(code, {})
    limit = features["monthly_backtest_ai_analyses"]

    async def loader(_db, _uid):
        from types import SimpleNamespace

        return SimpleNamespace(plan_code=code, features=features, subscription_active=code != "FREE")

    async def priced(_db, _op):
        return 0  # no admin credit rule: beyond the allowance is refused

    try:
        async with factory() as db:
            uid = uuid.uuid4()
            db.add(User(id=uid, email=f"{code.lower()}@example.test", role="user", email_verified=True))
            # Earlier usage this month (seeded) + last month's usage (must not count).
            for _ in range(max(limit - 1, 0)):
                db.add(AIUsageLog(user_id=uid, feature=FEATURE_BACKTEST_AI_ANALYSIS, status=AIUsageStatus.SUCCESS,
                                  request_key=uuid.uuid4().hex, created_at=datetime.now(timezone.utc)))
            db.add(AIUsageLog(user_id=uid, feature=FEATURE_BACKTEST_AI_ANALYSIS, status=AIUsageStatus.SUCCESS,
                              request_key=uuid.uuid4().hex, created_at=datetime.now(timezone.utc) - timedelta(days=40)))
            await db.commit()
            credits = FakeCredits()
            gw = AIGateway(db, ProviderRouter([FakeProvider()]), config=_cfg(), entitlements_loader=loader,
                           cost_lookup=priced, credits=credits)
            if limit == 0:
                with pytest.raises(HTTPException) as exc:
                    await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, str(uid), _request(), idempotency_key="x")
                assert exc.value.status_code == 403 and exc.value.detail["code"] == "AI_FEATURE_NOT_INCLUDED"
                assert exc.value.detail["recommended_upgrade"]["plan_code"] == "BASIC"
                return
            assert (await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, str(uid), _request(), idempotency_key="last")).credits_charged == 0
            with pytest.raises(HTTPException) as exc:
                await gw.run(FEATURE_BACKTEST_AI_ANALYSIS, str(uid), _request(), idempotency_key="over")
            assert exc.value.status_code == 429 and exc.value.detail["limit"] == limit and exc.value.detail["used"] == limit
            assert credits.consumed == []
    finally:
        await engine.dispose()


# ================================================================== PostgreSQL end-to-end

async def _probe_status(env, user_h, feature):
    """Admin layer of the real ``require_feature`` dependency (a GET skips the plan layer)."""
    import httpx
    from fastapi import Depends, FastAPI

    from app.core.dependencies import get_db, require_feature

    probe = FastAPI()
    probe.dependency_overrides[get_db] = env["app"].dependency_overrides[get_db]

    @probe.get("/probe", dependencies=[Depends(require_feature(feature))])
    async def _ok():
        return {"ok": True}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=probe), base_url="http://probe") as pc:
        return (await pc.get("/probe", headers=user_h)).status_code


async def _admin_override(client, admin_h, user_id, **body):
    return await client.post(f"/api/v1/admin/users/{user_id}/feature-access/overrides", headers=admin_h, json=body)


async def _create_plan(client, admin_h, code, period, **features):
    res = await client.post("/api/v1/admin/pricing/plans", headers=admin_h,
                            json={"code": code, "billing_period": period, "price_usd": 0 if code == "FREE" else 19,
                                  "included_credits": 10, **features})
    assert res.status_code == 200, res.text
    return res.json()["data"]


async def _subscribe(env, user_id, plan, *, end_at):
    async with env["Session"]() as db:
        await db.execute(text(
            "INSERT INTO user_subscriptions (id, user_id, plan_id, status, start_at, end_at, plan_code_snapshot, billing_period_snapshot) "
            "VALUES (:id, :uid, :pid, 'ACTIVE', :start, :end, :code, :period)"
        ), {"id": uuid.uuid4(), "uid": user_id, "pid": uuid.UUID(plan["id"]), "start": end_at - timedelta(days=30),
            "end": end_at, "code": plan["code"], "period": plan["billing_period"]})
        await db.commit()


@requires_pg
@pytest.mark.asyncio
async def test_new_features_default_open_and_global_modes_apply(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    user_h = _h(await env["token_for"](ids["existing"]))

    data = (await client.get("/api/v1/admin/feature-access/global", headers=admin_h)).json()["data"]
    modes = {f["key"]: f["mode"] for f in data["features"]}
    assert set(modes) == set(MATRIX) and data["plan_codes"] == list(PLAN_ORDER)
    assert all(modes[k] == "everyone" for k in MATRIX if k not in LEGACY_FEATURE_KEYS)
    ai = next(f for f in data["features"] if f["key"] == "backtest_ai_analysis")
    assert ai["plans"] == {"FREE": False, "BASIC": True, "PRO": True, "PREMIUM": True, "ULTIMATE": True}
    assert next(f for f in data["features"] if f["key"] == "backtesting")["plans"] is None  # not plan-gated

    # Existing users keep backtesting, AI screener and strategy tools exactly as before.
    for feature in ("backtesting", "ai_screener", "strategy_builder", "community_strategies"):
        assert await _probe_status(env, user_h, feature) == 200
    # AC-3: exports follow the plan's export_results flag even on GET (this user is on FREE).
    assert await _probe_status(env, user_h, "advanced_exports") == 402

    # Admin disables Backtesting: real API refuses before the endpoint body runs.
    res = await client.put("/api/v1/admin/feature-access/global/backtesting", headers=admin_h, json={"mode": "disabled"})
    assert res.status_code == 200
    res = await client.post("/api/v1/backtests/run", headers=user_h, json={})
    assert res.status_code == 403 and res.json()["detail"]["code"] == "FEATURE_DISABLED"
    states = (await client.get("/api/v1/users/me/features", headers=user_h)).json()["data"]["states"]
    assert states["backtesting"]["state"] == STATE_UNAVAILABLE and states["ai_screener"]["state"] == STATE_AVAILABLE

    # Selected-users mode: only individually granted users.
    await client.put("/api/v1/admin/feature-access/global/ai_screener", headers=admin_h, json={"mode": "selected"})
    res = await client.post("/api/v1/ai-screener/run?mode=basic&depth=light", headers=user_h)
    assert res.status_code == 403
    res = await _admin_override(client, admin_h, ids["existing"], feature="ai_screener", action="grant", reason="Pilot group")
    assert res.status_code == 200, res.text
    assert await _probe_status(env, user_h, "ai_screener") == 200


@requires_pg
@pytest.mark.asyncio
async def test_hard_disable_beats_grant_and_paid_plan(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    user_h = _h(await env["token_for"](ids["existing"]))
    ultimate = await _create_plan(client, admin_h, "ULTIMATE", "MONTHLY")
    await _subscribe(env, ids["existing"], ultimate, end_at=datetime.now(timezone.utc) + timedelta(days=20))

    await _admin_override(client, admin_h, ids["existing"], feature="funded_backtesting", action="grant", reason="VIP")
    await client.put("/api/v1/admin/feature-access/global/funded_backtesting", headers=admin_h, json={"mode": "disabled"})
    res = await client.post("/api/v1/funded-backtests/preview", headers=user_h, json={})
    assert res.status_code == 403 and res.json()["detail"]["code"] == "FEATURE_DISABLED"
    detail = (await client.get(f"/api/v1/admin/users/{ids['existing']}/feature-access", headers=admin_h)).json()["data"]
    assert detail["overrides"]["funded_backtesting"] is True
    assert detail["effective_details"]["funded_backtesting"]["state"] == STATE_UNAVAILABLE
    assert detail["plan"]["code"] == "ULTIMATE"

    # Individual block beats 'everyone' and the paid plan as well.
    await client.put("/api/v1/admin/feature-access/global/funded_backtesting", headers=admin_h, json={"mode": "everyone"})
    await _admin_override(client, admin_h, ids["existing"], feature="funded_backtesting", action="block", reason="Abuse review")
    assert (await client.post("/api/v1/funded-backtests/preview", headers=user_h, json={})).status_code == 403


@requires_pg
@pytest.mark.asyncio
async def test_temporary_override_expires_and_is_audited(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    user_h = _h(await env["token_for"](ids["existing"]))
    url = f"/api/v1/admin/users/{ids['existing']}/feature-access"
    expires = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()

    # Brokers is opt-in ('selected'): a 7-day grant opens the admin layer.
    res = await _admin_override(client, admin_h, ids["existing"], feature="brokers", action="grant",
                                expires_at=expires, reason="Trial for broker onboarding")
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["overrides"]["brokers"] is True
    assert data["override_details"]["brokers"]["active"] is True
    assert data["override_details"]["brokers"]["reason"] == "Trial for broker onboarding"
    assert data["history"][0]["action"] == "grant" and data["history"][0]["expires_at"]
    assert await _probe_status(env, user_h, "brokers") == 200
    counts = (await client.get("/api/v1/admin/feature-access/global", headers=admin_h)).json()["data"]["features"]
    assert next(f for f in counts if f["key"] == "brokers")["granted_users"] == 1

    # Time passes: the grant lapses and the user falls back to the global default.
    async with env["Session"]() as db:
        await db.execute(text("UPDATE user_feature_access SET expires_at = now() - interval '1 minute' WHERE user_id = :u"),
                         {"u": ids["existing"]})
        await db.commit()
    assert await _probe_status(env, user_h, "brokers") == 403
    data = (await client.get(url, headers=admin_h)).json()["data"]
    assert data["overrides"]["brokers"] is None and data["features"]["brokers"] is False
    assert data["override_details"]["brokers"]["active"] is False  # kept for the audit view
    me = (await client.get("/api/v1/users/me/features", headers=user_h)).json()["data"]
    assert me["states"]["brokers"]["admin_allowed"] is False
    counts = (await client.get("/api/v1/admin/feature-access/global", headers=admin_h)).json()["data"]["features"]
    assert next(f for f in counts if f["key"] == "brokers")["granted_users"] == 0
    users = (await client.get("/api/v1/admin/users", headers=admin_h)).json()["data"]["items"]
    assert next(u for u in users if u["id"] == str(ids["existing"]))["feature_access_overrides"]["brokers"] is None

    # Temporary block under 'everyone' (new feature), then clear back to the default.
    res = await _admin_override(client, admin_h, ids["existing"], feature="strategy_publishing", action="block",
                                expires_at=expires, reason="Spam publishing")
    assert res.json()["data"]["effective"]["strategy_publishing"] is False
    assert (await client.post(f"/api/v1/user-strategies/{uuid.uuid4()}/publish", headers=user_h)).status_code == 403
    res = await _admin_override(client, admin_h, ids["existing"], feature="strategy_publishing", action="clear",
                                reason="Review finished")
    data = res.json()["data"]
    assert data["overrides"]["strategy_publishing"] is None and data["effective"]["strategy_publishing"] is True
    clear = data["history"][0]
    assert (clear["action"], clear["old_enabled"], clear["new_enabled"], clear["reason"]) == ("clear", False, None, "Review finished")
    assert clear["changed_by_email"] == "admin@example.com"

    from app.db.models.user_feature_access import UserFeatureAccessAudit

    async with env["Session"]() as db:
        rows = (await db.execute(select(UserFeatureAccessAudit).where(UserFeatureAccessAudit.user_id == ids["existing"]))).scalars().all()
    assert sorted(r.action for r in rows) == ["block", "clear", "grant"] and all(r.reason for r in rows)


@requires_pg
@pytest.mark.asyncio
async def test_override_endpoint_validation_and_authorization(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    user_h = _h(await env["token_for"](ids["existing"]))
    uid = ids["existing"]
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    assert (await _admin_override(client, user_h, uid, feature="alerts", action="grant", reason="self grant")).status_code == 403
    assert (await client.post(f"/api/v1/admin/users/{uid}/feature-access/overrides",
                              json={"feature": "alerts", "action": "grant", "reason": "no auth"})).status_code in (401, 403)
    assert (await _admin_override(client, admin_h, uid, feature="alerts", action="grant")).status_code == 422
    assert (await _admin_override(client, admin_h, uid, feature="alerts", action="grant", reason="ok reason", expires_at=past)).status_code == 422
    assert (await _admin_override(client, admin_h, uid, feature="alerts", action="clear", reason="ok reason", expires_at=future)).status_code == 422
    assert (await _admin_override(client, admin_h, uid, feature="trading_bots", action="grant", reason="ok reason")).status_code == 404
    assert (await _admin_override(client, admin_h, uuid.uuid4(), feature="alerts", action="grant", reason="ok reason")).status_code == 404
    # Legacy PUT also accepts the new features, with an optional reason/expiry.
    res = await client.put(f"/api/v1/admin/users/{uid}/feature-access", headers=admin_h,
                           json={"support_ai": False, "reason": "Abusive prompts", "expires_at": future})
    assert res.status_code == 200 and res.json()["data"]["override_details"]["support_ai"]["reason"] == "Abusive prompts"
    res = await client.put(f"/api/v1/admin/users/{uid}/feature-access", headers=admin_h, json={"support_ai": True, "expires_at": past})
    assert res.status_code == 422
    # Nothing unauthorised changed anything.
    data = (await client.get(f"/api/v1/admin/users/{uid}/feature-access", headers=admin_h)).json()["data"]
    assert data["overrides"]["alerts"] is None and len(data["history"]) == 1


@requires_pg
@pytest.mark.asyncio
async def test_admin_configured_plan_entitlement_and_expired_subscription(env):
    """Pricing Master change is enforced by the API; an expired subscription resolves to FREE."""
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    free_user = await _signup(client, "free-funded@example.com")
    pro_user = await _signup(client, "pro-funded@example.com")
    lapsed_user = await _signup(client, "lapsed-funded@example.com")

    free = await _create_plan(client, admin_h, "FREE", "NONE")
    pro = await _create_plan(client, admin_h, "PRO", "MONTHLY")
    assert free["funded_backtest_access"] is True and free["monthly_support_ai_messages"] == 300  # defaults
    res = await client.patch(f"/api/v1/admin/pricing/plans/{free['id']}", headers=admin_h,
                             json={"funded_backtest_access": False, "monthly_support_ai_messages": 50})
    assert res.status_code == 200 and res.json()["data"]["funded_backtest_access"] is False
    assert res.json()["data"]["monthly_support_ai_messages"] == 50
    assert res.json()["data"]["price_usd"] == free["price_usd"]  # prices untouched by an entitlement edit

    await _subscribe(env, pro_user, pro, end_at=datetime.now(timezone.utc) + timedelta(days=10))
    await _subscribe(env, lapsed_user, pro, end_at=datetime.now(timezone.utc) - timedelta(days=1))

    res = await client.post("/api/v1/funded-backtests/preview", headers=_h(await env["token_for"](free_user)), json={})
    assert res.status_code == 402 and res.json()["detail"]["code"] == "UPGRADE_REQUIRED"
    assert res.json()["detail"]["required_plan"] == "PRO"  # lowest active plan row that includes it
    res = await client.post("/api/v1/funded-backtests/preview", headers=_h(await env["token_for"](lapsed_user)), json={})
    assert res.status_code == 402 and res.json()["detail"]["current_plan"] == "FREE"
    res = await client.post("/api/v1/funded-backtests/preview", headers=_h(await env["token_for"](pro_user)), json={})
    assert res.status_code not in (402, 403)  # gate passed; the body validates the (empty) request
    # Reading own funded runs is never plan-gated.
    states = (await client.get("/api/v1/users/me/features", headers=_h(await env["token_for"](free_user)))).json()["data"]["states"]
    assert states["funded_backtesting"]["state"] == STATE_UPGRADE_REQUIRED and states["funded_backtesting"]["admin_allowed"] is True

    # An individual grant does not bypass the plan.
    await _admin_override(client, admin_h, free_user, feature="funded_backtesting", action="grant", reason="Try it")
    res = await client.post("/api/v1/funded-backtests/preview", headers=_h(await env["token_for"](free_user)), json={})
    assert res.status_code == 402

"""Phase A: per-user feature access (brokers, live_trading, alerts).

Static tests (always run) verify which API routes carry the feature gate.

PostgreSQL tests run only when FEATURE_ACCESS_TEST_DATABASE_URL points at a DISPOSABLE
database (postgresql+asyncpg://...). Each test creates its own random schema, builds the
minimal tables it needs, applies the real Alembic migration, and drops the schema afterwards.
"""
from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path

import bcrypt
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute

DB_URL = os.getenv("FEATURE_ACCESS_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="FEATURE_ACCESS_TEST_DATABASE_URL not set")

VERSIONS_DIR = Path(__file__).resolve().parents[1] / "alembic" / "versions"
MIGRATION_PATH = VERSIONS_DIR / "20261204_user_feature_access.py"
GLOBAL_MIGRATION_PATH = VERSIONS_DIR / "20261208_feature_access_global_modes.py"
EXPIRY_MIGRATION_PATH = VERSIONS_DIR / "20261220_feature_override_expiry.py"
LEGACY_KEYS = ("brokers", "live_trading", "alerts")


def _legacy(mapping: dict) -> dict:
    """The original three features (AC-1 added nine more keys to every feature map)."""
    return {key: mapping[key] for key in LEGACY_KEYS}

GATED_PREFIXES = {
    "/api/v1/broker-accounts": "require_feature_brokers",
    "/api/v1/broker-instruments": "require_feature_brokers",
    "/api/v1/mt5-agent": "require_feature_brokers",
    "/api/v1/live/": "require_feature_live_trading",
    "/api/v1/live-trading": "require_feature_live_trading",
    "/api/v1/alerts": "require_feature_alerts",
}
# Intentionally ungated: broker OAuth browser redirects (state-verified) and MT5 agent
# endpoints authenticated by the agent token, plus the static agent download.
UNGATED_ALLOWLIST = {
    "/api/v1/broker-accounts/upstox/callback",
    "/api/v1/broker-accounts/ctrader/callback",
    "/api/v1/mt5-agent/download",
    "/api/v1/mt5-agent/heartbeat",
    "/api/v1/mt5-agent/alert-symbols",
    "/api/v1/mt5-agent/quotes",
    "/api/v1/mt5-agent/commands",
    "/api/v1/mt5-agent/command-result",
    "/api/v1/mt5-agent/order-result",
}


def _feature_deps(route: APIRoute) -> set[str]:
    found: set[str] = set()

    def walk(dependant):
        for dep in dependant.dependencies:
            name = getattr(dep.call, "__name__", "")
            if name.startswith("require_feature_"):
                found.add(name)
            walk(dep)

    walk(route.dependant)
    return found


@pytest.fixture(scope="module")
def app():
    from app.main import app as fastapi_app

    return fastapi_app


# ---------------------------------------------------------------- static route coverage

def test_every_feature_route_is_gated_except_allowlist(app):
    checked = 0
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        expected = next((dep for prefix, dep in GATED_PREFIXES.items() if route.path.startswith(prefix)), None)
        if expected is None:
            continue
        deps = _feature_deps(route)
        if route.path in UNGATED_ALLOWLIST:
            assert not deps, f"{route.path} should not be feature-gated"
            continue
        assert expected in deps, f"{sorted(route.methods)} {route.path} is missing {expected}"
        checked += 1
    assert checked > 80  # broker + live + alerts surface is large; guards against silent unmounting


def test_admin_and_core_product_routes_are_not_feature_gated(app):
    """Core routes never need an opt-in grant. AC-1 matrix gates (default 'everyone') are allowed
    on specific usage routes, e.g. starting a backtest or exporting a report."""
    from app.services.feature_access import FEATURE_DEFAULT_MODES, LEGACY_FEATURE_KEYS

    ac1_gates = {f"require_feature_{key}" for key, mode in FEATURE_DEFAULT_MODES.items()
                 if key not in LEGACY_FEATURE_KEYS and mode == "everyone"}
    core_prefixes = (
        "/api/v1/admin", "/api/v1/strategies", "/api/v1/backtests", "/api/v1/reports",
        "/api/v1/credits", "/api/v1/subscriptions", "/api/v1/billing", "/api/v1/auth",
        "/api/v1/users", "/api/v1/dashboard", "/api/v1/webhooks",
    )
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path.startswith(core_prefixes):
            assert _feature_deps(route) <= ac1_gates, f"{route.path} must not require an opt-in feature grant"
        if isinstance(route, APIRoute) and route.path.startswith("/api/v1/admin"):
            assert not _feature_deps(route), f"{route.path}: admin routes are never feature-gated"


def test_require_feature_rejects_unknown_key():
    from app.core.dependencies import require_feature

    with pytest.raises(ValueError):
        require_feature("not_a_feature")


def test_update_payload_validation():
    from pydantic import ValidationError

    from app.api.v1.admin import UserFeatureAccessUpdateRequest

    assert UserFeatureAccessUpdateRequest(brokers=True).model_dump(exclude_none=True) == {"brokers": True}
    with pytest.raises(ValidationError):
        UserFeatureAccessUpdateRequest(unknown_feature=True)
    with pytest.raises(ValidationError):
        UserFeatureAccessUpdateRequest(brokers="yes")


@pytest.mark.parametrize(
    "mode,override,expected",
    [
        ("disabled", None, False), ("disabled", True, False), ("disabled", False, False),
        ("selected", None, False), ("selected", True, True), ("selected", False, False),
        ("everyone", None, True), ("everyone", True, True), ("everyone", False, False),
        (None, True, True), ("bogus", None, False),  # unknown/absent mode falls back to 'selected'
    ],
)
def test_resolve_access_hierarchy(mode, override, expected):
    from app.services.feature_access import resolve_access

    assert resolve_access(mode, override) is expected


def test_global_update_payload_validation():
    from pydantic import ValidationError

    from app.api.v1.admin import GlobalFeatureAccessUpdateRequest

    assert GlobalFeatureAccessUpdateRequest(mode="everyone").mode == "everyone"
    with pytest.raises(ValidationError):
        GlobalFeatureAccessUpdateRequest(mode="everyone", brokers=True)


def test_global_feature_access_routes_are_admin_only(app):
    paths = {
        (method, route.path): route
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/api/v1/admin/feature-access/global")
        for method in route.methods
    }
    assert ("GET", "/api/v1/admin/feature-access/global") in paths
    assert ("PUT", "/api/v1/admin/feature-access/global/{feature_key}") in paths

    def has_admin_dep(route):
        stack = list(route.dependant.dependencies)
        while stack:
            dep = stack.pop()
            if getattr(dep.call, "__name__", "") == "get_admin_user":
                return True
            stack.extend(dep.dependencies)
        return False

    assert all(has_admin_dep(route) for route in paths.values())


# ---------------------------------------------------------------- PostgreSQL-backed tests

def _load_migration(path=MIGRATION_PATH):
    spec = importlib.util.spec_from_file_location(f"fa_migration_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CREDIT_TXN_DDL = """
CREATE TABLE credit_transactions (
    id varchar PRIMARY KEY, user_id uuid NOT NULL REFERENCES users(id), transaction_type varchar,
    amount numeric, balance_after numeric, description text, actor_user_id varchar, source varchar,
    backtest_id varchar, job_id varchar, reference_id varchar, created_at timestamptz DEFAULT now()
)
"""


@pytest_asyncio.fixture
async def env(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db.models import AdminLoginOtp, EmailVerificationToken, Plan, User, UserCredit, UserSubscription
    from app.db.models.password_reset_tokens import PasswordResetToken
    from app.db.models.user_starter_credit_grants import UserStarterCreditGrant

    schema = f"fa_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})

    # Pre-migration state: users exist BEFORE the feature tables are created.
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda c: User.metadata.create_all(
                c, tables=[User.__table__, Plan.__table__, UserSubscription.__table__, UserCredit.__table__,
                           # Signup / admin-create also provision starter credits and verification tokens.
                           UserStarterCreditGrant.__table__, EmailVerificationToken.__table__,
                           AdminLoginOtp.__table__, PasswordResetToken.__table__]
            )
        )
        await conn.execute(text("ALTER TABLE users ADD COLUMN is_active boolean DEFAULT true"))
        await conn.execute(text(CREDIT_TXN_DDL))
        # Stubs touched only by the admin user-delete endpoint.
        await conn.execute(text("CREATE TABLE payments (id varchar PRIMARY KEY, user_id uuid)"))
        await conn.execute(text("CREATE TABLE strategy_requests (id varchar PRIMARY KEY, user_id uuid)"))

    Session = async_sessionmaker(engine, expire_on_commit=False)
    pw = bcrypt.hashpw(b"Passw0rd!", bcrypt.gensalt()).decode()
    ids = {name: uuid.uuid4() for name in ("existing", "admin")}
    async with Session() as db:
        db.add(User(id=ids["existing"], email="existing@example.com", password_hash=pw, role="user", email_verified=True))
        db.add(User(id=ids["admin"], email="admin@example.com", password_hash=pw, role="admin"))
        await db.commit()

    async with engine.begin() as conn:
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        migrations = [_load_migration(MIGRATION_PATH), _load_migration(GLOBAL_MIGRATION_PATH),
                      _load_migration(EXPIRY_MIGRATION_PATH)]

        def _upgrade(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                for migration in migrations:
                    migration.upgrade()

        await conn.run_sync(_upgrade)

    from app.api.v1 import auth as auth_module
    from app.core.dependencies import get_db
    from app.main import app as fastapi_app

    async def _get_db():
        session = Session()
        try:
            yield session
        finally:
            await session.close()

    async def _no_login_alert(*args, **kwargs):
        return None

    monkeypatch.setattr(auth_module, "async_session", Session)
    monkeypatch.setattr("app.services.email_service.send_login_alert", _no_login_alert, raising=False)
    fastapi_app.dependency_overrides[get_db] = _get_db

    import httpx

    transport = httpx.ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def token_for(user_id):
            async with Session() as db:
                user = await db.get(User, user_id)
                return auth_module._create_access_token(user, mfa_verified=True)

        yield {"client": client, "Session": Session, "ids": ids, "token_for": token_for, "app": fastapi_app}

    fastapi_app.dependency_overrides.pop(get_db, None)
    await engine.dispose()
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin_engine.dispose()


def _h(token):
    return {"Authorization": f"Bearer {token}"}


async def _signup(client, email):
    res = await client.post("/api/v1/auth/signup", json={"email": email, "password": "Passw0rd!", "fullname": "New User"})
    assert res.status_code == 200, res.text
    return uuid.UUID(res.json()["user"]["id"])


@requires_pg
@pytest.mark.asyncio
async def test_defaults_existing_and_new_users_disabled_and_persist(env):
    client, ids = env["client"], env["ids"]
    off = {"brokers": False, "live_trading": False, "alerts": False}

    # A. existing user (created before the migration)
    res = await client.get("/api/v1/users/me/features", headers=_h(await env["token_for"](ids["existing"])))
    assert res.status_code == 200 and _legacy(res.json()["data"]["features"]) == off

    # A. new self-registered user
    new_id = await _signup(client, "fresh@example.com")
    res = await client.get("/api/v1/users/me/features", headers=_h(await env["token_for"](new_id)))
    assert _legacy(res.json()["data"]["features"]) == off

    # A. new admin-created user
    admin_h = _h(await env["token_for"](ids["admin"]))
    res = await client.post("/api/v1/admin/users", headers=admin_h, json={"email": "made@example.com", "password": "secret123"})
    assert res.status_code == 201, res.text
    made_id = res.json()["data"]["user"]["id"]
    res = await client.get(f"/api/v1/admin/users/{made_id}/feature-access", headers=admin_h)
    assert _legacy(res.json()["data"]["features"]) == off

    # Persistence: grant, then read back through a brand-new session/request.
    await client.put(f"/api/v1/admin/users/{made_id}/feature-access", headers=admin_h, json={"alerts": True})
    from app.services.feature_access import get_feature_map

    async with env["Session"]() as db:
        assert (await get_feature_map(db, made_id))["alerts"] is True


@requires_pg
@pytest.mark.asyncio
async def test_admin_manages_each_feature_independently_with_audit(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    url = f"/api/v1/admin/users/{ids['existing']}/feature-access"

    res = await client.get(url, headers=admin_h)
    assert res.status_code == 200
    assert [f["key"] for f in res.json()["data"]["available_features"]][:3] == ["brokers", "live_trading", "alerts"]

    expected = {"brokers": False, "live_trading": False, "alerts": False}
    for key in ("brokers", "live_trading", "alerts"):
        res = await client.put(url, headers=admin_h, json={key: True})
        assert res.status_code == 200, res.text
        expected[key] = True
        assert _legacy(res.json()["data"]["features"]) == expected

    res = await client.put(url, headers=admin_h, json={"live_trading": False})
    expected["live_trading"] = False
    assert _legacy(res.json()["data"]["features"]) == expected

    history = res.json()["data"]["history"]
    assert len(history) == 4
    assert history[0] == {**history[0], "feature": "live_trading", "old_enabled": True, "new_enabled": False,
                          "changed_by": str(ids["admin"]), "changed_by_email": "admin@example.com"}

    # No-op save writes no audit row.
    res = await client.put(url, headers=admin_h, json={"brokers": True})
    assert len(res.json()["data"]["history"]) == 4

    # Admin users list exposes the map.
    res = await client.get("/api/v1/admin/users", headers=admin_h)
    row = next(i for i in res.json()["data"]["items"] if i["id"] == str(ids["existing"]))
    assert _legacy(row["feature_access"]) == expected


@requires_pg
@pytest.mark.asyncio
async def test_admin_endpoint_validation_and_non_admin_forbidden(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    user_h = _h(await env["token_for"](ids["existing"]))
    url = f"/api/v1/admin/users/{ids['existing']}/feature-access"

    assert (await client.get("/api/v1/admin/users/not-a-uuid/feature-access", headers=admin_h)).status_code == 400
    assert (await client.get(f"/api/v1/admin/users/{uuid.uuid4()}/feature-access", headers=admin_h)).status_code == 404
    assert (await client.put(url, headers=admin_h, json={"trading_bots": True})).status_code == 422
    assert (await client.put(url, headers=admin_h, json={"brokers": "yes"})).status_code == 422
    assert (await client.put(url, headers=admin_h, json={})).status_code == 400

    # Ordinary user cannot read or change anyone's grants, including their own.
    assert (await client.get(url, headers=user_h)).status_code == 403
    assert (await client.put(url, headers=user_h, json={"brokers": True})).status_code == 403
    assert (await client.put(url, json={"brokers": True})).status_code in (401, 403)
    res = await client.get("/api/v1/users/me/features", headers=user_h)
    assert res.json()["data"]["features"]["brokers"] is False


GATED_SAMPLES = [
    ("get", "/api/v1/broker-accounts", None),
    ("post", "/api/v1/broker-accounts", {"broker_name": "MT5", "account_label": "x", "mode": "DEMO"}),
    ("delete", f"/api/v1/broker-accounts/{uuid.uuid4()}", None),
    ("get", "/api/v1/broker-instruments", None),
    ("post", "/api/v1/mt5-agent/register", {"broker_account_id": str(uuid.uuid4())}),
    ("get", "/api/v1/live/deployments", None),
    ("post", "/api/v1/live/deployments", {}),
    ("post", f"/api/v1/live/deployments/{uuid.uuid4()}/start", None),
    ("get", "/api/v1/live/orders", None),
    ("get", "/api/v1/live/positions/open", None),
    ("post", "/api/v1/live/signals/manual", {}),
    ("get", "/api/v1/live/logs", None),
    ("post", f"/api/v1/live/runner/deployments/{uuid.uuid4()}/auto-runner/enable", None),
    ("post", "/api/v1/live-trading/order-preview", {}),
    ("get", "/api/v1/alerts", None),
    ("get", "/api/v1/alerts/", None),
    ("post", "/api/v1/alerts", {}),
    ("put", "/api/v1/alerts/telegram-channel", {}),
    ("get", "/api/v1/alerts/live-trade-notifications", None),
]


@requires_pg
@pytest.mark.asyncio
async def test_disabled_user_gets_403_before_any_side_effect(env):
    client = env["client"]
    user_h = _h(await env["token_for"](env["ids"]["existing"]))
    for method, path, body in GATED_SAMPLES:
        kwargs = {"headers": user_h}
        if body is not None:
            kwargs["json"] = body
        res = await getattr(client, method)(path, **kwargs)
        # The feature tables are the only feature tables in this schema: any endpoint body
        # that ran would fail with 500, so 403 proves the gate ran first.
        assert res.status_code == 403, f"{method.upper()} {path} -> {res.status_code} {res.text}"
        assert res.json()["detail"]["code"] == "FEATURE_DISABLED"


@requires_pg
@pytest.mark.asyncio
async def test_enabled_user_passes_gate_and_features_are_independent(env):
    from app.core.dependencies import require_feature

    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    await client.put(f"/api/v1/admin/users/{ids['existing']}/feature-access", headers=admin_h, json={"brokers": True})

    # Exact positive path through the real dependency on a probe app sharing the same DB override.
    from app.core.dependencies import get_db

    probe = FastAPI()
    probe.dependency_overrides[get_db] = env["app"].dependency_overrides[get_db]

    @probe.get("/brokers-probe", dependencies=[Depends(require_feature("brokers"))])
    async def _b():
        return {"ok": True}

    @probe.get("/live-probe", dependencies=[Depends(require_feature("live_trading"))])
    async def _l():
        return {"ok": True}

    import httpx

    user_h = _h(await env["token_for"](ids["existing"]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=probe), base_url="http://probe") as pc:
        assert (await pc.get("/brokers-probe", headers=user_h)).status_code == 200
        assert (await pc.get("/live-probe", headers=user_h)).status_code == 403

    # On the real app the brokers gate now passes (endpoint body runs; its tables are absent here).
    assert (await client.get("/api/v1/broker-accounts", headers=user_h)).status_code != 403
    assert (await client.get("/api/v1/live/orders", headers=user_h)).status_code == 403
    assert (await client.get("/api/v1/alerts", headers=user_h)).status_code == 403


@requires_pg
@pytest.mark.asyncio
async def test_admin_portal_and_regression_flows(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))

    # Login (ordinary user) still works and issues a usable token.
    res = await client.post("/api/v1/auth/login", json={"email": "existing@example.com", "password": "Passw0rd!"})
    assert res.status_code == 200, res.text
    session_token = res.cookies.get("aax_session")
    assert session_token and "access_token" not in res.json()
    client.cookies.clear()
    assert (await client.get("/api/v1/users/me/features", headers=_h(session_token))).status_code == 200

    # Admin user CRUD, role change, status and credits continue to work.
    assert (await client.get("/api/v1/admin/users", headers=admin_h)).status_code == 200
    res = await client.post("/api/v1/admin/users", headers=admin_h, json={"email": "crud@example.com", "password": "secret123"})
    crud_id = res.json()["data"]["user"]["id"]
    assert (await client.put(f"/api/v1/admin/users/{crud_id}", headers=admin_h, json={"fullname": "Renamed"})).status_code == 200
    assert (await client.patch(f"/api/v1/admin/users/{crud_id}/role", headers=admin_h, json={"role": "admin"})).status_code == 200
    assert (await client.patch(f"/api/v1/admin/users/{crud_id}/role", headers=admin_h, json={"role": "user"})).status_code == 200
    assert (await client.patch(f"/api/v1/admin/users/{crud_id}/status", headers=admin_h, json={"is_active": False})).status_code == 200
    res = await client.post("/api/v1/admin/credits/add", headers=admin_h,
                            json={"user_id": crud_id, "amount": 25, "reason": "test grant"})
    assert res.status_code == 200, res.text
    # Admin-created users receive the configured one-time starter grant (Phase E) before this top-up.
    starter = res.json()["transaction"]["balance_after"] - 25
    assert starter >= 0
    res = await client.post("/api/v1/admin/credits/deduct", headers=admin_h, json={"user_id": crud_id, "amount": 5, "reason": "test debit"})
    assert res.json()["transaction"]["balance_after"] == starter + 20

    # Granting then deleting a user cascades its grants and audit rows.
    await client.put(f"/api/v1/admin/users/{crud_id}/feature-access", headers=admin_h, json={"brokers": True})
    deleted = await client.delete(f"/api/v1/admin/users/{crud_id}", headers=admin_h)
    assert deleted.status_code == 200
    from sqlalchemy import text

    async with env["Session"]() as db:
        left = (await db.execute(text("SELECT count(*) FROM user_feature_access WHERE user_id = :u"), {"u": crud_id})).scalar()
    if deleted.json()["data"].get("deleted"):
        assert left == 0  # a real delete cascades grants and audit rows
    else:
        # Users with financial history (e.g. the starter-credit grant) are deactivated, never deleted.
        assert deleted.json()["data"]["deactivated"] is True and left == 1

    # Admin-portal screens that reuse user endpoints are not blocked for DB-verified admins,
    # even though the admin's own stored grants stay disabled.
    res = await client.get("/api/v1/users/me/features", headers=admin_h)
    assert _legacy(res.json()["data"]["features"]) == {"brokers": False, "live_trading": False, "alerts": False}
    assert (await client.get("/api/v1/broker-accounts", headers=admin_h)).status_code != 403

    # A forged JWT role claim does not bypass the gate: only the database role counts.
    from datetime import datetime, timedelta, timezone

    from jose import jwt

    from app.core.config import settings

    forged = jwt.encode(
        {"sub": str(ids["existing"]), "email": "existing@example.com", "role": "admin",
         "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
        settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
    )
    assert (await client.get("/api/v1/live/orders", headers=_h(forged))).status_code == 401


async def _set_mode(client, admin_h, feature, mode):
    res = await client.put(f"/api/v1/admin/feature-access/global/{feature}", headers=admin_h, json={"mode": mode})
    assert res.status_code == 200, res.text
    return res.json()["data"]


async def _my_features(client, headers):
    res = await client.get("/api/v1/users/me/features", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()["data"]


def _admin_layer(payload) -> dict:
    """Admin-access layer only (global mode + individual permission), before the plan layer.

    ``features`` is admin AND plan; these users are FREE, so plan-gated features stay False there
    while the admin hierarchy itself is reported per feature as ``admin_allowed``.
    """
    return {key: state["admin_allowed"] for key, state in payload["states"].items()}


@requires_pg
@pytest.mark.asyncio
async def test_global_modes_hierarchy_end_to_end(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    granted_id = ids["existing"]
    other_id = await _signup(client, "other@example.com")
    blocked_id = await _signup(client, "blocked@example.com")
    granted_h = _h(await env["token_for"](granted_id))
    other_h = _h(await env["token_for"](other_id))
    blocked_h = _h(await env["token_for"](blocked_id))

    # Default mode is 'selected' for every feature: behaviour is unchanged after the migration.
    data = (await client.get("/api/v1/admin/feature-access/global", headers=admin_h)).json()["data"]
    assert _legacy({f["key"]: f["mode"] for f in data["features"]}) == {"brokers": "selected", "live_trading": "selected", "alerts": "selected"}
    assert [m["key"] for m in data["modes"]] == ["disabled", "selected", "everyone"]

    await client.put(f"/api/v1/admin/users/{granted_id}/feature-access", headers=admin_h, json={"alerts": True})
    await client.put(f"/api/v1/admin/users/{blocked_id}/feature-access", headers=admin_h, json={"alerts": False})

    # SELECTED: only the individually granted user.
    granted = await _my_features(client, granted_h)
    assert _admin_layer(granted)["alerts"] is True
    # Plan layer: a FREE user granted by the admin still needs BASIC+ for Alerts.
    assert granted["features"]["alerts"] is False and granted["states"]["alerts"]["state"] == "upgrade_required"
    assert _admin_layer(await _my_features(client, other_h))["alerts"] is False
    assert (await client.get("/api/v1/alerts", headers=granted_h)).status_code != 403
    assert (await client.get("/api/v1/alerts", headers=other_h)).status_code == 403
    assert (await client.get("/api/v1/alerts", headers=blocked_h)).status_code == 403

    # EVERYONE: everyone except the individually blocked user; other features untouched.
    data = await _set_mode(client, admin_h, "alerts", "everyone")
    alerts = next(f for f in data["features"] if f["key"] == "alerts")
    assert alerts["mode"] == "everyone" and alerts["granted_users"] == 1 and alerts["blocked_users"] == 1
    mine = await _my_features(client, other_h)
    assert _legacy(_admin_layer(mine)) == {"brokers": False, "live_trading": False, "alerts": True}
    assert mine["global_modes"]["alerts"] == "everyone"
    assert (await client.get("/api/v1/alerts", headers=other_h)).status_code != 403
    assert (await client.get("/api/v1/alerts", headers=granted_h)).status_code != 403
    assert (await client.get("/api/v1/alerts", headers=blocked_h)).status_code == 403
    assert (await _my_features(client, blocked_h))["features"]["alerts"] is False
    assert (await client.get("/api/v1/broker-accounts", headers=other_h)).status_code == 403

    # Admin blocks a user while EVERYONE is active, then unblocks.
    await client.put(f"/api/v1/admin/users/{other_id}/feature-access", headers=admin_h, json={"alerts": False})
    assert (await client.get("/api/v1/alerts", headers=other_h)).status_code == 403
    res = await client.get(f"/api/v1/admin/users/{other_id}/feature-access", headers=admin_h)
    assert res.json()["data"]["overrides"]["alerts"] is False and res.json()["data"]["effective"]["alerts"] is False
    await client.put(f"/api/v1/admin/users/{other_id}/feature-access", headers=admin_h, json={"alerts": True})
    assert (await client.get("/api/v1/alerts", headers=other_h)).status_code != 403

    # Admin users list exposes effective access + raw overrides.
    res = await client.get("/api/v1/admin/users", headers=admin_h)
    payload = res.json()["data"]
    assert payload["feature_global_modes"]["alerts"] == "everyone"
    row = next(i for i in payload["items"] if i["id"] == str(blocked_id))
    assert row["feature_access"]["alerts"] is False and row["feature_access_overrides"]["alerts"] is False

    # DISABLED: nobody, including individually granted users. Admin-portal reuse still works.
    await _set_mode(client, admin_h, "alerts", "disabled")
    for headers in (granted_h, other_h, blocked_h):
        assert (await client.get("/api/v1/alerts", headers=headers)).status_code == 403
        assert (await _my_features(client, headers))["features"]["alerts"] is False
    assert (await client.get("/api/v1/alerts", headers=admin_h)).status_code != 403

    # Individual grants survive every mode switch: back to SELECTED restores the original state.
    await _set_mode(client, admin_h, "alerts", "selected")
    assert (await client.get("/api/v1/alerts", headers=granted_h)).status_code != 403
    assert (await client.get("/api/v1/alerts", headers=blocked_h)).status_code == 403
    from app.services.feature_access import get_override_map

    async with env["Session"]() as db:
        assert (await get_override_map(db, granted_id))["alerts"] is True
        assert (await get_override_map(db, blocked_id))["alerts"] is False

    # Audit: three real changes, a no-op writes nothing.
    data = await _set_mode(client, admin_h, "alerts", "selected")
    history = next(f for f in data["features"] if f["key"] == "alerts")["history"]
    assert [(h["old_mode"], h["new_mode"]) for h in history] == [
        ("disabled", "selected"), ("everyone", "disabled"), ("selected", "everyone"),
    ]
    assert all(h["changed_by_email"] == "admin@example.com" for h in history)


@requires_pg
@pytest.mark.asyncio
async def test_global_modes_are_independent_per_feature(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    user_h = _h(await env["token_for"](ids["existing"]))

    await _set_mode(client, admin_h, "brokers", "everyone")
    mine = _legacy(_admin_layer(await _my_features(client, user_h)))
    assert mine == {"brokers": True, "live_trading": False, "alerts": False}
    assert (await client.get("/api/v1/broker-accounts", headers=user_h)).status_code != 403
    assert (await client.get("/api/v1/live/orders", headers=user_h)).status_code == 403

    await _set_mode(client, admin_h, "live_trading", "everyone")
    assert (await client.get("/api/v1/live/orders", headers=user_h)).status_code != 403
    assert (await client.get("/api/v1/alerts", headers=user_h)).status_code == 403


@requires_pg
@pytest.mark.asyncio
async def test_global_settings_admin_only_and_validated(env):
    client, ids = env["client"], env["ids"]
    admin_h = _h(await env["token_for"](ids["admin"]))
    user_h = _h(await env["token_for"](ids["existing"]))
    url = "/api/v1/admin/feature-access/global"

    assert (await client.get(url, headers=user_h)).status_code == 403
    assert (await client.put(f"{url}/alerts", headers=user_h, json={"mode": "everyone"})).status_code == 403
    assert (await client.put(f"{url}/alerts", json={"mode": "everyone"})).status_code in (401, 403)
    assert (await client.put(f"{url}/trading_bots", headers=admin_h, json={"mode": "everyone"})).status_code == 404
    assert (await client.put(f"{url}/alerts", headers=admin_h, json={"mode": "all"})).status_code == 422
    assert (await client.put(f"{url}/alerts", headers=admin_h, json={})).status_code == 422
    # Nothing above changed anything.
    data = (await client.get(url, headers=admin_h)).json()["data"]
    assert all(f["mode"] == f["default_mode"] and f["history"] == [] for f in data["features"])
    assert all(f["mode"] == "selected" for f in data["features"] if f["key"] in LEGACY_KEYS)
    assert (await _my_features(client, user_h))["features"]["alerts"] is False

"""Phase C: user-authored strategies (CRUD, verification, isolation, publishing).

Static tests always run. PostgreSQL tests run only when USER_STRATEGY_TEST_DATABASE_URL
points at a DISPOSABLE database (postgresql+asyncpg://...). Each test uses its own
random schema, applies the real Alembic migration (downgrade + upgrade, proving it is
reversible) and drops the schema afterwards. Verification runs through the real
sandbox child process (local executor).
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi.routing import APIRoute

DB_URL = os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="USER_STRATEGY_TEST_DATABASE_URL not set")

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "alembic" / "versions" / "20261205_user_strategy_verification.py"
PHASE_D_MIGRATION_PATH = ROOT / "alembic" / "versions" / "20261206_strategy_version_snapshot.py"
FIXTURES = ROOT / "tests" / "fixtures" / "user_strategies"
BUILDER = json.loads((FIXTURES / "builder_default.json").read_text(encoding="utf-8"))
BUILDER_SOURCE = (FIXTURES / "builder_default.py").read_text(encoding="utf-8")
SECRET_MARK = "SECRET_ALPHA_9f3c"  # embedded in every private source; must never leak

PY_GOOD = f'''# {SECRET_MARK}
import numpy as np
import pandas as pd


class Strategy:
    def __init__(self, df, lookback=20, **kwargs):
        self.df = df.copy()
        self.lookback = int(lookback)

    def generate(self):
        df = self.df.copy()
        upper = df["High"].rolling(self.lookback, min_periods=self.lookback).max().shift(1)
        lower = df["Low"].rolling(self.lookback, min_periods=self.lookback).min().shift(1)
        df["Position"] = 0
        df.loc[(df["Close"] > upper).fillna(False), "Position"] = 1
        df.loc[(df["Close"] < lower).fillna(False), "Position"] = -1
        return df
'''
PY_BAD_VALUES = PY_GOOD.replace('"Position"] = 1', '"Position"] = 2')


# =========================================================================== static

def test_resolve_strategy_refuses_user_code_in_process():
    from app.services.strategy_registry import resolve_strategy

    with pytest.raises(ValueError, match="isolated backtest sandbox"):
        resolve_strategy("usr-x", "x", {"source_code": PY_GOOD, "engine_mode": "USER_SANDBOX"})


def test_serializer_strips_source_and_marks_code_attached():
    from app.api.v1.strategies import _public_parameters

    out = _public_parameters({"source_code": PY_GOOD, "authoring": {"builder": {}}, "source_file_relative_path": "/x",
                              "engine_mode": "DYNAMIC_DB", "market": "FX"})
    assert out == {"engine_mode": "DYNAMIC_DB", "market": "FX", "code_attached": True}


def test_builder_validation_mirrors_ui_rules():
    from app.services.strategy_sandbox.contract import validate_builder_config

    assert validate_builder_config(BUILDER["builder"]) == []
    broken = json.loads(json.dumps(BUILDER["builder"]))
    broken["indicators"][0]["params"]["period"] = 0
    broken["longEntry"]["conditions"][0]["left"]["indicatorId"] = "nope_1"
    broken["exits"]["rrRatio"] = 50
    errors = validate_builder_config(broken)
    assert any("period" in e for e in errors) and any("missing indicator" in e for e in errors) and any("Reward" in e for e in errors)


def test_content_hash_ignores_metadata_but_tracks_logic():
    from app.services.strategy_sandbox.contract import compute_content_sha256 as h

    base = h(PY_GOOD, {"lookback": 20}, None, None)
    assert base == h(PY_GOOD, {"lookback": 20}, None, None)
    assert base != h(PY_GOOD + "\n", {"lookback": 20}, None, None)
    assert base != h(PY_GOOD, {"lookback": 21}, None, None)
    assert base != h(PY_GOOD, {"lookback": 20}, None, {"sl_tp": {"rr_ratio": 3}})


@pytest.fixture(scope="module")
def app():
    from app.main import app as fastapi_app

    return fastapi_app


def test_every_user_strategy_route_requires_authentication(app):
    from app.core.dependencies import get_admin_user, get_current_user

    routes = [r for r in app.routes if isinstance(r, APIRoute) and r.path.startswith("/api/v1/user-strategies")]
    assert len(routes) == 17  # Phase F: + POST /admin/{id}/unpublish (moderation); + GET /quota (plan limit)

    def deps(dependant):
        for dep in dependant.dependencies:
            yield dep.call
            yield from deps(dep)

    for route in routes:
        calls = set(deps(route.dependant))
        assert get_current_user in calls, route.path
        if "/admin/" in route.path:
            assert get_admin_user in calls, route.path


# =========================================================================== PostgreSQL

def _load_migration(path=MIGRATION_PATH):
    spec = importlib.util.spec_from_file_location(f"migration_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest_asyncio.fixture
async def env(monkeypatch):
    import httpx
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.api.v1 import auth as auth_module
    from app.api.v1 import user_strategies as us_module
    from app.core.dependencies import get_db
    from app.db.models import (
        Strategy, StrategyAsset, StrategyRequest, StrategyRequestAttachment, StrategyRuntimePreset, StrategyVerification, User,
    )
    from app.main import app as fastapi_app

    schema = f"usv_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    from app.db.models import Plan, UserSubscription

    # Plan + subscription tables: strategy create/duplicate/restore enforce the plan's strategy limit.
    tables = [User.__table__, StrategyRequest.__table__, Strategy.__table__, StrategyVerification.__table__,
              StrategyAsset.__table__, StrategyRuntimePreset.__table__, StrategyRequestAttachment.__table__,
              Plan.__table__, UserSubscription.__table__]
    # AC-1: create/edit/verify/publish/community routes pass the feature-access gate.
    from app.db.models import FeatureAccessGlobalSetting, UserFeatureAccess

    tables += [UserFeatureAccess.__table__, FeatureAccessGlobalSetting.__table__]
    migration = _load_migration()

    def run(fn):
        def inner(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                fn()
        return inner

    async with engine.begin() as conn:
        await conn.run_sync(lambda c: User.metadata.create_all(c, tables=tables))
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active boolean DEFAULT true"))
        # Bring the schema to the PRE-migration state, then apply the real upgrade.
        await conn.run_sync(run(migration.downgrade))
    async with engine.begin() as conn:
        await conn.run_sync(run(migration.upgrade))
        # Phase D (version snapshots) builds on this migration.
        await conn.run_sync(run(_load_migration(PHASE_D_MIGRATION_PATH).upgrade))

    Session = async_sessionmaker(engine, expire_on_commit=False)
    ids = {name: uuid.uuid4() for name in ("alice", "bob", "admin")}
    async with Session() as db:
        for name, uid in ids.items():
            db.add(User(id=uid, email=f"{name}@example.com", password_hash="x", fullname=name.title(),
                        role="admin" if name == "admin" else "user"))
        await db.commit()

    async def _get_db():
        session = Session()
        try:
            yield session
        finally:
            await session.close()

    fastapi_app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(us_module, "async_session", Session)
    monkeypatch.setenv("STRATEGY_VERIFY_EXECUTOR", "local")
    monkeypatch.setenv("STRATEGY_VERIFY_TIMEOUT_SECONDS", "120")

    transport = httpx.ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=180) as client:
        async def token(name):
            async with Session() as db:
                return auth_module._create_access_token(await db.get(User, ids[name]), mfa_verified=True)

        tokens = {name: await token(name) for name in ids}
        yield {"client": client, "Session": Session, "ids": ids, "tokens": tokens, "engine": engine, "run": run, "migration": migration}

    fastapi_app.dependency_overrides.pop(get_db, None)
    await engine.dispose()
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin_engine.dispose()


def H(env, name):
    return {"Authorization": f"Bearer {env['tokens'][name]}"}


def python_payload(source=PY_GOOD, **extra):
    body = {"name": "Range Breakout", "description": "Private breakout", "market": "FX", "timeframe": "15m",
            "creation_method": "PYTHON_EDITOR", "source_code": source, "strategy_params": {"lookback": 20}}
    body.update(extra)
    return body


def builder_payload():
    return {"name": "EMA RSI Builder", "creation_method": "INDICATOR_BUILDER",
            "source_code": f"# {SECRET_MARK}\n" + BUILDER_SOURCE, "builder": BUILDER["builder"],
            "strategy_params": BUILDER["strategy_params"], "default_runtime_config": BUILDER["default_runtime_config"]}


async def create(env, who, body):
    res = await env["client"].post("/api/v1/user-strategies", json=body, headers=H(env, who))
    assert res.status_code == 201, res.text
    return res.json()["data"]


async def verify_and_wait(env, who, sid, expected):
    res = await env["client"].post(f"/api/v1/user-strategies/{sid}/verify", headers=H(env, who))
    assert res.status_code == 202, res.text
    assert res.json()["data"]["lifecycleStatus"] in ("VERIFICATION_PENDING", "VERIFICATION_RUNNING")
    for _ in range(600):
        await asyncio.sleep(0.25)
        data = (await env["client"].get(f"/api/v1/user-strategies/{sid}/verification", headers=H(env, who))).json()["data"]
        if not data["inProgress"]:
            assert data["latest"]["status"] == expected, data["latest"]
            assert data["latest"]["contractVersion"] == "backtest-compat-v1"
            assert data["latest"]["contentSha256"] == data["contentSha256"]
            return data
    raise AssertionError("verification did not finish")


@requires_pg
@pytest.mark.asyncio
async def test_builder_and_python_lifecycle_verify_edit_reverify(env):
    c = env["client"]
    # Indicator Builder strategy: settings persist exactly, verification passes.
    built = await create(env, "alice", builder_payload())
    assert built["lifecycleStatus"] == "DRAFT" and built["visibility"] == "PRIVATE"
    assert built["creationMethod"] == "INDICATOR_BUILDER" and built["builder"] == BUILDER["builder"]
    assert built["builderErrors"] == [] and built["createdBy"] == str(env["ids"]["alice"])
    result = await verify_and_wait(env, "alice", built["id"], "PASSED")
    checks = {c_["id"]: c_["status"] for c_ in result["latest"]["checks"]}
    assert checks["builder"] == "pass" and checks["engine"] == "pass" and checks["warmup"] == "pass"
    assert result["backtestReady"] is True

    # Python strategy with invalid signal values fails with a precise error.
    bad = await create(env, "alice", python_payload(PY_BAD_VALUES))
    failed = await verify_and_wait(env, "alice", bad["id"], "FAILED")
    assert failed["lifecycleStatus"] == "VERIFICATION_FAILED"
    assert any("unsupported value" in e for e in failed["latest"]["errors"])

    # Fix it: editing invalidates; the previous run is no longer current; re-verify passes.
    res = await c.patch(f"/api/v1/user-strategies/{bad['id']}", headers=H(env, "alice"),
                        json={"content": {"creation_method": "PYTHON_UPLOAD", "source_code": PY_GOOD,
                                          "strategy_params": {"lookback": 20}, "source_file_name": "C:\\Users\\a\\breakout.py"}})
    assert res.status_code == 200, res.text
    edited = res.json()["data"]
    assert edited["verificationInvalidated"] is True and edited["lifecycleStatus"] == "DRAFT"
    assert edited["verification"]["isCurrent"] is False
    assert edited["sourceFileName"] == "breakout.py" and edited["sourceCode"] == PY_GOOD
    await verify_and_wait(env, "alice", bad["id"], "PASSED")

    # Metadata-only edit keeps verification.
    res = await c.patch(f"/api/v1/user-strategies/{bad['id']}", headers=H(env, "alice"), json={"name": "Renamed", "market": "Crypto"})
    data = res.json()["data"]
    assert data["lifecycleStatus"] == "BACKTEST_READY" and data["verificationInvalidated"] is False and data["market"] == "Crypto"

    # Content edit after ready -> DRAFT again (must verify the exact current version).
    res = await c.patch(f"/api/v1/user-strategies/{bad['id']}", headers=H(env, "alice"),
                        json={"content": {"creation_method": "PYTHON_EDITOR", "source_code": PY_GOOD, "strategy_params": {"lookback": 30}}})
    assert res.json()["data"]["lifecycleStatus"] == "DRAFT"
    hist = (await c.get(f"/api/v1/user-strategies/{bad['id']}/verification?history=true", headers=H(env, "alice"))).json()["data"]
    assert [h["status"] for h in hist["history"]] == ["PASSED", "FAILED"] and not any(h["isCurrent"] for h in hist["history"])

    # Duplicate -> independent private draft with identical content; archive / restore.
    dup = (await c.post(f"/api/v1/user-strategies/{built['id']}/duplicate", headers=H(env, "alice"))).json()["data"]
    assert dup["id"] != built["id"] and dup["lifecycleStatus"] == "DRAFT" and dup["builder"] == BUILDER["builder"]
    assert dup["contentSha256"] == built["contentSha256"]
    assert (await c.post(f"/api/v1/user-strategies/{built['id']}/archive", headers=H(env, "alice"))).json()["data"]["lifecycleStatus"] == "ARCHIVED"
    listing = (await c.get("/api/v1/user-strategies", headers=H(env, "alice"))).json()["data"]
    assert built["id"] not in {s["id"] for s in listing} and dup["id"] in {s["id"] for s in listing}
    assert (await c.patch(f"/api/v1/user-strategies/{built['id']}", headers=H(env, "alice"), json={"name": "x2"})).status_code == 409
    restored = (await c.post(f"/api/v1/user-strategies/{built['id']}/restore", headers=H(env, "alice"))).json()["data"]
    assert restored["lifecycleStatus"] == "BACKTEST_READY"  # content unchanged, verification still current


@requires_pg
@pytest.mark.asyncio
async def test_private_isolation_publish_unpublish_and_backtest_access(env):
    from app.api.v1.strategies import assert_strategy_backtest_access
    from app.db.models import Strategy
    from fastapi import HTTPException

    c = env["client"]
    s = await create(env, "alice", python_payload())
    sid = s["id"]

    # Unverified: cannot publish; owner cannot backtest yet.
    assert (await c.post(f"/api/v1/user-strategies/{sid}/publish", headers=H(env, "alice"))).status_code == 409

    async def backtest_status(who):
        async with env["Session"]() as db:
            row = await db.get(Strategy, sid)
            try:
                await assert_strategy_backtest_access(db, row, {"user_id": str(env["ids"][who])})
                return 200
            except HTTPException as exc:
                return exc.status_code

    assert await backtest_status("alice") == 409

    # Bob cannot touch Alice's private strategy through ANY endpoint (404, not 403).
    for method, path in [
        ("GET", f"/api/v1/user-strategies/{sid}"), ("PATCH", f"/api/v1/user-strategies/{sid}"),
        ("GET", f"/api/v1/user-strategies/{sid}/verification"), ("POST", f"/api/v1/user-strategies/{sid}/verify"),
        ("POST", f"/api/v1/user-strategies/{sid}/duplicate"), ("POST", f"/api/v1/user-strategies/{sid}/archive"),
        ("POST", f"/api/v1/user-strategies/{sid}/publish"), ("POST", f"/api/v1/user-strategies/{sid}/unpublish"),
        ("GET", f"/api/v1/user-strategies/public/{sid}"), ("GET", f"/api/v1/strategies/{sid}"),
        ("GET", f"/api/v1/strategies/{sid}/runtime-config"), ("GET", f"/api/v1/strategies/{sid}/runtime-presets"),
    ]:
        res = await c.request(method, path, headers=H(env, "bob"), json={"name": "hijack"} if method == "PATCH" else None)
        assert res.status_code == 404, (method, path, res.status_code, res.text)
        assert SECRET_MARK not in res.text
    assert await backtest_status("bob") == 404

    await verify_and_wait(env, "alice", sid, "PASSED")
    assert await backtest_status("alice") == 200 and await backtest_status("bob") == 404

    # Publish: Bob can discover + backtest, but never sees the source.
    pub = await c.post(f"/api/v1/user-strategies/{sid}/publish", headers=H(env, "alice"))
    assert pub.status_code == 200 and pub.json()["data"]["visibility"] == "PUBLIC"
    discovered = (await c.get("/api/v1/user-strategies/public", headers=H(env, "bob"))).json()["data"]
    assert [d["id"] for d in discovered] == [sid] and discovered[0]["creatorName"] == "Alice" and discovered[0]["isMine"] is False
    for path in ["/api/v1/user-strategies/public", f"/api/v1/user-strategies/public/{sid}", f"/api/v1/strategies/{sid}",
                 "/api/v1/strategies/", "/api/v1/strategies/backtest-eligible", f"/api/v1/strategies/{sid}/runtime-config"]:
        res = await c.get(path, headers=H(env, "bob"))
        assert res.status_code == 200, (path, res.text)
        assert SECRET_MARK not in res.text and "sourceCode" not in res.text, path
    eligible = (await c.get("/api/v1/strategies/backtest-eligible", headers=H(env, "bob"))).json()["data"]
    mine = next(item for item in eligible if item["id"] == sid)
    assert mine["parameters"]["code_attached"] is True and "source_code" not in mine["parameters"]
    assert await backtest_status("bob") == 200
    # Public template list stays for platform templates only.
    templates = (await c.get("/api/v1/strategies/templates")).json()["data"] or []
    assert sid not in {t["id"] for t in templates}

    # Editing a public strategy unpublishes it until re-verified.
    res = await c.patch(f"/api/v1/user-strategies/{sid}", headers=H(env, "alice"),
                        json={"content": {"creation_method": "PYTHON_EDITOR", "source_code": PY_GOOD + "\n# v2\n", "strategy_params": {"lookback": 20}}})
    assert res.json()["data"]["unpublished"] is True and res.json()["data"]["visibility"] == "PRIVATE"
    assert (await c.get("/api/v1/user-strategies/public", headers=H(env, "bob"))).json()["data"] == []
    assert await backtest_status("bob") == 404 and await backtest_status("alice") == 409

    await verify_and_wait(env, "alice", sid, "PASSED")
    await c.post(f"/api/v1/user-strategies/{sid}/publish", headers=H(env, "alice"))
    assert await backtest_status("bob") == 200
    unpub = await c.post(f"/api/v1/user-strategies/{sid}/unpublish", headers=H(env, "alice"))
    assert unpub.json()["data"]["visibility"] == "PRIVATE"
    assert await backtest_status("bob") == 404
    assert (await c.get(f"/api/v1/user-strategies/public/{sid}", headers=H(env, "bob"))).status_code == 404

    # Tampering with stored content outside the API (hash mismatch) blocks backtests.
    async with env["Session"]() as db:
        row = await db.get(Strategy, sid)
        params = dict(row.parameters)
        params["source_code"] = PY_GOOD.replace("lookback=20", "lookback=5")
        row.parameters = params
        await db.commit()
    assert await backtest_status("alice") == 409


@requires_pg
@pytest.mark.asyncio
async def test_admin_access_and_stale_admin_token(env):
    from app.db.models import User

    c = env["client"]
    s = await create(env, "alice", python_payload())
    # Admin reads through admin endpoints (with source) and the legacy detail endpoint.
    listing = await c.get("/api/v1/user-strategies/admin/all", headers=H(env, "admin"))
    assert listing.status_code == 200 and s["id"] in {i["id"] for i in listing.json()["data"]}
    detail = await c.get(f"/api/v1/user-strategies/admin/{s['id']}", headers=H(env, "admin"))
    assert detail.status_code == 200 and SECRET_MARK in detail.json()["data"]["sourceCode"]
    assert (await c.get(f"/api/v1/strategies/{s['id']}", headers=H(env, "admin"))).status_code == 200
    # Admins do not get owner endpoints for other users' strategies.
    assert (await c.get(f"/api/v1/user-strategies/{s['id']}", headers=H(env, "admin"))).status_code == 404
    # Normal users are forbidden from admin endpoints.
    assert (await c.get("/api/v1/user-strategies/admin/all", headers=H(env, "bob"))).status_code == 403
    assert (await c.get(f"/api/v1/user-strategies/admin/{s['id']}", headers=H(env, "bob"))).status_code == 403

    # Demote the admin in the DB: the still-valid JWT (role=admin) must not grant access.
    async with env["Session"]() as db:
        (await db.get(User, env["ids"]["admin"])).role = "user"
        await db.commit()
    assert (await c.get("/api/v1/user-strategies/admin/all", headers=H(env, "admin"))).status_code == 403
    res = await c.get(f"/api/v1/strategies/{s['id']}", headers=H(env, "admin"))
    assert res.status_code == 404 and SECRET_MARK not in res.text


@requires_pg
@pytest.mark.asyncio
async def test_existing_strategies_preserved_and_source_never_leaks(env):
    from app.api.v1.strategies import assert_strategy_backtest_access
    from app.db.models import Strategy
    from fastapi import HTTPException

    c = env["client"]
    async with env["Session"]() as db:
        db.add(Strategy(id="tpl-ema", name="Public EMA Template", visibility="PUBLIC", lifecycle_status="PUBLISHED",
                        parameters={"source_code": f"# {SECRET_MARK} template", "engine_mode": "DYNAMIC_DB", "market": "FX"}))
        db.add(Strategy(id="req-alice", name="Alice Request Build", visibility="PRIVATE", lifecycle_status="PRIVATE_DEPLOYED",
                        created_by=env["ids"]["alice"], parameters={"source_code": f"# {SECRET_MARK} request", "engine_mode": "DYNAMIC_DB"}))
        await db.commit()

    templates = await c.get("/api/v1/strategies/templates")  # unauthenticated endpoint
    assert templates.status_code == 200
    items = templates.json()["data"]
    assert [i["id"] for i in items] == ["tpl-ema"] and items[0]["parameters"]["code_attached"] is True
    assert SECRET_MARK not in templates.text

    my = (await c.get("/api/v1/strategies/my", headers=H(env, "alice"))).json()["data"]
    assert [i["id"] for i in my["strategies"]] == ["req-alice"]
    for who in ("alice", "bob"):
        for path in ["/api/v1/strategies/", "/api/v1/strategies/my", "/api/v1/strategies/backtest-eligible", "/api/v1/strategies/tpl-ema"]:
            res = await c.get(path, headers=H(env, who))
            assert res.status_code == 200 and SECRET_MARK not in res.text, (who, path)
    assert (await c.get("/api/v1/strategies/req-alice", headers=H(env, "bob"))).status_code == 404
    # Admin keeps existing source access on the legacy detail endpoint.
    admin_detail = (await c.get("/api/v1/strategies/req-alice", headers=H(env, "admin"))).json()["data"]
    assert SECRET_MARK in admin_detail["source_code"]

    async def status(sid, who):
        async with env["Session"]() as db:
            try:
                await assert_strategy_backtest_access(db, await db.get(Strategy, sid), {"user_id": str(env["ids"][who])})
                return 200
            except HTTPException as exc:
                return exc.status_code

    assert await status("tpl-ema", "bob") == 200
    assert await status("req-alice", "alice") == 200
    assert await status("req-alice", "bob") == 404  # previously runnable by any user who knew the id
    assert await status("req-alice", "admin") == 200


@requires_pg
@pytest.mark.asyncio
async def test_backtest_uses_isolated_sandbox_for_user_strategies(env):
    import numpy as np
    import pandas as pd

    from app.db.models import Strategy
    from app.services.backtest_service import BacktestService
    from app.services.dynamic_strategy_loader import load_dynamic_strategy_class
    from engine.backtest_engine import BacktestParams, run_backtest_engine

    s = await create(env, "alice", builder_payload())
    async with env["Session"]() as db:
        from app.services.backtest_service import StrategyNotFoundError
        with pytest.raises(StrategyNotFoundError, match="verification"):
            await BacktestService._get_strategy_details(db, s["id"])
    await verify_and_wait(env, "alice", s["id"], "PASSED")
    async with env["Session"]() as db:
        _row, klass, params, _name = await BacktestService._get_strategy_details(db, s["id"])
    assert klass.__name__ == "SandboxedUserStrategy" and params == BUILDER["strategy_params"]

    rng = np.random.default_rng(9)
    n = 1500
    close = 100 + np.cumsum(rng.normal(0, 0.6, n))
    df = pd.DataFrame({"Date": pd.date_range("2025-03-03", periods=n, freq="15min"), "Open": close, "High": close + 0.5,
                       "Low": close - 0.5, "Close": close, "Volume": 1000.0})
    bp = BacktestParams(initial_capital=10_000)
    sandboxed = await asyncio.to_thread(run_backtest_engine, df, klass, dict(params), bp)
    direct = run_backtest_engine(df, load_dynamic_strategy_class(builder_payload()["source_code"]), dict(params), bp)
    assert sandboxed.total_trades == direct.total_trades > 0
    assert [round(t.pnl, 6) for t in sandboxed.trades] == [round(t.pnl, 6) for t in direct.trades]


@requires_pg
@pytest.mark.asyncio
async def test_migration_downgrade_and_upgrade_with_data(env):
    from sqlalchemy import text

    s = await create(env, "alice", python_payload())
    await verify_and_wait(env, "alice", s["id"], "PASSED")
    run, migration = env["run"], env["migration"]

    async def columns():
        async with env["engine"].connect() as conn:
            rows = await conn.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name='strategies' AND table_schema=current_schema()"))
            tables = await conn.execute(text("SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()"))
            return {r[0] for r in rows}, {r[0] for r in tables}

    cols, tables = await columns()
    assert {"creation_method", "content_sha256", "latest_verification_id"} <= cols and "strategy_verifications" in tables
    async with env["engine"].begin() as conn:
        await conn.run_sync(run(migration.downgrade))
    cols, tables = await columns()
    assert not ({"creation_method", "content_sha256", "latest_verification_id"} & cols) and "strategy_verifications" not in tables
    async with env["engine"].connect() as conn:  # strategy rows survive the downgrade
        assert (await conn.execute(text("SELECT count(*) FROM strategies WHERE id=:i"), {"i": s["id"]})).scalar() == 1
    async with env["engine"].begin() as conn:
        await conn.run_sync(run(migration.upgrade))
    cols, tables = await columns()
    assert {"creation_method", "content_sha256", "latest_verification_id"} <= cols and "strategy_verifications" in tables

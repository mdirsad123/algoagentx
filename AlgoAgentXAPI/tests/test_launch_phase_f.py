"""Phase F: launch readiness - full user journey, feature gating, account security.

Static tests always run. PostgreSQL tests need USER_STRATEGY_TEST_DATABASE_URL pointing at
a DISPOSABLE database; every test gets its own schema (Phase D harness), real API routes,
the real backtest worker code path and the real sandbox child process.
Payments are sandbox-only (fake Razorpay order/payment API, real SDK signature check).
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio

from test_user_strategy_backtests import (  # noqa: F401 - `bt` is the shared Phase D fixture
    BUILDER,
    BUILDER_SOURCE,
    PY_BREAKOUT,
    SECRET_MARK,
    TIMEFRAME,
    H,
    bt,
    builder_body,
    detail,
    python_body,
    result_of,
    run_body,
    run_to_completion,
    verify,
)
from test_billing_phase_e import FakeRazorpay, KEY_ID, KEY_SECRET, WEBHOOK_SECRET, checkout_signature  # noqa: E402

DB_URL = os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="USER_STRATEGY_TEST_DATABASE_URL not set")
ROOT = Path(__file__).resolve().parents[1]
INSUFFICIENT = "Your backtest credits are insufficient."


# =========================================================================== static

def test_strategy_guide_is_downloadable_and_matches_backend_copy():
    public_copy = ROOT.parent / "AlgoAgentXApp" / "public" / "docs" / "STRATEGY_AUTHORING_GUIDE.md"
    backend_copy = ROOT / "STRATEGY_AUTHORING_GUIDE.md"
    if not public_copy.exists():
        pytest.skip("frontend checkout not present")
    text = public_copy.read_text(encoding="utf-8")
    assert text == backend_copy.read_text(encoding="utf-8")
    assert "class Strategy" in text and "generate" in text and "Position" in text


def test_seccomp_filter_program_is_well_formed():
    from app.services.strategy_sandbox import seccomp

    for machine in ("x86_64", "aarch64"):
        program = seccomp.build_filter(machine)
        assert len(program) % 8 == 0 and len(program) // 8 == 11
    with pytest.raises(seccomp.SeccompUnavailable):
        seccomp.build_filter("sparc")


def test_sandbox_requires_syscall_filter_wherever_rlimits_are_required(monkeypatch):
    from app.services.strategy_sandbox import executor

    monkeypatch.delenv("STRATEGY_SANDBOX_REQUIRE_SECCOMP", raising=False)
    monkeypatch.setenv("STRATEGY_SANDBOX_REQUIRE_RLIMITS", "true")
    assert executor._require_seccomp() is sys.platform.startswith("linux")
    monkeypatch.setenv("STRATEGY_SANDBOX_REQUIRE_RLIMITS", "false")
    assert executor._require_seccomp() is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="seccomp is Linux-only")
def test_sandbox_child_has_no_network_or_exec():  # pragma: no cover - runs in Linux CI/containers
    import subprocess

    child = (
        "import socket, os, sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from app.services.strategy_sandbox import seccomp\n"
        "seccomp.install()\n"
        "try:\n    socket.socket(); print('socket-open')\nexcept PermissionError:\n    print('socket-denied')\n"
        "try:\n    os.execv('/bin/true', ['/bin/true'])\nexcept PermissionError:\n    print('exec-denied')\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", child], capture_output=True, text=True).stdout
    assert "socket-denied" in out and "exec-denied" in out


def test_debug_auth_endpoints_fail_closed(monkeypatch):
    from app.api.v1 import auth
    from app.core.config import settings

    monkeypatch.delenv("ENABLE_DEBUG_AUTH_ENDPOINTS", raising=False)
    for env in ("development", "staging", "", "prod", "production"):
        monkeypatch.setattr(settings, "env", env, raising=False)
        assert auth._debug_auth_endpoints_enabled() is False
    monkeypatch.setenv("ENABLE_DEBUG_AUTH_ENDPOINTS", "true")
    monkeypatch.setattr(settings, "env", "staging", raising=False)
    assert auth._debug_auth_endpoints_enabled() is False
    monkeypatch.setattr(settings, "env", "development", raising=False)
    assert auth._debug_auth_endpoints_enabled() is True


# =========================================================================== fixture

@pytest_asyncio.fixture
async def launch(bt, monkeypatch):
    """Phase D harness + launch configuration: FREE/PRO plans, sandbox payments."""
    import uuid as _uuid

    from app.api.v1 import auth as auth_module
    from app.api.v1 import billing as billing_module
    from app.api.v1 import payments as payments_module
    from app.api.v1 import subscriptions as subscriptions_module
    from app.core import rate_limit
    from app.core.account_status import invalidate_account_cache
    from app.core.config import settings
    from app.db.models import Plan
    from app.services.billing.credit_cost_service import CreditCostService

    # Signup/login limits are process-wide; earlier test files must not exhaust them for this one.
    rate_limit.reset_local_limits()

    async with bt["Session"]() as db:
        db.add(Plan(id=_uuid.uuid4(), code="FREE", billing_period="NONE", price_inr=0, price_usd=Decimal("0"),
                    included_credits=50, features={}, is_active=True))
        db.add(Plan(id=_uuid.uuid4(), code="PRO", billing_period="MONTHLY", price_inr=999, price_usd=Decimal("12"),
                    included_credits=500, features={}, is_active=True))
        await CreditCostService.ensure_table(db)
        await db.commit()

    store = {"orders": {}, "payments": {}}
    client = FakeRazorpay(store)
    for module in (billing_module, payments_module, subscriptions_module):
        monkeypatch.setattr(module, "_get_razorpay_client", lambda: client)
    monkeypatch.setattr(settings, "razorpay_key_id", KEY_ID, raising=False)
    monkeypatch.setattr(settings, "razorpay_key_secret", KEY_SECRET, raising=False)
    monkeypatch.setattr(settings, "razorpay_webhook_secret", WEBHOOK_SECRET, raising=False)
    monkeypatch.setattr(auth_module, "async_session", bt["Session"])
    invalidate_account_cache()
    bt["store"] = store
    yield bt
    invalidate_account_cache()


async def scalar(bt, sql, **params):
    from sqlalchemy import text

    async with bt["engine"].connect() as conn:
        return (await conn.execute(text(sql), params)).scalar()


async def execute(bt, sql, **params):
    from sqlalchemy import text

    async with bt["engine"].begin() as conn:
        await conn.execute(text(sql), params)


async def wallet(bt, user_id) -> int:
    return int(await scalar(bt, "SELECT balance FROM user_credits WHERE CAST(user_id AS TEXT)=:u", u=str(user_id)) or 0)


async def signup_and_login(bt, label, email, password="Launch-Pass-123"):
    c = bt["client"]
    res = await c.post("/api/v1/auth/signup", json={"email": email, "password": password, "fullname": label.title()})
    assert res.status_code == 200, res.text
    user_id = res.json()["user"]["id"]
    # Password login requires a verified email (the emailed link is covered in test_auth_security_pg).
    await execute(bt, "UPDATE users SET email_verified = true WHERE CAST(id AS TEXT) = :u", u=str(user_id))
    login = await c.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    bt["tokens"][label] = login.cookies.get("aax_session")
    assert bt["tokens"][label] and "access_token" not in login.json()
    c.cookies.clear()  # later requests authenticate explicitly with the bearer header
    bt["ids"][label] = user_id
    return user_id


# =========================================================================== 1. full user journey

@requires_pg
@pytest.mark.asyncio
async def test_complete_user_journey_all_three_creation_methods(launch):
    bt = launch
    c = bt["client"]

    # 1-3. Register, starter credits, log in.
    uid = await signup_and_login(bt, "journey", "journey@example.com")
    assert await wallet(bt, uid) == 50
    me = await c.get("/api/v1/auth/me", headers=H(bt, "journey"))
    assert me.status_code == 200 and me.json()["user"]["role"] == "user"

    # 4. Strategies area: templates are listed.
    templates = await c.get("/api/v1/strategies/templates", headers=H(bt, "journey"))
    assert templates.status_code == 200

    # 6-11. All three creation methods: private draft -> verify -> backtest-ready.
    bodies = {
        "builder": builder_body(),
        "python": python_body(name="Journey Python Breakout"),
        "upload": {**python_body(name="Journey Uploaded Breakout"), "creation_method": "PYTHON_UPLOAD",
                   "source_file_name": "my_breakout.py"},
    }
    created = {}
    for key, body in bodies.items():
        res = await c.post("/api/v1/user-strategies", json=body, headers=H(bt, "journey"))
        assert res.status_code == 201, (key, res.text)
        draft = res.json()["data"]
        assert draft["backtestReady"] is False  # saved as a private draft
        assert str(draft.get("visibility", "PRIVATE")).upper() == "PRIVATE"
        await verify(bt, "journey", draft["id"])
        ready = (await c.get(f"/api/v1/user-strategies/{draft['id']}", headers=H(bt, "journey"))).json()["data"]
        assert ready["backtestReady"] is True, (key, ready)
        created[key] = ready
    assert created["upload"]["creationMethod"] == "PYTHON_UPLOAD"

    # 12. My Strategies.
    mine = (await c.get("/api/v1/user-strategies", headers=H(bt, "journey"))).json()["data"]
    mine_ids = {row["id"] for row in (mine.get("items") if isinstance(mine, dict) else mine)}
    assert {s["id"] for s in created.values()} <= mine_ids

    # 13-14. Standard backtest for each creation method, exact credit deduction.
    reports = {}
    for key, strategy in created.items():
        quote = await c.post("/api/v1/backtests/cost-preview", json={
            k: v for k, v in run_body(strategy["id"]).items() if k in {"strategy_id", "instrument_id", "timeframe", "start_date", "end_date", "capital"}
        }, headers=H(bt, "journey"))
        assert quote.status_code == 200, quote.text
        cost = int(quote.json()["data"]["total_cost"])
        before = await wallet(bt, uid)
        assert before >= cost, (key, before, cost)
        job_id, _, job_payload, status = await run_to_completion(bt, "journey", strategy["id"], strategy_version=strategy["contentSha256"])
        assert status == "completed", (key, job_payload)
        assert await wallet(bt, uid) == before - cost
        reports[key] = result_of(job_payload)["backtest_id"]

    # 15. Backtest history.
    history = (await c.get("/api/v1/backtests/history", headers=H(bt, "journey"))).json()["data"]
    assert set(reports.values()) <= {row["id"] for row in history["backtests"]}

    # 16-17. Performance report, trades and metrics.
    report = await detail(bt, "journey", reports["python"])
    assert report.status_code == 200
    data = report.json()["data"]
    for key in ("total_trades", "win_rate", "net_profit", "profit_factor", "max_drawdown", "strategy_name", "instrument_symbol"):
        assert key in data["summary"], key
    assert data["summary"]["total_trades"] == len(data["trades"]) > 0 and data["equity_curve"]
    trade = data["trades"][0]
    assert {"entry_time", "exit_time", "side", "entry_price", "exit_price", "pnl"} <= set(trade)
    pin = data["summary"].get("strategy_version") or {}
    assert pin.get("content_sha256") == created["python"]["contentSha256"] and pin.get("strategy_id") == created["python"]["id"]

    # 18-19. Publish; another account sees it without the source.
    await signup_and_login(bt, "viewer", "viewer@example.com")
    assert (await c.post(f"/api/v1/user-strategies/{created['python']['id']}/publish", headers=H(bt, "journey"))).status_code == 200
    public = await c.get("/api/v1/user-strategies/public", headers=H(bt, "viewer"))
    assert public.status_code == 200 and created["python"]["id"] in public.text
    assert SECRET_MARK not in public.text and "journey@example.com" not in public.text
    one = await c.get(f"/api/v1/user-strategies/public/{created['python']['id']}", headers=H(bt, "viewer"))
    assert one.status_code == 200 and SECRET_MARK not in one.text

    # 20. Private isolation: builder + upload stay invisible and unusable for others.
    for key in ("builder", "upload"):
        sid = created[key]["id"]
        assert sid not in public.text
        assert (await c.get(f"/api/v1/user-strategies/{sid}", headers=H(bt, "viewer"))).status_code == 404
        assert (await c.get(f"/api/v1/user-strategies/public/{sid}", headers=H(bt, "viewer"))).status_code == 404
        run = await c.post("/api/v1/backtests/run", json=run_body(sid), headers=H(bt, "viewer"))
        assert run.status_code == 404 and SECRET_MARK not in run.text
    assert (await detail(bt, "viewer", reports["builder"])).status_code == 404

    # 21. Insufficient credits, then a sandbox credit-pack purchase restores the flow.
    await execute(bt, "UPDATE user_credits SET balance = 0 WHERE CAST(user_id AS TEXT)=:u", u=uid)
    blocked = await c.post("/api/v1/backtests/run", json=run_body(created["python"]["id"]), headers=H(bt, "journey"))
    assert blocked.status_code == 402 and (blocked.json().get("detail") or {}).get("message") == INSUFFICIENT

    order = await c.post("/api/v1/billing/checkout/create-order", json={"purchase_type": "CREDITS", "pack_code": "BASIC_250",
                                                                         "payment_method": "RAZORPAY_UPI"}, headers=H(bt, "journey"))
    assert order.status_code == 200, order.text
    order = order.json().get("data", order.json())
    order_id, paise = order["razorpay_order_id"], int(order["amount_paise"])
    payment_id = "pay_journey_0001"
    bt["store"]["payments"][payment_id] = {"id": payment_id, "order_id": order_id, "amount": paise, "status": "captured"}
    paid = await c.post("/api/v1/payments/verify", json={"order_id": order_id, "razorpay_payment_id": payment_id,
                                                           "razorpay_signature": checkout_signature(order_id, payment_id)}, headers=H(bt, "journey"))
    assert paid.status_code == 200, paid.text
    assert await wallet(bt, uid) == 250
    job_id, _, job_payload, status = await run_to_completion(bt, "journey", created["python"]["id"])
    assert status == "completed" and await wallet(bt, uid) < 250


# =========================================================================== 2. feature access

@requires_pg
@pytest.mark.asyncio
async def test_restricted_features_are_enforced_by_the_api(launch):
    bt = launch
    c = bt["client"]
    await signup_and_login(bt, "normal", "normal@example.com")
    owner_id = await signup_and_login(bt, "owner", "owner@example.com")

    gated = ("/api/v1/broker-accounts", "/api/v1/broker-accounts/providers/available", "/api/v1/live/deployments",
             "/api/v1/live/orders", "/api/v1/alerts")
    for path in gated:
        res = await c.get(path, headers=H(bt, "normal"))
        assert res.status_code == 403, (path, res.status_code)
        assert (res.json().get("detail") or {}).get("code") == "FEATURE_DISABLED", path
    features = (await c.get("/api/v1/users/me/features", headers=H(bt, "normal"))).json()["data"]["features"]
    assert {k: features[k] for k in ("brokers", "live_trading", "alerts")} == {"brokers": False, "live_trading": False, "alerts": False}

    # A normal user cannot grant themselves anything, nor reach admin APIs.
    assert (await c.put(f"/api/v1/admin/users/{owner_id}/feature-access", json={"brokers": True},
                        headers=H(bt, "owner"))).status_code == 403
    assert (await c.get("/api/v1/admin/users", headers=H(bt, "normal"))).status_code == 403

    # The platform owner's personal account keeps exactly the features granted by Admin.
    grant = await c.put(f"/api/v1/admin/users/{owner_id}/feature-access", json={"brokers": True, "live_trading": True},
                        headers=H(bt, "admin"))
    assert grant.status_code == 200, grant.text
    assert (await c.get("/api/v1/broker-accounts", headers=H(bt, "owner"))).status_code != 403
    assert (await c.get("/api/v1/live/deployments", headers=H(bt, "owner"))).status_code != 403
    assert (await c.get("/api/v1/alerts", headers=H(bt, "owner"))).status_code == 403  # not granted
    for path in gated:  # no global enablement
        assert (await c.get(path, headers=H(bt, "normal"))).status_code == 403


# =========================================================================== 3. account security

@requires_pg
@pytest.mark.asyncio
async def test_deactivation_and_demotion_apply_to_existing_sessions(launch):
    bt = launch
    c = bt["client"]
    uid = await signup_and_login(bt, "member", "member@example.com")
    assert (await c.get("/api/v1/credits/balance", headers=H(bt, "member"))).status_code == 200

    res = await c.patch(f"/api/v1/admin/users/{uid}/status", json={"is_active": False}, headers=H(bt, "admin"))
    assert res.status_code == 200, res.text
    blocked = await c.get("/api/v1/credits/balance", headers=H(bt, "member"))
    # Deactivation revokes existing sessions (401); a still-valid session is refused as deactivated (403).
    assert blocked.status_code == 401 or (blocked.status_code == 403 and "deactivated" in blocked.text), blocked.text
    login = await c.post("/api/v1/auth/login", json={"email": "member@example.com", "password": "Launch-Pass-123"})
    assert login.status_code == 403
    wrong = await c.post("/api/v1/auth/login", json={"email": "member@example.com", "password": "wrong-password"})
    assert wrong.status_code == 401  # deactivation is not revealed without the password

    assert (await c.patch(f"/api/v1/admin/users/{uid}/status", json={"is_active": True}, headers=H(bt, "admin"))).status_code == 200
    # Reactivation does not resurrect the revoked session: the member must sign in again.
    assert (await c.get("/api/v1/credits/balance", headers=H(bt, "member"))).status_code == 401
    relogin = await c.post("/api/v1/auth/login", json={"email": "member@example.com", "password": "Launch-Pass-123"})
    assert relogin.status_code == 200, relogin.text
    bt["tokens"]["member"] = relogin.cookies.get("aax_session")
    c.cookies.clear()
    assert (await c.get("/api/v1/credits/balance", headers=H(bt, "member"))).status_code == 200

    # Promotion then demotion: any role change revokes existing sessions, so a token issued
    # before a promotion never gains admin rights.
    assert (await c.patch(f"/api/v1/admin/users/{uid}/role", json={"role": "admin"}, headers=H(bt, "admin"))).status_code == 200
    assert (await c.get("/api/v1/admin/users", headers=H(bt, "member"))).status_code == 401
    assert (await c.patch(f"/api/v1/admin/users/{uid}/role", json={"role": "user"}, headers=H(bt, "admin"))).status_code == 200
    relogin = await c.post("/api/v1/auth/login", json={"email": "member@example.com", "password": "Launch-Pass-123"})
    assert relogin.status_code == 200, relogin.text
    bt["tokens"]["member"] = relogin.cookies.get("aax_session")
    c.cookies.clear()
    assert (await c.get("/api/v1/admin/users", headers=H(bt, "member"))).status_code == 403
    assert (await c.get("/api/v1/admin/email/settings/status", headers=H(bt, "member"))).status_code == 403

    # Deleted account (no history, so really removed): its still-valid token stops working.
    import uuid as _uuid

    from app.api.v1 import auth as auth_module
    from app.db.models import User

    ghost = _uuid.uuid4()
    async with bt["Session"]() as db:
        db.add(User(id=ghost, email="ghost@example.com", password_hash="x", role="user"))
        await db.commit()
        bt["tokens"]["ghost"] = auth_module._create_access_token(await db.get(User, ghost), mfa_verified=True)
    assert (await c.get("/api/v1/user-strategies", headers=H(bt, "ghost"))).status_code == 200
    assert (await c.delete(f"/api/v1/admin/users/{ghost}", headers=H(bt, "admin"))).json()["data"]["deleted"] is True
    assert (await c.get("/api/v1/user-strategies", headers=H(bt, "ghost"))).status_code == 401


@requires_pg
@pytest.mark.asyncio
async def test_admin_delete_never_destroys_financial_records(launch):
    bt = launch
    c = bt["client"]
    uid = await signup_and_login(bt, "leaver", "leaver@example.com")  # has a starter-credit ledger row
    ledger_before = await scalar(bt, "SELECT count(*) FROM credit_transactions WHERE CAST(user_id AS TEXT)=:u", u=uid)
    assert ledger_before == 1

    res = await c.delete(f"/api/v1/admin/users/{uid}", headers=H(bt, "admin"))
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"deleted": False, "deactivated": True}
    assert await scalar(bt, "SELECT count(*) FROM credit_transactions WHERE CAST(user_id AS TEXT)=:u", u=uid) == ledger_before
    assert await scalar(bt, "SELECT is_active FROM users WHERE CAST(id AS TEXT)=:u", u=uid) is False
    assert (await c.get("/api/v1/credits/balance", headers=H(bt, "leaver"))).status_code in (401, 403)  # session revoked or refused

    # An account with no history at all can still be removed.
    import uuid as _uuid

    from app.db.models import User

    blank = _uuid.uuid4()
    async with bt["Session"]() as db:
        db.add(User(id=blank, email="blank@example.com", password_hash="x", role="user"))
        await db.commit()
    res = await c.delete(f"/api/v1/admin/users/{blank}", headers=H(bt, "admin"))
    assert res.status_code == 200 and res.json()["data"]["deleted"] is True
    assert await scalar(bt, "SELECT count(*) FROM users WHERE id=:u", u=blank) == 0


@requires_pg
@pytest.mark.asyncio
async def test_unauthenticated_and_forged_requests_are_rejected(launch):
    bt = launch
    c = bt["client"]
    from jose import jwt

    for path in ("/api/v1/credits/balance", "/api/v1/user-strategies", "/api/v1/backtests/history", "/api/v1/admin/users"):
        assert (await c.get(path)).status_code in (401, 403), path
    forged = jwt.encode({"sub": str(bt["ids"]["admin"]), "role": "admin"}, "not-the-server-secret", algorithm="HS256")
    assert (await c.get("/api/v1/admin/users", headers={"Authorization": f"Bearer {forged}"})).status_code == 401
    assert (await c.get("/api/v1/auth/debug/db")).status_code == 404
    assert (await c.post("/api/v1/auth/debug/reset-password", json={"email": "alice@example.com", "new_password": "x" * 12})).status_code == 404


# =========================================================================== 7. admin moderation

@requires_pg
@pytest.mark.asyncio
async def test_admin_can_unpublish_a_community_strategy(launch):
    from test_user_strategy_backtests import create_verified

    bt = launch
    c = bt["client"]
    s = await create_verified(bt, "alice", python_body(name="Needs Moderation"), publish=True)
    assert s["id"] in (await c.get("/api/v1/user-strategies/public", headers=H(bt, "bob"))).text

    assert (await c.post(f"/api/v1/user-strategies/admin/{s['id']}/unpublish", headers=H(bt, "bob"))).status_code == 403
    listing = await c.get("/api/v1/user-strategies/admin/all", headers=H(bt, "admin"))
    assert listing.status_code == 200 and s["id"] in listing.text and SECRET_MARK not in listing.text
    res = await c.post(f"/api/v1/user-strategies/admin/{s['id']}/unpublish", headers=H(bt, "admin"))
    assert res.status_code == 200 and res.json()["data"]["visibility"] == "PRIVATE"
    assert s["id"] not in (await c.get("/api/v1/user-strategies/public", headers=H(bt, "bob"))).text
    owner_view = (await c.get(f"/api/v1/user-strategies/{s['id']}", headers=H(bt, "alice"))).json()["data"]
    assert owner_view["backtestReady"] is True  # content and verification untouched

"""Authentication & session hardening against a real PostgreSQL schema.

Needs AUTH_TEST_DATABASE_URL (or USER_STRATEGY_TEST_DATABASE_URL) pointing at a
DISPOSABLE database. Each test gets its own schema built from the ORM models, the real
API routes, and captured (never sent) emails.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
import uuid

import pytest
import pytest_asyncio

DB_URL = os.getenv("AUTH_TEST_DATABASE_URL") or os.getenv("USER_STRATEGY_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not DB_URL, reason="AUTH_TEST_DATABASE_URL not set")
pytestmark = [requires_pg, pytest.mark.asyncio]

PASSWORD = "Strong-pass-42"


@pytest.fixture(scope="module")
def event_loop_policy():
    """asyncpg can stall on Windows' Proactor loop under concurrent queries; the selector
    loop is reliable. Linux/CI keeps the default policy."""
    import sys

    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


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
async def env(monkeypatch):
    import httpx
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.main  # noqa: F401 - registers every model
    from app.api.v1 import auth as auth_module
    from app.core import rate_limit
    from app.core.account_status import invalidate_account_cache
    from app.core.config import settings
    from app.core.dependencies import get_db
    from app.core import passwords
    from app.core.passwords import hash_password
    from app.db.models import User
    from app.main import app as fastapi_app
    from app.services import email_service

    monkeypatch.setattr(passwords, "BCRYPT_ROUNDS", 4)  # speed only; cost 12 is covered in test_auth_security
    schema = f"auth_test_{uuid.uuid4().hex[:10]}"
    admin_engine = create_async_engine(DB_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(DB_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(_no_fk_metadata().create_all)
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active boolean DEFAULT true"))
    Session = async_sessionmaker(engine, expire_on_commit=False)

    pw = hash_password(PASSWORD)
    ids = {name: uuid.uuid4() for name in ("alice", "bob", "unverified", "admin", "admin2")}
    async with Session() as db:
        for name, uid in ids.items():
            db.add(User(
                id=uid, email=f"{name}@example.com", password_hash=pw, fullname=name.title(),
                role="admin" if name.startswith("admin") else "user",
                email_verified=name != "unverified", session_version=0,
                google_sub="google-admin-sub" if name == "admin" else None,
            ))
        await db.commit()

    async def _get_db():
        session = Session()
        try:
            yield session
        finally:
            await session.close()

    outbox: list[dict] = []

    async def capture_otp(email, otp, *_a, **_k):
        outbox.append({"kind": "otp", "to": email, "otp": otp})
        return True

    async def capture_verify(email, link, *_a, **_k):
        outbox.append({"kind": "verify", "to": email, "token": link.split("token=", 1)[1], "link": link})
        return True

    async def capture_reset(email, link, *_a, **_k):
        outbox.append({"kind": "reset", "to": email, "token": link.split("token=", 1)[1]})
        return True

    async def no_alert(*_a, **_k):
        return False

    async def no_provision(*_a, **_k):
        return None

    fastapi_app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(auth_module, "async_session", Session)
    monkeypatch.setattr(auth_module, "provision_new_user_safely", no_provision)
    monkeypatch.setattr(email_service, "send_admin_login_otp_email", capture_otp)
    monkeypatch.setattr(email_service, "send_email_verification_email", capture_verify)
    monkeypatch.setattr(email_service, "send_password_reset_link_email", capture_reset)
    monkeypatch.setattr(email_service, "send_login_alert", no_alert)
    monkeypatch.setattr(settings, "require_email_verification", True)
    monkeypatch.setattr(settings, "auth_cookie_secure", False)
    rate_limit.reset_local_limits()
    invalidate_account_cache()

    transport = httpx.ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def token(name, *, mfa=False, mfa_at=None):
            from app.core.security import issue_session_token

            async with Session() as db:
                user = await db.get(User, ids[name])
                return issue_session_token(
                    user_id=str(user.id), email=user.email, role=user.role, session_version=user.session_version,
                    mfa_verified=mfa, mfa_at=mfa_at,
                ).token

        yield {"client": client, "Session": Session, "ids": ids, "outbox": outbox, "token": token,
               "app": fastapi_app, "settings": settings, "auth": auth_module}

    fastapi_app.dependency_overrides.pop(get_db, None)
    rate_limit.reset_local_limits()
    await engine.dispose()
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin_engine.dispose()


def H(token):
    return {"Authorization": f"Bearer {token}"}


async def sql(env, statement, **params):
    from sqlalchemy import text

    async with env["Session"]() as db:
        result = await db.execute(text(statement), params)
        await db.commit()
        try:
            return result.scalar()
        except Exception:
            return None


async def admin_login(env, email="admin@example.com"):
    """Full password + OTP admin login; returns the session token from the cookie."""
    c = env["client"]
    res = await c.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200 and res.json()["requires_otp"] is True, res.text
    assert "aax_session" not in res.cookies
    otp = [m for m in env["outbox"] if m["kind"] == "otp" and m["to"] == email][-1]["otp"]
    res = await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": res.json()["otp_session_id"], "otp": otp})
    assert res.status_code == 200, res.text
    session = res.cookies.get("aax_session")
    c.cookies.clear()
    return session


# =========================================================================== login & cookies

async def test_unverified_user_cannot_log_in(env):
    res = await env["client"].post("/api/v1/auth/login", json={"email": "unverified@example.com", "password": PASSWORD})
    assert res.status_code == 403 and res.json()["detail"]["code"] == "EMAIL_NOT_VERIFIED"
    assert "aax_session" not in res.cookies


async def test_signup_requires_email_verification_and_link_is_single_use(env):
    c, outbox = env["client"], env["outbox"]
    res = await c.post("/api/v1/auth/signup", json={"email": "New@Example.com", "password": PASSWORD})
    assert res.status_code == 200 and res.json()["verification_required"] is True
    assert res.json()["user"]["role"] == "user" and "aax_session" not in res.cookies
    assert (await c.post("/api/v1/auth/login", json={"email": "new@example.com", "password": PASSWORD})).status_code == 403

    token = [m for m in outbox if m["kind"] == "verify"][-1]["token"]
    assert (await c.post("/api/v1/auth/verify-email", json={"token": token})).status_code == 200
    assert (await c.post("/api/v1/auth/verify-email", json={"token": token})).status_code == 400  # single use
    res = await c.post("/api/v1/auth/login", json={"email": "new@example.com", "password": PASSWORD})
    assert res.status_code == 200


async def test_verification_disabled_flow(env, monkeypatch):
    """REQUIRE_EMAIL_VERIFICATION=false: unverified users sign in with a valid password only;
    signup issues no token and does not mark the account verified; sessions stay secured."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "require_email_verification", False)
    c, outbox = env["client"], env["outbox"]

    # Existing unverified user: wrong password still fails, right password signs in.
    assert (await c.post("/api/v1/auth/login", json={"email": "unverified@example.com", "password": PASSWORD + "x"})).status_code == 401
    res = await c.post("/api/v1/auth/login", json={"email": "unverified@example.com", "password": PASSWORD})
    assert res.status_code == 200 and "aax_session" in res.cookies
    csrf = res.json()["csrf_token"]
    assert (await c.get("/api/v1/auth/me")).status_code == 200
    assert (await c.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf})).status_code == 200
    c.cookies.clear()
    assert (await c.get("/api/v1/auth/me")).status_code == 401  # protected route after logout

    # New signup: no verification email, account remains unverified, can sign in.
    res = await c.post("/api/v1/auth/signup", json={"email": "fresh@example.com", "password": PASSWORD})
    assert res.status_code == 200 and res.json()["verification_required"] is False
    assert res.json()["user"]["email_verified"] is False and "aax_session" not in res.cookies
    assert not [m for m in outbox if m["kind"] == "verify" and m["to"] == "fresh@example.com"]
    assert await sql(env, "SELECT email_verified FROM users WHERE email = 'fresh@example.com'") is False
    assert (await c.post("/api/v1/auth/login", json={"email": "fresh@example.com", "password": PASSWORD})).status_code == 200
    c.cookies.clear()

    # Admin MFA is unaffected.
    res = await c.post("/api/v1/auth/login", json={"email": "admin@example.com", "password": PASSWORD})
    assert res.status_code == 200 and res.json()["requires_otp"] is True and "aax_session" not in res.cookies


async def test_mobile_verification_link_uses_email_link_base_and_rejects_bad_tokens(env, monkeypatch):
    from app.core.config import settings

    c, outbox = env["client"], env["outbox"]
    monkeypatch.setattr(settings, "email_link_base_url", "http://192.168.1.50:3000/", raising=False)
    res = await c.post("/api/v1/auth/signup", json={"email": "phone@example.com", "password": PASSWORD})
    assert res.status_code == 200
    mail = [m for m in outbox if m["kind"] == "verify" and m["to"] == "phone@example.com"][-1]
    # Opens on a phone: LAN base + the public frontend page that posts the token to the API.
    assert mail["link"].startswith("http://192.168.1.50:3000/auth/verify-email?token=")

    for bad in ("", "not-a-real-token", mail["token"][:-2] + "xx"):
        assert (await c.post("/api/v1/auth/verify-email", json={"token": bad})).status_code in (400, 422)
    login = await c.post("/api/v1/auth/login", json={"email": "phone@example.com", "password": PASSWORD})
    assert login.status_code == 403  # still unverified after invalid tokens

    assert (await c.post("/api/v1/auth/verify-email", json={"token": mail["token"]})).status_code == 200
    assert (await c.post("/api/v1/auth/login", json={"email": "phone@example.com", "password": PASSWORD})).status_code == 200


async def test_signup_cannot_create_admin_and_enforces_password_policy(env):
    c = env["client"]
    weak = await c.post("/api/v1/auth/signup", json={"email": "weak@example.com", "password": "password"})
    assert weak.status_code == 400
    res = await c.post("/api/v1/auth/signup", json={"email": "sneaky@example.com", "password": PASSWORD, "role": "admin"})
    assert res.status_code == 200 and res.json()["user"]["role"] == "user"


async def test_verification_resend_is_capped(env):
    c, outbox = env["client"], env["outbox"]
    for _ in range(5):
        assert (await c.post("/api/v1/auth/resend-verification", json={"email": "unverified@example.com"})).status_code == 200
    assert len([m for m in outbox if m["kind"] == "verify"]) == 3
    tokens = [m["token"] for m in outbox if m["kind"] == "verify"]
    assert (await c.post("/api/v1/auth/verify-email", json={"token": tokens[0]})).status_code == 400  # superseded
    assert (await c.post("/api/v1/auth/verify-email", json={"token": tokens[-1]})).status_code == 200


async def test_login_sets_httponly_cookie_and_returns_no_token(env):
    c = env["client"]
    res = await c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})
    assert res.status_code == 200
    body = res.json()
    assert "access_token" not in body and body["token_type"] == "cookie" and body["csrf_token"]
    set_cookies = res.headers.get_list("set-cookie")
    session_cookie = next(v for v in set_cookies if v.startswith("aax_session="))
    assert "HttpOnly" in session_cookie and "Max-Age" not in session_cookie  # not remembered
    assert "no-store" in res.headers["cache-control"]
    assert (await c.get("/api/v1/auth/me")).json()["user"]["role"] == "user"


async def test_cookie_sessions_require_csrf_for_state_changes(env):
    c = env["client"]
    res = await c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})
    csrf = res.json()["csrf_token"]
    denied = await c.post("/api/v1/auth/logout-all")
    assert denied.status_code == 403 and denied.json()["detail"]["code"] == "CSRF_FAILED"
    assert (await c.post("/api/v1/auth/logout-all", headers={"X-CSRF-Token": "forged"})).status_code == 403
    assert (await c.post("/api/v1/auth/logout-all", headers={"X-CSRF-Token": csrf})).status_code == 200


async def test_logout_revokes_the_session_server_side(env):
    c = env["client"]
    res = await c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})
    token, csrf = res.cookies.get("aax_session"), res.json()["csrf_token"]
    assert (await c.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf})).status_code == 200
    c.cookies.clear()
    assert (await c.get("/api/v1/auth/me", headers=H(token))).status_code == 401  # stolen copy is dead too


async def test_remember_me_is_persistent_only_when_requested(env):
    c = env["client"]
    res = await c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD, "remember_me": True})
    session_cookie = next(v for v in res.headers.get_list("set-cookie") if v.startswith("aax_session="))
    assert "Max-Age" in session_cookie


async def test_login_brute_force_is_rate_limited(env):
    c = env["client"]
    codes = [(await c.post("/api/v1/auth/login", json={"email": "bob@example.com", "password": f"wrong-{i}"})).status_code
             for i in range(12)]
    assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]
    # Even the correct password is refused while the account is throttled.
    assert (await c.post("/api/v1/auth/login", json={"email": "bob@example.com", "password": PASSWORD})).status_code == 429


# =========================================================================== privileges

async def test_normal_user_cannot_access_any_admin_api(env):
    from fastapi.routing import APIRoute

    c = env["client"]
    user_token = await env["token"]("alice", mfa=True)  # even an "MFA" claim cannot help a user
    checked = 0
    for route in env["app"].routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/v1/admin"):
            continue
        path = re.sub(r"\{[^}:]+(:[^}]+)?\}", "1", route.path)
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            res = await c.request(method, path, headers=H(user_token), json={})
            assert res.status_code == 403, f"{method} {route.path} -> {res.status_code}"
            checked += 1
    assert checked > 50


async def test_modified_cookies_and_claims_cannot_grant_admin(env):
    from jose import jwt

    from app.core.config import settings

    c = env["client"]
    res = await c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})
    real = res.cookies.get("aax_session")
    # UI cookies / localStorage are never consulted by the API.
    c.cookies.set("loggedinuserrole", "admin")
    c.cookies.set("loggedinuserroleid", "admin")
    assert (await c.get("/api/v1/admin/users")).status_code == 403
    # Re-signing with any other key fails; flipping claims with the real key is impossible
    # without the secret, and even then the database role decides.
    claims = jwt.get_unverified_claims(real)
    claims.update(adm=True, mfa=True, role="admin", mfa_at=int(time.time()))
    c.cookies.clear()
    forged = jwt.encode(claims, "attacker-key", algorithm="HS256")
    assert (await c.get("/api/v1/admin/users", headers=H(forged))).status_code == 401
    insider = jwt.encode(claims, settings.jwt_secret_key, algorithm="HS256")
    assert (await c.get("/api/v1/admin/users", headers=H(insider))).status_code == 403


async def test_admin_password_login_requires_otp_and_non_mfa_tokens_get_nothing(env):
    c = env["client"]
    no_mfa = await env["token"]("admin", mfa=False)
    assert (await c.get("/api/v1/admin/users", headers=H(no_mfa))).status_code == 401
    assert (await c.get("/api/v1/auth/me", headers=H(no_mfa))).status_code == 401
    session = await admin_login(env)
    res = await c.get("/api/v1/admin/users", headers=H(session))
    assert res.status_code == 200
    assert (await c.get("/api/v1/auth/me", headers=H(session))).json()["user"]["mfa"] is True


async def test_admin_otp_is_mandatory_even_if_disabled_in_config(env, monkeypatch):
    monkeypatch.setattr(env["settings"], "admin_otp_enabled", False)
    res = await env["client"].post("/api/v1/auth/login", json={"email": "admin@example.com", "password": PASSWORD})
    assert res.status_code == 200 and res.json()["requires_otp"] is True and "aax_session" not in res.cookies


async def test_promotion_never_upgrades_existing_sessions_and_needs_fresh_mfa(env):
    c, ids = env["client"], env["ids"]
    alice_old = await env["token"]("alice")
    assert (await c.get("/api/v1/auth/me", headers=H(alice_old))).status_code == 200

    stale_admin = await env["token"]("admin", mfa=True, mfa_at=int(time.time()) - 3600)
    res = await c.patch(f"/api/v1/admin/users/{ids['alice']}/role", headers=H(stale_admin), json={"role": "admin"})
    assert res.status_code == 403 and res.json()["detail"]["code"] == "ADMIN_REAUTH_REQUIRED"
    res = await c.put(f"/api/v1/admin/users/{ids['alice']}", headers=H(stale_admin), json={"role": "admin"})
    assert res.status_code == 403
    res = await c.post("/api/v1/admin/users", headers=H(stale_admin),
                       json={"email": "newadmin@example.com", "password": PASSWORD, "role": "admin"})
    assert res.status_code == 403
    assert (await c.patch(f"/api/v1/admin/users/{ids['alice']}/role", headers=H(stale_admin), json={"role": "superuser"})).status_code in (403, 422)

    fresh_admin = await admin_login(env)
    res = await c.patch(f"/api/v1/admin/users/{ids['alice']}/role", headers=H(fresh_admin), json={"role": "admin"})
    assert res.status_code == 200, res.text
    # The session issued while alice was a normal user is dead everywhere.
    assert (await c.get("/api/v1/admin/users", headers=H(alice_old))).status_code == 401
    assert (await c.get("/api/v1/auth/me", headers=H(alice_old))).status_code == 401
    # Alice's own admin access starts only after her own password + OTP login.
    res = await c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})
    assert res.json().get("requires_otp") is True and "aax_session" not in res.cookies
    c.cookies.clear()
    alice_admin = await admin_login(env, "alice@example.com")
    assert (await c.get("/api/v1/admin/users", headers=H(alice_admin))).status_code == 200


async def test_demoted_admin_is_signed_out_immediately(env):
    c, ids = env["client"], env["ids"]
    admin2 = await env["token"]("admin2", mfa=True)
    assert (await c.get("/api/v1/admin/users", headers=H(admin2))).status_code == 200
    admin = await admin_login(env)
    assert (await c.patch(f"/api/v1/admin/users/{ids['admin2']}/role", headers=H(admin), json={"role": "user"})).status_code == 200
    assert (await c.get("/api/v1/admin/users", headers=H(admin2))).status_code == 401
    assert (await c.get("/api/v1/auth/me", headers=H(admin2))).status_code == 401
    # Cannot change own role.
    assert (await c.patch(f"/api/v1/admin/users/{ids['admin']}/role", headers=H(admin), json={"role": "user"})).status_code == 400


async def test_deactivation_revokes_sessions(env):
    c, ids = env["client"], env["ids"]
    bob = await env["token"]("bob")
    admin = await env["token"]("admin", mfa=True)
    assert (await c.patch(f"/api/v1/admin/users/{ids['bob']}/status", headers=H(admin), json={"is_active": False})).status_code == 200
    assert (await c.get("/api/v1/auth/me", headers=H(bob))).status_code == 401
    res = await c.post("/api/v1/auth/login", json={"email": "bob@example.com", "password": PASSWORD})
    assert res.status_code == 403


# =========================================================================== OTP

async def _start_otp(env):
    c = env["client"]
    res = await c.post("/api/v1/auth/login", json={"email": "admin@example.com", "password": PASSWORD})
    assert res.status_code == 200, res.text
    otp = [m for m in env["outbox"] if m["kind"] == "otp"][-1]["otp"]
    return res.json()["otp_session_id"], otp


def _wrong(otp):
    return f"{(int(otp) + 1) % 1_000_000:06d}"


async def test_otp_cannot_be_reused(env):
    c = env["client"]
    sid, otp = await _start_otp(env)
    assert (await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": otp})).status_code == 200
    c.cookies.clear()
    assert (await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": otp})).status_code == 400


async def test_concurrent_otp_verification_issues_exactly_one_session(env):
    c = env["client"]
    sid, otp = await _start_otp(env)
    results = await asyncio.gather(*[
        c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": otp}) for _ in range(6)
    ])
    assert sorted(r.status_code for r in results) == [200] + [400] * 5


async def test_otp_attempt_cap_burns_the_challenge(env):
    c = env["client"]
    sid, otp = await _start_otp(env)
    for _ in range(5):
        assert (await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": _wrong(otp)})).status_code == 400
    assert (await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": otp})).status_code == 400


async def test_expired_otp_is_rejected(env):
    c = env["client"]
    sid, otp = await _start_otp(env)
    await sql(env, "UPDATE admin_login_otps SET expires_at = now() - interval '1 second' WHERE id = :i", i=uuid.UUID(sid))
    assert (await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": otp})).status_code == 400


async def test_otp_resend_is_capped_and_does_not_reset_attempts(env):
    c = env["client"]
    sid, otp = await _start_otp(env)
    for _ in range(2):
        await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": _wrong(otp)})
    for _ in range(3):
        await sql(env, "UPDATE admin_login_otps SET resend_available_at = now() - interval '1 second' WHERE id = :i", i=uuid.UUID(sid))
        assert (await c.post("/api/v1/auth/admin/resend-otp", json={"otp_session_id": sid})).status_code == 200
    await sql(env, "UPDATE admin_login_otps SET resend_available_at = now() - interval '1 second' WHERE id = :i", i=uuid.UUID(sid))
    assert (await c.post("/api/v1/auth/admin/resend-otp", json={"otp_session_id": sid})).status_code == 429
    attempts = await sql(env, "SELECT attempts FROM admin_login_otps WHERE id = :i", i=uuid.UUID(sid))
    assert attempts == 2
    old_otp = otp
    new_otp = [m for m in env["outbox"] if m["kind"] == "otp"][-1]["otp"]
    if new_otp != old_otp:
        assert (await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": old_otp})).status_code == 400
    assert (await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": new_otp})).status_code == 200


async def test_otp_resend_cooldown(env, monkeypatch):
    monkeypatch.setattr(env["settings"], "admin_otp_resend_cooldown_seconds", 60)
    sid, _ = await _start_otp(env)
    assert (await env["client"].post("/api/v1/auth/admin/resend-otp", json={"otp_session_id": sid})).status_code == 429


async def test_otp_brute_force_across_sessions_is_rate_limited(env):
    c = env["client"]
    codes = []
    for _ in range(3):
        sid, otp = await _start_otp(env)
        for _ in range(5):
            codes.append((await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid, "otp": _wrong(otp)})).status_code)
    assert 429 in codes  # per-account budget (10 / 15 min) ends guessing across fresh challenges
    # And the number of OTP challenges per hour is capped.
    statuses = [(await c.post("/api/v1/auth/login", json={"email": "admin@example.com", "password": PASSWORD})).status_code for _ in range(4)]
    assert 429 in statuses


async def test_new_otp_challenge_supersedes_previous(env):
    c = env["client"]
    sid1, otp1 = await _start_otp(env)
    await _start_otp(env)
    assert (await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": sid1, "otp": otp1})).status_code == 400


# =========================================================================== Google

def _fake_google(monkeypatch, env, **claims):
    base = {"aud": "client-123", "azp": "client-123", "iss": "https://accounts.google.com", "exp": int(time.time()) + 300,
            "email_verified": True, "name": "G User"}
    base.update(claims)
    monkeypatch.setattr(env["settings"], "google_auth_enabled", True)
    monkeypatch.setattr(env["settings"], "google_client_id", "client-123")
    monkeypatch.setattr(env["settings"], "google_allowed_email_domain", "")
    monkeypatch.setattr(env["auth"], "_verify_google_credential", lambda credential: dict(base))


async def test_google_admin_login_cannot_bypass_mfa(env, monkeypatch):
    c = env["client"]
    _fake_google(monkeypatch, env, email="admin@example.com", sub="google-admin-sub")
    monkeypatch.setattr(env["settings"], "google_admin_login_enabled", False)
    res = await c.post("/api/v1/auth/google", json={"credential": "x"})
    assert res.status_code == 403 and "aax_session" not in res.cookies

    monkeypatch.setattr(env["settings"], "google_admin_login_enabled", True)
    res = await c.post("/api/v1/auth/google", json={"credential": "x", "remember_me": True})
    assert res.status_code == 200 and res.json()["requires_otp"] is True and "aax_session" not in res.cookies
    otp = [m for m in env["outbox"] if m["kind"] == "otp"][-1]["otp"]
    res = await c.post("/api/v1/auth/admin/verify-otp", json={"otp_session_id": res.json()["otp_session_id"], "otp": otp})
    assert res.status_code == 200
    session_cookie = next(v for v in res.headers.get_list("set-cookie") if v.startswith("aax_session="))
    assert "Max-Age" not in session_cookie  # admin sessions are never remembered


async def test_google_cannot_link_to_an_admin_without_existing_link(env, monkeypatch):
    _fake_google(monkeypatch, env, email="admin2@example.com", sub="attacker-sub")
    monkeypatch.setattr(env["settings"], "google_admin_login_enabled", True)
    res = await env["client"].post("/api/v1/auth/google", json={"credential": "x"})
    assert res.status_code == 403


async def test_google_signup_is_not_remembered_and_is_a_normal_user(env, monkeypatch):
    _fake_google(monkeypatch, env, email="fresh@example.com", sub="fresh-sub")
    res = await env["client"].post("/api/v1/auth/google", json={"credential": "x", "remember_me": True})
    assert res.status_code == 200 and res.json()["user"]["role"] == "user" and res.json()["remember_me"] is False
    session_cookie = next(v for v in res.headers.get_list("set-cookie") if v.startswith("aax_session="))
    assert "Max-Age" not in session_cookie


async def test_google_takeover_of_unverified_password_account_discards_the_password(env, monkeypatch):
    c, ids = env["client"], env["ids"]
    squatter = await env["token"]("unverified")
    _fake_google(monkeypatch, env, email="unverified@example.com", sub="real-owner-sub")
    res = await c.post("/api/v1/auth/google", json={"credential": "x"})
    assert res.status_code == 200
    assert await sql(env, "SELECT password_hash FROM users WHERE id = :i", i=ids["unverified"]) is None
    c.cookies.clear()
    assert (await c.get("/api/v1/auth/me", headers=H(squatter))).status_code == 401
    assert (await c.post("/api/v1/auth/login", json={"email": "unverified@example.com", "password": PASSWORD})).status_code == 401


async def test_google_rejects_a_different_google_account_for_linked_email(env, monkeypatch):
    await sql(env, "UPDATE users SET google_sub = 'alice-sub' WHERE email = 'alice@example.com'")
    _fake_google(monkeypatch, env, email="alice@example.com", sub="someone-else")
    assert (await env["client"].post("/api/v1/auth/google", json={"credential": "x"})).status_code == 409


# =========================================================================== password reset

async def _request_reset(env, email="alice@example.com"):
    res = await env["client"].post("/api/v1/auth/forgot-password", json={"email": email})
    assert res.status_code == 200 and "dev_reset_link" not in res.json()
    return [m for m in env["outbox"] if m["kind"] == "reset"][-1]["token"]


async def test_reset_token_is_single_use_and_revokes_sessions(env):
    c = env["client"]
    before = await env["token"]("alice")
    token = await _request_reset(env)
    weak = await c.post("/api/v1/auth/reset-password", json={"token": token, "new_password": "short"})
    assert weak.status_code == 400  # weak password does not burn the link
    res = await c.post("/api/v1/auth/reset-password", json={"token": token, "new_password": "Another-pass-77"})
    assert res.status_code == 200
    assert (await c.post("/api/v1/auth/reset-password", json={"token": token, "new_password": "Third-pass-88"})).status_code == 400
    assert (await c.get("/api/v1/auth/me", headers=H(before))).status_code == 401
    assert (await c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})).status_code == 401
    assert (await c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": "Another-pass-77"})).status_code == 200


async def test_concurrent_reset_consumes_token_once(env):
    token = await _request_reset(env)
    results = await asyncio.gather(*[
        env["client"].post("/api/v1/auth/reset-password", json={"token": token, "new_password": f"Parallel-pass-{i}9"})
        for i in range(5)
    ])
    assert sorted(r.status_code for r in results) == [200] + [400] * 4


async def test_expired_and_superseded_reset_tokens_are_rejected(env):
    c = env["client"]
    first = await _request_reset(env)
    second = await _request_reset(env)
    assert (await c.post("/api/v1/auth/reset-password", json={"token": first, "new_password": "Another-pass-77"})).status_code == 400
    await sql(env, "UPDATE password_reset_tokens SET expires_at = now() - interval '1 second'")
    assert (await c.post("/api/v1/auth/reset-password", json={"token": second, "new_password": "Another-pass-77"})).status_code == 400


async def test_reset_requests_are_rate_limited_per_account_and_ip(env):
    c = env["client"]
    for _ in range(5):
        assert (await c.post("/api/v1/auth/forgot-password", json={"email": "bob@example.com"})).status_code == 200
    assert await sql(env, "SELECT count(*) FROM password_reset_tokens") == 3  # per-account cap
    statuses = [(await c.post("/api/v1/auth/forgot-password", json={"email": f"x{i}@example.com"})).status_code for i in range(6)]
    assert statuses[-1] == 429  # per-IP cap (10 / hour)
    guesses = [(await c.post("/api/v1/auth/reset-password", json={"token": f"guess-{i}", "new_password": "Another-pass-77"})).status_code
               for i in range(21)]
    assert guesses[-1] == 429


async def test_reset_for_unknown_email_is_indistinguishable(env):
    res = await env["client"].post("/api/v1/auth/forgot-password", json={"email": "nobody@example.com"})
    assert res.status_code == 200 and res.json() == {"message": env["auth"].RESET_GENERIC_MESSAGE}


async def test_change_password_revokes_other_sessions_and_keeps_current(env):
    c = env["client"]
    other_device = await env["token"]("alice")
    res = await c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})
    csrf = res.json()["csrf_token"]
    weak = await c.post("/api/v1/profile/change-password", headers={"X-CSRF-Token": csrf},
                        json={"current_password": PASSWORD, "new_password": "aaaaaaaa"})
    assert weak.status_code in (400, 422)
    res = await c.post("/api/v1/profile/change-password", headers={"X-CSRF-Token": csrf},
                       json={"current_password": PASSWORD, "new_password": "Changed-pass-55"})
    assert res.status_code == 200, res.text
    assert (await c.get("/api/v1/auth/me")).status_code == 200  # this browser got a fresh session
    c.cookies.clear()
    assert (await c.get("/api/v1/auth/me", headers=H(other_device))).status_code == 401

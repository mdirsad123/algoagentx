"""Authentication & session hardening: tests that need no database.

Database-backed flows (login, OTP, reset, promotion, revocation) are in
test_auth_security_pg.py.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from jose import jwt

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT.parent / "AlgoAgentXApp"


# =========================================================================== passwords

@pytest.mark.parametrize("password", ["short1", "allletters", "12345678", "Password123"[:7], "a" * 73 + "1", " padded123", "password123"])
def test_weak_or_invalid_passwords_are_rejected(password):
    from app.core.passwords import validate_new_password

    with pytest.raises(HTTPException) as exc:
        validate_new_password(password)
    assert exc.value.status_code == 400


def test_password_containing_email_name_is_rejected():
    from app.core.passwords import validate_new_password

    with pytest.raises(HTTPException):
        validate_new_password("johnsmith2024", email="johnsmith@example.com")
    assert validate_new_password("Tr4ding-Desk", email="johnsmith@example.com") == "Tr4ding-Desk"


def test_password_hashing_uses_bcrypt_cost_12_and_verifies():
    from app.core.passwords import BCRYPT_ROUNDS, hash_password, needs_rehash, verify_password

    hashed = hash_password("Valid-pass-1")
    assert hashed.startswith("$2") and hashed.split("$")[2] == str(BCRYPT_ROUNDS)
    assert verify_password("Valid-pass-1", hashed)
    assert not verify_password("Valid-pass-2", hashed)
    assert not verify_password("", hashed) and not verify_password("x", None) and not verify_password("x", "garbage")
    assert not needs_rehash(hashed)
    import bcrypt

    assert needs_rehash(bcrypt.hashpw(b"x", bcrypt.gensalt(rounds=4)).decode())


def test_every_password_setter_uses_the_shared_policy():
    """No endpoint may hash a password with its own rules."""
    for rel in ("app/api/v1/auth.py", "app/api/v1/admin.py", "app/api/v1/profile_settings.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert "bcrypt.hashpw" not in source, rel
        assert "validate_new_password" in source, rel


# =========================================================================== session tokens

def _issue(**kw):
    from app.core.security import issue_session_token

    base = dict(user_id="0b9d6c1e-0000-4000-8000-000000000001", email="a@example.com", role="user", session_version=3)
    base.update(kw)
    return issue_session_token(**base)


def test_session_token_round_trip_and_claims():
    from app.core.security import get_user_from_token

    issued = _issue()
    claims = get_user_from_token(issued.token)
    assert claims["user_id"].endswith("0001") and claims["session_version"] == 3
    assert claims["role"] == "user" and claims["adm"] is False and claims["mfa"] is False


def test_admin_privilege_claim_requires_mfa():
    from app.core.security import get_user_from_token

    no_mfa = get_user_from_token(_issue(role="admin", mfa_verified=False).token)
    assert no_mfa["adm"] is False and no_mfa["role"] == "user"
    with_mfa = get_user_from_token(_issue(role="admin", mfa_verified=True).token)
    assert with_mfa["adm"] is True and with_mfa["mfa"] is True and with_mfa["mfa_at"]


def test_admin_sessions_are_short_and_never_remembered():
    issued = _issue(role="admin", mfa_verified=True, remember_me=True)
    assert issued.persistent is False
    assert issued.expires_at - datetime.now(timezone.utc) <= timedelta(hours=8, minutes=1)
    user = _issue(remember_me=True)
    assert user.persistent is True


def test_reissued_session_keeps_original_mfa_time():
    from app.core.security import get_user_from_token

    old = int(time.time()) - 3600
    claims = get_user_from_token(_issue(role="admin", mfa_verified=True, mfa_at=old).token)
    assert claims["mfa_at"] == old


def test_forged_tampered_and_legacy_tokens_are_rejected():
    from app.core.config import settings
    from app.core.security import get_user_from_token

    exp = datetime.now(timezone.utc) + timedelta(minutes=5)
    # Wrong key.
    forged = jwt.encode({"sub": "x", "role": "admin", "adm": True, "mfa": True, "exp": exp}, "not-the-secret", algorithm="HS256")
    assert get_user_from_token(forged) is None
    # Legacy format (pre-hardening): correctly signed but no session claims.
    legacy = jwt.encode({"sub": "x", "email": "a@b.c", "role": "admin", "exp": exp}, settings.jwt_secret_key, algorithm="HS256")
    assert get_user_from_token(legacy) is None
    # alg=none.
    header = jwt.get_unverified_header(_issue().token)
    assert header["alg"] == "HS256"
    unsigned = _issue().token.rsplit(".", 1)[0] + "."
    assert get_user_from_token(unsigned) is None
    # Payload modified after signing (privilege flip).
    import base64
    import json

    head, body, sig = _issue().token.split(".")
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    payload.update(adm=True, mfa=True, role="admin")
    tampered_body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    assert get_user_from_token(f"{head}.{tampered_body}.{sig}") is None
    # Expired.
    expired = _issue(now=datetime.now(timezone.utc) - timedelta(days=40))
    assert get_user_from_token(expired.token) is None


def test_csrf_double_submit_is_bound_to_the_session():
    from starlette.requests import Request

    from app.core.security import CSRF_COOKIE_NAME, csrf_valid, get_user_from_token

    issued = _issue()
    claims = get_user_from_token(issued.token)

    def request(header, cookie):
        headers = []
        if header is not None:
            headers.append((b"x-csrf-token", header.encode()))
        if cookie is not None:
            headers.append((b"cookie", f"{CSRF_COOKIE_NAME}={cookie}".encode()))
        return Request({"type": "http", "method": "POST", "headers": headers, "path": "/", "query_string": b""})

    assert csrf_valid(request(issued.csrf_token, issued.csrf_token), claims)
    assert not csrf_valid(request(None, issued.csrf_token), claims)
    assert not csrf_valid(request(issued.csrf_token, None), claims)
    assert not csrf_valid(request("other", "other"), claims)  # attacker-planted matching pair
    assert not csrf_valid(request(issued.csrf_token, "different"), claims)


def test_session_cookie_is_httponly_and_csrf_cookie_is_not():
    from starlette.responses import Response

    from app.core.security import set_session_cookies

    response = Response()
    set_session_cookies(response, _issue())
    cookies = [v.decode() for k, v in response.raw_headers if k == b"set-cookie"]
    session = next(c for c in cookies if c.startswith("aax_session="))
    csrf = next(c for c in cookies if c.startswith("aax_csrf="))
    assert "HttpOnly" in session and "SameSite=lax" in session and "Path=/" in session
    assert "HttpOnly" not in csrf
    assert "Max-Age" not in session  # not remembered: browser-session cookie


def test_cookie_secure_flag_in_production(monkeypatch):
    from app.core import security
    from app.core.config import settings

    monkeypatch.setattr(settings, "auth_cookie_secure", None)
    monkeypatch.setattr(settings, "env", "production")
    assert security.cookie_secure() is True
    monkeypatch.setattr(settings, "env", "staging")
    monkeypatch.setattr(settings, "frontend_url", "https://app.example.com")
    assert security.cookie_secure() is True


# =========================================================================== configuration & secrets

def test_no_hardcoded_jwt_secret_and_compromised_values_detected():
    from app.core.config import MIN_JWT_SECRET_LENGTH, Settings, secret_is_compromised

    source = (ROOT / "app/core/config.py").read_text(encoding="utf-8")
    assert 'jwt_secret_key: str = ""' in source
    fresh = Settings(_env_file=None, jwt_secret_key="")
    assert fresh.jwt_secret_ephemeral is True and len(fresh.jwt_secret_key) >= MIN_JWT_SECRET_LENGTH
    assert Settings(_env_file=None, jwt_secret_key="").jwt_secret_key != fresh.jwt_secret_key
    assert not secret_is_compromised(fresh.jwt_secret_key)
    import hashlib

    from app.core import config

    assert all(len(d) == 64 for d in config._COMPROMISED_SECRET_SHA256)
    assert hashlib.sha256(b"x").hexdigest() not in config._COMPROMISED_SECRET_SHA256


@pytest.mark.parametrize("overrides", [
    {"jwt_secret_key": ""},
    {"jwt_secret_key": "too-short"},
    {"web_origin": "*"},
    {"web_origin": "http://app.example.com", "frontend_url": "http://app.example.com"},
])
def test_production_refuses_unsafe_auth_configuration(overrides):
    from app.core.config import Settings

    base = dict(
        _env_file=None, env="production", service_role="api", database_url="postgresql+asyncpg://u:p@db:5432/x",
        jwt_secret_key="k" * 48, razorpay_key_id="rzp", razorpay_key_secret="s", razorpay_webhook_secret="w",
        web_origin="https://app.example.com", frontend_url="https://app.example.com",
    )
    base.update(overrides)
    with pytest.raises(SystemExit):
        Settings(**base).validate_production_requirements()


def test_production_accepts_safe_configuration():
    from app.core.config import Settings

    Settings(
        _env_file=None, env="production", service_role="api", database_url="postgresql+asyncpg://u:p@db:5432/x",
        jwt_secret_key="k" * 48, razorpay_key_id="rzp", razorpay_key_secret="s", razorpay_webhook_secret="w",
        web_origin="https://app.example.com", frontend_url="https://app.example.com",
    ).validate_production_requirements()


def test_no_secrets_tracked_in_git():
    import shutil
    import subprocess
    import sys

    if not shutil.which("git"):
        pytest.skip("git not available")
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        from check_repo_secrets import find_problems
    finally:
        sys.path.pop(0)
    try:
        problems = find_problems()
    except subprocess.CalledProcessError:
        pytest.skip("not a git checkout")
    assert problems == []


def test_archives_and_env_files_are_ignored_by_git_and_docker():
    root = ROOT.parent
    gitignore = (root / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("*.zip", ".env", ".env.*", "*.pem", "*.key"):
        assert pattern in gitignore.splitlines(), pattern
    for project in ("AlgoAgentXAPI", "AlgoAgentXApp"):
        dockerignore = (root / project / ".dockerignore").read_text(encoding="utf-8").splitlines()
        assert ".env" in dockerignore and "*.zip" in dockerignore, project


def test_secrets_are_not_logged_by_auth_flows():
    source = (ROOT / "app/api/v1/auth.py").read_text(encoding="utf-8")
    # One-time secrets reach logs only behind the explicit development-only switch.
    assert source.count("[AUTH DEV]") == 1 and "_dev_secret_delivery_enabled()" in source
    assert "reset_link)" not in source.replace("send_password_reset_link_email(email, reset_link", "")
    email_source = (ROOT / "app/services/email_service.py").read_text(encoding="utf-8")
    assert "last2" not in email_source and "last2" not in source


def test_dev_secret_delivery_is_off_outside_local_development(monkeypatch):
    from app.api.v1 import auth
    from app.core.config import settings

    monkeypatch.setenv("AUTH_DEV_EXPOSE_SECRETS", "true")
    for env in ("staging", "production"):
        monkeypatch.setattr(settings, "env", env)
        assert auth._dev_secret_delivery_enabled() is False
    monkeypatch.setattr(settings, "env", "development")
    assert auth._dev_secret_delivery_enabled() is True
    monkeypatch.delenv("AUTH_DEV_EXPOSE_SECRETS")
    assert auth._dev_secret_delivery_enabled() is False


# =========================================================================== CORS & headers

@pytest.mark.parametrize("env", ["production", "staging"])
def test_cors_is_strict_outside_development(monkeypatch, env):
    import app.main as main
    from app.core.config import settings

    monkeypatch.setattr(settings, "env", env)
    monkeypatch.setattr(settings, "web_origin", "https://app.example.com,*,http://localhost:3000")
    options = main.build_cors_options()
    assert options["allow_origins"] == ["https://app.example.com"]
    assert options["allow_origin_regex"] is None
    assert "*" not in options["allow_methods"] and "*" not in options["allow_headers"]
    assert "X-CSRF-Token" in options["allow_headers"]


def test_cors_local_origins_opt_in_is_staging_only(monkeypatch):
    import app.main as main
    from app.core.config import settings

    monkeypatch.setattr(settings, "web_origin", "http://localhost:3000,*")
    monkeypatch.setattr(settings, "cors_allow_local_origins", True, raising=False)
    monkeypatch.setattr(settings, "env", "staging")
    assert main.build_cors_options()["allow_origins"] == ["http://localhost:3000"]
    monkeypatch.setattr(settings, "env", "production")
    assert main.build_cors_options()["allow_origins"] == []


@pytest.mark.asyncio
async def test_api_responses_are_no_store_with_security_headers():
    import httpx

    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get("/api/v1/auth/me")
        assert res.status_code == 401
        assert "no-store" in res.headers["cache-control"]
        assert res.headers["x-frame-options"] == "DENY"
        assert res.headers["x-content-type-options"] == "nosniff"
        assert "frame-ancestors 'none'" in res.headers["content-security-policy"]
        res = await client.post("/api/v1/auth/forgot-password", json={"email": "not-an-email"})
        assert "no-store" in res.headers["cache-control"]


@pytest.mark.asyncio
async def test_cors_preflight_rejects_unknown_origin():
    import httpx

    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.options(
            "/api/v1/auth/login",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
        )
        assert res.headers.get("access-control-allow-origin") != "https://evil.example"


# =========================================================================== admin route coverage

def _dependency_calls(dependant):
    for dep in dependant.dependencies:
        yield dep.call
        yield from _dependency_calls(dep)


def test_every_admin_route_requires_an_mfa_admin_session():
    """Static guarantee: each /api/v1/admin route depends on get_admin_user."""
    from fastapi.routing import APIRoute

    from app.core.dependencies import get_admin_user
    from app.main import app

    admin_routes = [r for r in app.routes if isinstance(r, APIRoute) and r.path.startswith("/api/v1/admin")]
    assert len(admin_routes) > 50
    missing = [f"{sorted(r.methods)} {r.path}" for r in admin_routes if get_admin_user not in set(_dependency_calls(r.dependant))]
    assert missing == []


def test_privilege_changes_require_recent_mfa():
    from fastapi.routing import APIRoute

    from app.core.dependencies import get_recently_verified_admin
    from app.main import app

    role_route = next(r for r in app.routes if isinstance(r, APIRoute) and r.path == "/api/v1/admin/users/{user_id}/role")
    assert get_recently_verified_admin in set(_dependency_calls(role_route.dependant))
    source = (ROOT / "app/api/v1/admin.py").read_text(encoding="utf-8")
    assert source.count("ensure_recent_admin_mfa(current_user)") >= 2  # create-admin and role/email edits


def test_recent_mfa_window_is_enforced():
    from app.core.dependencies import ensure_recent_admin_mfa

    ensure_recent_admin_mfa({"mfa": True, "mfa_at": time.time() - 60})
    for stale in ({"mfa": True, "mfa_at": time.time() - 3600}, {"mfa": False, "mfa_at": time.time()}, {"mfa": True}):
        with pytest.raises(HTTPException) as exc:
            ensure_recent_admin_mfa(stale)
        assert exc.value.status_code == 403 and exc.value.detail["code"] == "ADMIN_REAUTH_REQUIRED"


# =========================================================================== Google claims

def _google_claims(**overrides):
    from app.core.config import settings

    claims = {
        "aud": settings.google_client_id or "client-123",
        "azp": settings.google_client_id or "client-123",
        "iss": "https://accounts.google.com",
        "exp": int(time.time()) + 300,
        "email": "Person@Example.com",
        "email_verified": True,
        "sub": "1234567890",
    }
    claims.update(overrides)
    return claims


@pytest.mark.parametrize("overrides,status", [
    ({"aud": "someone-else"}, 401),
    ({"azp": "someone-else"}, 401),
    ({"iss": "https://evil.example"}, 401),
    ({"exp": int(time.time()) - 10}, 401),
    ({"email_verified": False}, 401),
    ({"email_verified": "false"}, 401),
    ({"email": ""}, 401),
    ({"sub": ""}, 401),
])
def test_google_claims_are_strictly_validated(monkeypatch, overrides, status):
    from app.api.v1 import auth
    from app.core.config import settings

    monkeypatch.setattr(settings, "google_client_id", "client-123")
    monkeypatch.setattr(settings, "google_allowed_email_domain", "")
    with pytest.raises(HTTPException) as exc:
        auth._validate_google_claims(_google_claims(**overrides))
    assert exc.value.status_code == status


def test_google_claims_accept_valid_token_and_domain_restriction(monkeypatch):
    from app.api.v1 import auth
    from app.core.config import settings

    monkeypatch.setattr(settings, "google_client_id", "client-123")
    monkeypatch.setattr(settings, "google_allowed_email_domain", "")
    assert auth._validate_google_claims(_google_claims()) == ("person@example.com", "1234567890")
    monkeypatch.setattr(settings, "google_allowed_email_domain", "corp.example")
    with pytest.raises(HTTPException) as exc:
        auth._validate_google_claims(_google_claims())
    assert exc.value.status_code == 403


# =========================================================================== rate limiter

@pytest.mark.asyncio
async def test_rate_limit_blocks_after_budget_and_clears():
    from app.core import rate_limit

    rate_limit.reset_local_limits()
    limit = rate_limit.Limit("unit", 3, 60)
    for _ in range(3):
        await rate_limit.enforce(limit, "acct@example.com")
    with pytest.raises(HTTPException) as exc:
        await rate_limit.enforce(limit, "ACCT@example.com ")  # normalised identifier
    assert exc.value.status_code == 429 and exc.value.headers["Retry-After"] == "60"
    await rate_limit.clear(limit, "acct@example.com")
    await rate_limit.enforce(limit, "acct@example.com")
    rate_limit.reset_local_limits()


def test_client_ip_ignores_spoofed_forwarded_for(monkeypatch):
    from starlette.requests import Request

    from app.api.v1 import auth
    from app.core.config import settings

    monkeypatch.setattr(settings, "auth_trusted_proxy_hops", 1)
    req = Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "client": ("10.0.0.2", 1),
                   "headers": [(b"x-forwarded-for", b"1.2.3.4, 203.0.113.9")]})
    assert auth._client_ip(req) == "203.0.113.9"  # the hop our proxy appended, not the client's claim


# =========================================================================== frontend (static)

def _web(rel: str) -> str:
    path = WEB / rel
    if not path.exists():
        pytest.skip("frontend checkout not present")
    return path.read_text(encoding="utf-8")


def test_frontend_never_stores_session_tokens_in_script_readable_storage():
    for rel in ("lib/auth/session.ts", "lib/auth-session.ts", "lib/axios.ts", "components/guards/AuthGate.tsx",
                "contexts/user-context.tsx", "app/auth/login/page.tsx", "app/auth/admin-login/page.tsx",
                "components/auth/GoogleAuthButton.tsx", "middleware.ts"):
        source = _web(rel)
        assert "localStorage.setItem('access_token'" not in source and 'localStorage.setItem("access_token"' not in source, rel
        assert "setCookie('accessToken'" not in source, rel
        assert "Authorization'] = `Bearer" not in source, rel


def test_frontend_signup_does_not_force_remember_me():
    assert "rememberMe={true}" not in _web("app/auth/signup/page.tsx")


def test_frontend_middleware_does_not_trust_role_cookie():
    source = _web("middleware.ts")
    assert "loggedinuserrole" not in source and "aax_session" in source


def test_frontend_sends_security_headers():
    source = _web("next.config.mjs")
    for header in ("Content-Security-Policy", "Strict-Transport-Security", "X-Frame-Options", "X-Content-Type-Options",
                   "Referrer-Policy", "Permissions-Policy", "frame-ancestors 'none'"):
        assert header in source, header

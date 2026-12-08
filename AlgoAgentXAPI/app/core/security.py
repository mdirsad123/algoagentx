"""Session tokens, session cookies and CSRF protection.

A session is a signed JWT carried in an HttpOnly cookie (``aax_session``) for the
browser, or in an ``Authorization: Bearer`` header for API clients and tests. The
token is never handed to page JavaScript.

Claims that matter for authorization:
  sv       users.session_version at issue time. Bumping the column (password reset or
           change, role change, deactivation, "log out everywhere") revokes every
           session at once; the server compares it on every request.
  mfa      True only when the session was completed with a second factor (admin OTP).
  adm      True only for an admin session that passed MFA. A token without it never
           receives admin privileges, even if the account is later promoted.
  mfa_at   When the second factor was completed (step-up checks for sensitive actions).
  csrf     SHA-256 of the CSRF token bound to this session (signed double submit).
  jti      Unique id so a single session can be revoked at logout.

The database remains the source of truth for the role, active state and session
version (see app.core.dependencies.get_current_user). Claims only ever narrow access.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import Request, Response
from jose import JWTError, jwt

from .config import settings

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "aax_session"
CSRF_COOKIE_NAME = "aax_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
TOKEN_TYPE = "session"
TOKEN_ISSUER = "algoagentx-api"
TOKEN_AUDIENCE = "algoagentx"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_ALLOWED_ALGORITHMS = {"HS256", "HS384", "HS512"}


def _algorithm() -> str:
    algorithm = str(settings.jwt_algorithm or "HS256").upper()
    if algorithm not in _ALLOWED_ALGORITHMS:
        raise RuntimeError("JWT_ALGORITHM must be one of HS256, HS384, HS512")
    return algorithm


def csrf_digest(csrf_token: str) -> str:
    return hashlib.sha256(str(csrf_token or "").encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IssuedSession:
    token: str
    csrf_token: str
    expires_at: datetime
    persistent: bool
    jti: str


def session_lifetime(*, is_admin_session: bool, remember_me: bool) -> timedelta:
    if is_admin_session:
        # Admin sessions are short and never "remembered".
        return timedelta(minutes=int(getattr(settings, "admin_session_expire_minutes", 480) or 480))
    if remember_me:
        return timedelta(days=int(getattr(settings, "remember_me_expire_days", 30) or 30))
    return timedelta(minutes=int(getattr(settings, "access_token_expire_minutes", 1440) or 1440))


def issue_session_token(
    *,
    user_id: str,
    email: str,
    role: str,
    session_version: int,
    mfa_verified: bool = False,
    remember_me: bool = False,
    now: Optional[datetime] = None,
    mfa_at: Optional[int] = None,
) -> IssuedSession:
    """Sign a session. ``mfa_at`` carries over the original MFA time when a session is
    re-issued (e.g. after a password change) so re-issuing never refreshes step-up age."""
    now = now or datetime.now(timezone.utc)
    is_admin_session = str(role or "").lower() == "admin" and bool(mfa_verified)
    persistent = bool(remember_me) and not is_admin_session
    expires_at = now + session_lifetime(is_admin_session=is_admin_session, remember_me=persistent)
    csrf_token = secrets.token_urlsafe(32)
    jti = uuid.uuid4().hex
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "email": email,
        "role": "admin" if is_admin_session else "user",
        "sv": int(session_version or 0),
        "mfa": bool(mfa_verified),
        "adm": is_admin_session,
        "iat": int(now.timestamp()),
        "auth_time": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": jti,
        "typ": TOKEN_TYPE,
        "iss": TOKEN_ISSUER,
        "aud": TOKEN_AUDIENCE,
        "csrf": csrf_digest(csrf_token),
    }
    if mfa_verified:
        payload["mfa_at"] = int(mfa_at) if mfa_at else int(now.timestamp())
    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=_algorithm())
    return IssuedSession(token=token, csrf_token=csrf_token, expires_at=expires_at, persistent=persistent, jti=jti)


def verify_token(token: str) -> Optional[dict]:
    """Return the payload of a valid session token, or None (bad signature, expired,
    legacy token without the session claims, wrong issuer/audience/type)."""
    if not token or not isinstance(token, str):
        return None
    try:
        header = jwt.get_unverified_header(token)
        if str(header.get("alg", "")).upper() != _algorithm():
            return None
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[_algorithm()],
            audience=TOKEN_AUDIENCE,
            issuer=TOKEN_ISSUER,
            options={"require_exp": True, "require_iat": True, "require_sub": True, "require_jti": True},
        )
    except (JWTError, Exception):
        return None
    if payload.get("typ") != TOKEN_TYPE:
        return None
    if not isinstance(payload.get("sv"), int) or not payload.get("csrf"):
        return None
    return payload


def get_user_from_token(token: str) -> Optional[dict]:
    """Identity and session claims from a valid token (role here is a claim, not authority)."""
    payload = verify_token(token)
    if not payload:
        return None
    return {
        "user_id": payload.get("sub"),
        "email": payload.get("email"),
        "role": "admin" if payload.get("adm") is True else "user",
        "session_version": int(payload.get("sv")),
        "mfa": payload.get("mfa") is True,
        "adm": payload.get("adm") is True,
        "mfa_at": payload.get("mfa_at"),
        "jti": payload.get("jti"),
        "exp": payload.get("exp"),
        "csrf": payload.get("csrf"),
    }


# --------------------------------------------------------------------------- cookies

def cookie_secure() -> bool:
    override = getattr(settings, "auth_cookie_secure", None)
    if override is not None:
        return bool(override)
    if settings.is_production:
        return True
    # Staging/development: Secure whenever the site is served over HTTPS.
    return str(getattr(settings, "frontend_url", "") or "").lower().startswith("https://")


def _cookie_domain() -> Optional[str]:
    return (getattr(settings, "auth_cookie_domain", "") or "").strip() or None


def set_session_cookies(response: Response, issued: IssuedSession) -> None:
    max_age = None
    expires = None
    if issued.persistent:
        max_age = max(1, int((issued.expires_at - datetime.now(timezone.utc)).total_seconds()))
        expires = issued.expires_at
    common = dict(path="/", domain=_cookie_domain(), secure=cookie_secure(), samesite="lax")
    response.set_cookie(SESSION_COOKIE_NAME, issued.token, max_age=max_age, expires=expires, httponly=True, **common)
    # Readable by the page so it can echo it in the X-CSRF-Token header (double submit).
    response.set_cookie(CSRF_COOKIE_NAME, issued.csrf_token, max_age=max_age, expires=expires, httponly=False, **common)


def clear_session_cookies(response: Response) -> None:
    common = dict(path="/", domain=_cookie_domain(), secure=cookie_secure(), samesite="lax")
    response.delete_cookie(SESSION_COOKIE_NAME, httponly=True, **common)
    response.delete_cookie(CSRF_COOKIE_NAME, httponly=False, **common)


def extract_token(request: Request) -> tuple[Optional[str], str]:
    """Return (token, source) where source is 'bearer', 'cookie' or 'none'."""
    header = request.headers.get("authorization") or ""
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip(), "bearer"
    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie:
        return cookie, "cookie"
    return None, "none"


def csrf_valid(request: Request, claims: dict) -> bool:
    """Signed double-submit: header == cookie and both match the digest in the token."""
    header_value = request.headers.get(CSRF_HEADER_NAME) or ""
    cookie_value = request.cookies.get(CSRF_COOKIE_NAME) or ""
    if not header_value or not cookie_value:
        return False
    if not secrets.compare_digest(header_value, cookie_value):
        return False
    return secrets.compare_digest(csrf_digest(header_value), str(claims.get("csrf") or ""))


# --------------------------------------------------------------------------- per-session revocation (logout)

_REVOKED_LOCAL: dict[str, float] = {}
_REVOKED_LOCK = threading.Lock()


def _revocation_key(jti: str) -> str:
    return f"aax:revoked_jti:{jti}"


async def revoke_jti(jti: Optional[str], exp: Optional[int]) -> None:
    if not jti:
        return
    ttl = max(1, int((exp or 0) - time.time())) if exp else 86400
    with _REVOKED_LOCK:
        _REVOKED_LOCAL[jti] = time.time() + ttl
    try:
        from .redis_manager import redis_manager

        if redis_manager.is_available and redis_manager.client is not None:
            await redis_manager.client.set(_revocation_key(jti), "1", ex=ttl)
    except Exception as exc:  # pragma: no cover - depends on Redis outages
        logger.warning("[AUTH] Could not store session revocation in Redis: %s", type(exc).__name__)


async def is_jti_revoked(jti: Optional[str]) -> bool:
    if not jti:
        return True
    now = time.time()
    with _REVOKED_LOCK:
        local = _REVOKED_LOCAL.get(jti)
        if local and local > now:
            return True
        if len(_REVOKED_LOCAL) > 50_000:
            for key in [k for k, v in _REVOKED_LOCAL.items() if v <= now][:25_000]:
                _REVOKED_LOCAL.pop(key, None)
    try:
        from .redis_manager import redis_manager

        if redis_manager.is_available and redis_manager.client is not None:
            return bool(await redis_manager.client.exists(_revocation_key(jti)))
    except Exception:  # pragma: no cover
        return False
    return False

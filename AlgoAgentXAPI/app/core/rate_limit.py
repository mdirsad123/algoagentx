"""Fixed-window rate limits for authentication endpoints (per account and per IP).

Counters live in Redis when it is available (shared by every API process) and fall back
to a process-local store otherwise. The database-backed limits in the auth router (OTP
sessions and reset tokens per account) remain authoritative across processes either way.
Keys hash the identifier so emails and IPs are never written to Redis in clear text.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass

from fastapi import HTTPException, status

logger = logging.getLogger(__name__)

_LOCAL: dict[str, tuple[float, int]] = {}
_LOCK = threading.Lock()


@dataclass(frozen=True)
class Limit:
    name: str
    max_hits: int
    window_seconds: int


# Login: brute force per account and per source address.
LOGIN_PER_ACCOUNT = Limit("login_acct", 10, 15 * 60)
LOGIN_PER_IP = Limit("login_ip", 50, 15 * 60)
# Admin OTP verification guesses (each OTP session also has its own attempt cap).
OTP_VERIFY_PER_ACCOUNT = Limit("otp_verify_acct", 10, 15 * 60)
OTP_VERIFY_PER_IP = Limit("otp_verify_ip", 30, 15 * 60)
OTP_RESEND_PER_IP = Limit("otp_resend_ip", 10, 60 * 60)
# Password reset and email verification requests.
RESET_REQUEST_PER_IP = Limit("reset_req_ip", 10, 60 * 60)
RESET_CONFIRM_PER_IP = Limit("reset_confirm_ip", 20, 60 * 60)
VERIFY_REQUEST_PER_IP = Limit("verify_req_ip", 10, 60 * 60)
SIGNUP_PER_IP = Limit("signup_ip", 10, 60 * 60)


def _key(limit: Limit, identifier: str) -> str:
    digest = hashlib.sha256(str(identifier or "-").strip().lower().encode("utf-8")).hexdigest()[:32]
    return f"aax:rl:{limit.name}:{digest}"


def reset_local_limits() -> None:
    """Test helper: clear the process-local counters."""
    with _LOCK:
        _LOCAL.clear()


def _local_hit(key: str, window: int) -> int:
    now = time.monotonic()
    with _LOCK:
        expires, count = _LOCAL.get(key, (0.0, 0))
        if expires <= now:
            expires, count = now + window, 0
        count += 1
        _LOCAL[key] = (expires, count)
        if len(_LOCAL) > 50_000:
            for stale in [k for k, (exp, _) in _LOCAL.items() if exp <= now][:25_000]:
                _LOCAL.pop(stale, None)
        return count


async def _redis_client():
    try:
        from .redis_manager import redis_manager

        return redis_manager.client if redis_manager.is_available else None
    except Exception:
        return None


async def hit(limit: Limit, identifier: str | None) -> int:
    """Record one event and return the count in the current window."""
    if not identifier:
        return 0
    key = _key(limit, identifier)
    client = await _redis_client()
    if client is not None:
        try:
            count = await client.incr(key)
            if int(count) == 1:
                await client.expire(key, limit.window_seconds)
            return int(count)
        except Exception as exc:  # pragma: no cover - depends on Redis outages
            logger.warning("[AUTH] Redis rate limit unavailable, using local counter: %s", type(exc).__name__)
    return _local_hit(key, limit.window_seconds)


async def enforce(limit: Limit, identifier: str | None, *, detail: str = "Too many attempts. Please try again later.") -> None:
    """Count this request and raise 429 once the window's budget is exhausted."""
    if await hit(limit, identifier) > limit.max_hits:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail,
            headers={"Retry-After": str(limit.window_seconds)},
        )


async def clear(limit: Limit, identifier: str | None) -> None:
    if not identifier:
        return
    key = _key(limit, identifier)
    with _LOCK:
        _LOCAL.pop(key, None)
    client = await _redis_client()
    if client is not None:
        try:
            await client.delete(key)
        except Exception:  # pragma: no cover
            pass

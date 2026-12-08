"""Server-side account state for every authenticated request.

Every authenticated request re-reads the account from the database:
  - missing user          -> 401 (deleted account)
  - session_version moved -> 401 (session revoked: password reset/change, role change,
                                  deactivation, log out everywhere)
  - is_active false       -> 403 (deactivated account)
  - role comes from the database, never from the token

The per-process cache is OFF by default (AUTH_ACCOUNT_CACHE_TTL_SECONDS=0) so revocation
takes effect immediately in every API process: the check is a single primary-key lookup.
"""
from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ACCOUNT_CACHE_TTL_SECONDS = max(0.0, float(os.getenv("AUTH_ACCOUNT_CACHE_TTL_SECONDS", "0") or 0))
DEACTIVATED_DETAIL = "This account has been deactivated. Please contact support."


@dataclass(frozen=True)
class AccountState:
    exists: bool
    role: str
    is_active: bool
    session_version: int = 0
    email_verified: bool = False


_cache: dict[str, tuple[float, AccountState]] = {}
_MISSING = AccountState(exists=False, role="user", is_active=False)


def invalidate_account_cache(user_id=None) -> None:
    if user_id is None:
        _cache.clear()
    else:
        _cache.pop(str(user_id), None)


async def load_account_state(db: AsyncSession, user_id, *, use_cache: bool = True) -> AccountState:
    key = str(user_id or "")
    now = time.monotonic()
    if use_cache and ACCOUNT_CACHE_TTL_SECONDS > 0:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    try:
        uid = uuid.UUID(key)
    except (ValueError, AttributeError, TypeError):
        return _MISSING

    # to_jsonb(row) tolerates an older schema that lacks is_active (treated as active).
    sql = (
        "SELECT u.role, COALESCE((to_jsonb(u) ->> 'is_active')::boolean, true), "
        "COALESCE((to_jsonb(u) ->> 'session_version')::integer, 0), "
        "COALESCE((to_jsonb(u) ->> 'email_verified')::boolean, false) "
        "FROM users u WHERE u.id = :uid LIMIT 1"  # typed PK lookup: uses the primary-key index
    )
    row = (await db.execute(text(sql), {"uid": uid})).first()
    state = (
        AccountState(
            exists=True,
            role=str(row[0] or "user").lower(),
            is_active=bool(row[1]),
            session_version=int(row[2] or 0),
            email_verified=bool(row[3]),
        )
        if row is not None
        else _MISSING
    )
    if ACCOUNT_CACHE_TTL_SECONDS > 0:
        _cache[key] = (now + ACCOUNT_CACHE_TTL_SECONDS, state)
    return state


async def revoke_user_sessions(db: AsyncSession, user_id) -> None:
    """Invalidate every existing session of the user (caller commits the transaction)."""
    uid = uuid.UUID(str(user_id))
    await db.execute(
        text("UPDATE users SET session_version = COALESCE(session_version, 0) + 1 WHERE id = :uid"),
        {"uid": uid},
    )
    invalidate_account_cache(uid)

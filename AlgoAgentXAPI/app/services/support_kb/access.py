"""Permission checks for AS-4 admin areas.

Every route already requires an MFA-verified admin (``get_admin_user``). On top of that each area
has its own permission, granted per admin in AI settings (``Permissions``) or held by every
configuration manager (``ADMIN_AI_CONFIG_ADMINS``):

* manage_knowledge  - create/edit articles, upload documents, manage gap suggestions
* publish_knowledge - publish/unpublish/archive/verify articles (content becomes visible to AI)
* view_analytics    - support analytics
* view_performance  - per-admin performance (management)
* review_ai_quality - AI quality dashboard, feedback review queue
* view_usage        - AI usage/cost monitoring (AS-3)
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.users import User
from app.services.ai.admin_copilot.settings import load_config, permissions_for


async def admin_identity(db: AsyncSession, current_user: dict) -> dict[str, str]:
    """Identity with the email read from the database (not the token)."""
    try:
        email = (await db.execute(select(User.email).where(User.id == UUID(str(current_user["user_id"]))))).scalar()
    except Exception:
        await db.rollback()
        email = None
    return {"user_id": str(current_user["user_id"]), "email": email or ""}


async def admin_permissions(db: AsyncSession, current_user: dict) -> tuple[dict[str, str], dict[str, bool]]:
    admin = await admin_identity(db, current_user)
    return admin, permissions_for(admin, await load_config(db))


async def require_permission(db: AsyncSession, current_user: dict, *permissions: str) -> tuple[dict[str, str], dict[str, bool]]:
    """Allow when the admin holds ANY of ``permissions``; otherwise 403 without revealing data."""
    admin, perms = await admin_permissions(db, current_user)
    if not any(perms.get(p) for p in permissions):
        raise HTTPException(status_code=403, detail={"code": "ADMIN_PERMISSION_DENIED", "message": "You do not have permission for this area."})
    return admin, perms


async def admin_names(db: AsyncSession, ids: Any) -> dict[str, str]:
    uids = []
    for value in ids or []:
        try:
            uids.append(UUID(str(value)))
        except (TypeError, ValueError):
            continue
    if not uids:
        return {}
    rows = (await db.execute(select(User.id, User.fullname, User.email).where(User.id.in_(uids)))).all()
    return {str(uid).lower(): (fullname or email or "Admin") for uid, fullname, email in rows}

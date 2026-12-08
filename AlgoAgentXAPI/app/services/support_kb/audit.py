"""Append-only, hash-chained admin audit log (AS-4).

Each entry stores ``prev_hash`` and ``entry_hash = sha256(prev_hash + canonical entry)``. Editing,
reordering or deleting any row breaks the chain, which ``verify_chain`` reports. The application
never updates or deletes rows; on PostgreSQL a trigger (migration 20261224) rejects UPDATE/DELETE
too. Appends are serialised (transaction advisory lock on PostgreSQL, a process lock elsewhere)
so two writers cannot fork the chain.

``record_audit`` adds the entry to the caller's session: it commits atomically with the change it
describes. Details must be short, non-secret facts (ids, versions, statuses, field names).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.knowledge_base import AdminAuditLog

GENESIS_HASH = "0" * 64
_ADVISORY_KEY = 7_420_240_004  # arbitrary constant, unique to this log
_process_lock = asyncio.Lock()
_SECRET_KEYS = ("key", "secret", "password", "token", "credential")


def _canonical_time(value: datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f")


def _clean_details(details: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Keep details small and free of anything that looks like a secret."""
    out: dict[str, Any] = {}
    for key, value in (details or {}).items():
        name = str(key)[:60]
        if any(s in name.lower() for s in _SECRET_KEYS):
            continue
        if isinstance(value, (list, tuple)):
            value = [str(v)[:120] for v in list(value)[:30]]
        elif isinstance(value, (int, float, bool)) or value is None:
            pass
        else:
            value = str(value)[:300]
        out[name] = value
    return out


def compute_hash(prev_hash: str, actor_id: Optional[str], action: str, entity_type: str, entity_id: Optional[str],
                 details: dict[str, Any], created_at: datetime) -> str:
    payload = json.dumps(
        {
            "actor_id": actor_id,
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "details": details,
            "created_at": _canonical_time(created_at),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256((prev_hash + payload).encode("utf-8")).hexdigest()


def _is_postgres(db: AsyncSession) -> bool:
    try:
        return db.bind.dialect.name == "postgresql"
    except Exception:
        return False


async def record_audit(
    db: AsyncSession,
    *,
    actor_id: Any,
    action: str,
    entity_type: str,
    entity_id: Any = None,
    details: Optional[dict[str, Any]] = None,
) -> AdminAuditLog:
    """Add one chained entry to ``db`` (flushed, NOT committed: the caller commits with its change)."""
    clean = _clean_details(details)
    actor = str(actor_id) if actor_id else None
    entity = str(entity_id)[:64] if entity_id is not None else None
    if _is_postgres(db):
        await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _ADVISORY_KEY})
        return await _append(db, actor, action, entity_type, entity, clean)
    async with _process_lock:
        return await _append(db, actor, action, entity_type, entity, clean)


async def _append(db: AsyncSession, actor: Optional[str], action: str, entity_type: str, entity: Optional[str], details: dict[str, Any]) -> AdminAuditLog:
    prev = (await db.execute(select(AdminAuditLog.entry_hash).order_by(AdminAuditLog.id.desc()).limit(1))).scalar()
    prev_hash = prev or GENESIS_HASH
    created = datetime.now(timezone.utc)
    entry = AdminAuditLog(
        actor_id=actor,
        action=action[:60],
        entity_type=entity_type[:40],
        entity_id=entity,
        details=details,
        created_at=created,
        prev_hash=prev_hash,
        entry_hash=compute_hash(prev_hash, actor, action[:60], entity_type[:40], entity, details, created),
    )
    db.add(entry)
    await db.flush()
    return entry


async def verify_chain(db: AsyncSession, batch_size: int = 1000) -> dict[str, Any]:
    """Recompute every hash in order. Reports the first entry whose hash or link does not match."""
    expected_prev = GENESIS_HASH
    checked = 0
    last_id = 0
    while True:
        rows = (
            await db.execute(select(AdminAuditLog).where(AdminAuditLog.id > last_id).order_by(AdminAuditLog.id.asc()).limit(batch_size))
        ).scalars().all()
        if not rows:
            break
        for row in rows:
            recomputed = compute_hash(row.prev_hash, row.actor_id, row.action, row.entity_type, row.entity_id, dict(row.details or {}), row.created_at)
            if row.prev_hash != expected_prev or recomputed != row.entry_hash:
                return {"ok": False, "checked": checked, "first_invalid_id": row.id}
            expected_prev = row.entry_hash
            checked += 1
            last_id = row.id
    return {"ok": True, "checked": checked, "first_invalid_id": None}


def audit_payload(row: AdminAuditLog, names: Optional[dict[str, str]] = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "actor_id": row.actor_id,
        "actor_name": (names or {}).get(str(row.actor_id or "").lower()),
        "action": row.action,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "details": row.details or {},
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "entry_hash": row.entry_hash,
    }

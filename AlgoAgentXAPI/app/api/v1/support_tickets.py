from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from starlette.datastructures import UploadFile
from sqlalchemy import String, and_, case, cast, func, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.core.config import settings
from app.core.dependencies import get_admin_user, get_current_user, get_db
from app.db.compat import as_uuid_or_str, column_text
from app.db.models import User
from app.services.notification_service import NotificationService
from app.db.models.support_tickets import (
    SupportTicket,
    SupportTicketAttachment,
    SupportTicketEvent,
    SupportTicketEventType,
    SupportTicketInternalNote,
    SupportTicketMessage,
)
from app.schemas.support_tickets import (
    SupportTicketAdminUpdate,
    SupportTicketAssign,
    SupportTicketInternalNoteCreate,
    TicketCategory,
    TicketPriority,
    TicketStatus,
)
from app.utils.api_response import success_response

router = APIRouter()
logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "pdf", "txt", "csv", "xlsx", "docx", "zip"}
ALLOWED_CONTENT_PREFIXES = ("image/", "text/")
ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "application/zip",
    "application/x-zip-compressed",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/csv",
    "text/plain",
}
STORAGE_ROOT = Path(os.getenv("SUPPORT_STORAGE_DIR", "storage/support_tickets")).resolve()
MAX_ATTACHMENT_BYTES = int(os.getenv("SUPPORT_ATTACHMENT_MAX_BYTES", getattr(settings, "support_attachment_max_bytes", 10 * 1024 * 1024)))


def _now() -> datetime:
    return datetime.utcnow()


def _enum_value(value: Any, default: str) -> str:
    if value is None:
        return default
    return str(getattr(value, "value", value) or default)


def _safe_filename(filename: str) -> str:
    name = Path(filename or "attachment").name
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).stem).strip("._") or "attachment"
    suffix = re.sub(r"[^A-Za-z0-9.]+", "", Path(name).suffix.lower())
    return f"{stem[:80]}{suffix[:20]}"


def _file_ext(filename: str) -> str:
    return Path(filename or "").suffix.lower().lstrip(".")


def _is_allowed_file(filename: str, content_type: Optional[str]) -> bool:
    ext = _file_ext(filename)
    if ext not in ALLOWED_EXTENSIONS:
        return False
    ctype = (content_type or "").lower()
    if not ctype:
        return True
    return ctype in ALLOWED_CONTENT_TYPES or ctype.startswith(ALLOWED_CONTENT_PREFIXES)


def _attachment_url(ticket_id: Any, attachment_id: Any) -> str:
    return f"/api/v1/support-tickets/{ticket_id}/attachments/{attachment_id}"


def _attachment_payload(att: SupportTicketAttachment) -> dict[str, Any]:
    return {
        "id": str(att.id),
        "ticket_id": str(att.ticket_id),
        "message_id": str(att.message_id) if att.message_id else None,
        "original_filename": att.original_filename,
        "stored_filename": att.stored_filename,
        "content_type": att.content_type,
        "size_bytes": int(att.size_bytes or 0),
        "created_at": att.created_at.isoformat() if att.created_at else None,
        "download_url": _attachment_url(att.ticket_id, att.id),
    }


def _message_payload(msg: SupportTicketMessage) -> dict[str, Any]:
    return {
        "id": str(msg.id),
        "ticket_id": str(msg.ticket_id),
        "sender_id": str(msg.sender_id) if msg.sender_id else None,
        "sender_role": msg.sender_role,
        "message": msg.message,
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
        "attachments": [_attachment_payload(a) for a in getattr(msg, "attachments", [])],
    }


def _relationship_loaded(obj: Any, name: str) -> bool:
    try:
        return name not in inspect(obj).unloaded
    except Exception:
        return False


def _ticket_payload(ticket: SupportTicket, include_messages: bool = True, user_email: Optional[str] = None, user_name: Optional[str] = None) -> dict[str, Any]:
    ticket_attachments = []
    if _relationship_loaded(ticket, "attachments"):
        ticket_attachments = [_attachment_payload(a) for a in getattr(ticket, "attachments", []) if not a.message_id]

    payload = {
        "id": str(ticket.id),
        "user_id": str(ticket.user_id),
        "user_email": user_email,
        "user_name": user_name,
        "subject": ticket.subject,
        "category": ticket.category or "other",
        "priority": ticket.priority or "medium",
        "status": ticket.status or "open",
        "message": ticket.message,
        "assigned_admin_id": str(ticket.assigned_admin_id) if ticket.assigned_admin_id else None,
        "last_reply_by": ticket.last_reply_by or "user",
        "last_reply_at": ticket.last_reply_at.isoformat() if ticket.last_reply_at else None,
        "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
        "updated_at": ticket.updated_at.isoformat() if ticket.updated_at else None,
        "closed_at": ticket.closed_at.isoformat() if ticket.closed_at else None,
        "attachments": ticket_attachments,
    }
    if include_messages:
        payload["messages"] = [_message_payload(m) for m in getattr(ticket, "messages", [])] if _relationship_loaded(ticket, "messages") else []
    return payload


async def _parse_ticket_request(request: Request) -> tuple[dict[str, Any], list[UploadFile]]:
    content_type = (request.headers.get("content-type") or "").lower()
    files: list[UploadFile] = []
    if "multipart/form-data" in content_type:
        form = await request.form()
        data = {k: v for k, v in form.multi_items() if not isinstance(v, UploadFile)}
        for key in ("attachments", "files", "file"):
            for value in form.getlist(key):
                if isinstance(value, UploadFile) and value.filename:
                    files.append(value)
        return data, files
    try:
        payload = await request.json()
        return dict(payload or {}), []
    except Exception:
        return {}, []


async def _save_attachments(
    db: AsyncSession,
    *,
    ticket_id: UUID,
    uploaded_by_id: str,
    files: Iterable[UploadFile],
    message_id: Optional[UUID] = None,
) -> list[SupportTicketAttachment]:
    saved: list[SupportTicketAttachment] = []
    if not files:
        return saved
    ticket_dir = (STORAGE_ROOT / str(ticket_id)).resolve()
    if STORAGE_ROOT not in ticket_dir.parents and ticket_dir != STORAGE_ROOT:
        raise HTTPException(status_code=400, detail="Invalid storage path")
    ticket_dir.mkdir(parents=True, exist_ok=True)

    for file in files:
        original = file.filename or "attachment"
        if not _is_allowed_file(original, file.content_type):
            raise HTTPException(status_code=400, detail=f"Unsupported attachment type: {original}")
        content = await file.read()
        size = len(content)
        if size > MAX_ATTACHMENT_BYTES:
            raise HTTPException(status_code=413, detail=f"Attachment too large: {original}. Max size is {MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB")
        safe_name = _safe_filename(original)
        stored_name = f"{uuid.uuid4().hex}_{safe_name}"
        path = (ticket_dir / stored_name).resolve()
        if ticket_dir not in path.parents:
            raise HTTPException(status_code=400, detail="Invalid attachment path")
        path.write_bytes(content)
        att = SupportTicketAttachment(
            ticket_id=ticket_id,
            message_id=message_id,
            uploaded_by_id=as_uuid_or_str(uploaded_by_id),
            original_filename=original,
            stored_filename=stored_name,
            file_path=str(path.relative_to(Path.cwd().resolve())) if str(path).startswith(str(Path.cwd().resolve())) else str(path),
            content_type=file.content_type,
            size_bytes=size,
        )
        db.add(att)
        saved.append(att)
    return saved


async def _create_notification(db: AsyncSession, user_id: Any, title: str, message: str, notification_type: str, metadata: Optional[dict[str, Any]] = None) -> None:
    try:
        data = metadata or {}
        await NotificationService.create_notification(
            db=db,
            user_id=str(user_id),
            title=title,
            message=message,
            notification_type=notification_type,
            severity=str(data.get("severity") or "info"),
            entity_type=data.get("entity_type"),
            entity_id=str(data.get("entity_id")) if data.get("entity_id") is not None else None,
            action_url=data.get("action_url"),
            metadata=data,
            auto_commit=False,
            send_email=True,
        )
    except Exception:
        # Notifications and emails must not block support workflow.
        pass


async def _admin_user_ids(db: AsyncSession) -> list[str]:
    try:
        rows = (await db.execute(select(User.id).where(func.lower(cast(User.role, String)) == "admin"))).scalars().all()
        return [str(r) for r in rows]
    except Exception:
        return []


async def _notify_admins(db: AsyncSession, title: str, message: str, ticket_id: UUID, preferred_admin_id: Optional[Any] = None) -> None:
    admin_ids = [str(preferred_admin_id)] if preferred_admin_id else await _admin_user_ids(db)
    for admin_id in admin_ids:
        await _create_notification(db, admin_id, title, message, "SUPPORT_TICKET", {"entity_type": "support_ticket", "entity_id": str(ticket_id), "action_url": f"/admin/support-tickets?ticket={ticket_id}"})


async def _commit_notifications_safely(db: AsyncSession) -> None:
    try:
        await db.commit()
    except Exception:
        await db.rollback()


EventSpec = tuple[str, Optional[str], Optional[str]]


async def _record_events(db: AsyncSession, ticket_id: Any, actor_id: Any, actor_role: str, events: list[EventSpec]) -> None:
    """Append ticket activity after the ticket change has committed.

    Best effort, in its OWN session on the same engine: a failure here (e.g. the table is not
    migrated yet) can never roll back the ticket change or expire the request session's objects.
    Values are short labels/ids only (never message or note text).
    """
    if not events:
        return
    try:
        bind = db.bind
    except Exception:
        bind = None
    if bind is None:
        return
    try:
        async with AsyncSession(bind=bind, expire_on_commit=False) as event_db:
            for event_type, from_value, to_value in events:
                event_db.add(
                    SupportTicketEvent(
                    ticket_id=as_uuid_or_str(str(ticket_id)),
                    actor_id=as_uuid_or_str(str(actor_id)) if actor_id else None,
                    actor_role=actor_role,
                    event_type=event_type,
                    from_value=str(from_value)[:120] if from_value is not None else None,
                    to_value=str(to_value)[:120] if to_value is not None else None,
                )
            )
            await event_db.commit()
    except Exception as exc:
        logger.warning("support_ticket.event_record_failed ticket=%s error=%s", ticket_id, type(exc).__name__)


async def _load_ticket_for_user(db: AsyncSession, ticket_id: UUID, user_id: str, include_messages: bool = False) -> SupportTicket:
    stmt = select(SupportTicket).where(SupportTicket.id == ticket_id, column_text(SupportTicket.user_id) == str(user_id))
    if include_messages:
        stmt = stmt.options(selectinload(SupportTicket.messages).selectinload(SupportTicketMessage.attachments), selectinload(SupportTicket.attachments))
    ticket = (await db.execute(stmt)).scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return ticket


async def _load_ticket_admin(db: AsyncSession, ticket_id: UUID, include_messages: bool = False) -> SupportTicket:
    stmt = select(SupportTicket).where(SupportTicket.id == ticket_id)
    if include_messages:
        stmt = stmt.options(selectinload(SupportTicket.messages).selectinload(SupportTicketMessage.attachments), selectinload(SupportTicket.attachments))
    ticket = (await db.execute(stmt)).scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return ticket


@router.get("")
@router.get("/")
async def get_user_support_tickets(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    status_filter: Optional[str] = Query(None, alias="status"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    stmt = select(SupportTicket).where(column_text(SupportTicket.user_id) == str(current_user["user_id"]))
    count_stmt = select(func.count()).select_from(SupportTicket).where(column_text(SupportTicket.user_id) == str(current_user["user_id"]))
    if status_filter:
        stmt = stmt.where(SupportTicket.status == status_filter)
        count_stmt = count_stmt.where(SupportTicket.status == status_filter)
    total = int((await db.execute(count_stmt)).scalar() or 0)
    tickets = (await db.execute(stmt.order_by(SupportTicket.updated_at.desc(), SupportTicket.created_at.desc()).offset(skip).limit(limit))).scalars().all()
    return success_response({"items": [_ticket_payload(t, include_messages=False) for t in tickets], "total": total, "skip": skip, "limit": limit})


@router.post("", status_code=status.HTTP_201_CREATED)
@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_support_ticket(request: Request, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    data, files = await _parse_ticket_request(request)
    subject = str(data.get("subject") or "").strip()
    message = str(data.get("message") or "").strip()
    if not subject or not message:
        raise HTTPException(status_code=422, detail="subject and message are required")
    category = _enum_value(data.get("category"), TicketCategory.OTHER.value)
    priority = _enum_value(data.get("priority"), TicketPriority.MEDIUM.value)
    if category not in {c.value for c in TicketCategory}:
        category = TicketCategory.OTHER.value
    if priority not in {p.value for p in TicketPriority}:
        priority = TicketPriority.MEDIUM.value
    # Support entitlement (Admin Pricing Master: support_level). Priority / dedicated plans get
    # their tickets queued at least as "high" in the existing admin ticket queue. No response
    # time is promised here.
    try:
        from app.services.subscriptions.entitlements import get_user_entitlements as _plan_entitlements

        support_level = (await _plan_entitlements(db, current_user["user_id"])).features.get("support_level", "standard")
        if support_level in {"priority", "dedicated"} and priority in {TicketPriority.LOW.value, TicketPriority.MEDIUM.value}:
            priority = TicketPriority.HIGH.value
    except Exception:
        pass

    ticket = SupportTicket(
        user_id=as_uuid_or_str(current_user["user_id"]),
        subject=subject,
        category=category,
        priority=priority,
        status=TicketStatus.OPEN.value,
        message=message,
        last_reply_by="user",
        last_reply_at=_now(),
    )
    db.add(ticket)
    await db.flush()
    msg = SupportTicketMessage(ticket_id=ticket.id, sender_id=as_uuid_or_str(current_user["user_id"]), sender_role="user", message=message)
    db.add(msg)
    await db.flush()
    await _save_attachments(db, ticket_id=ticket.id, uploaded_by_id=current_user["user_id"], files=files, message_id=msg.id)
    ticket_id = ticket.id
    await db.commit()
    await _record_events(db, ticket_id, current_user["user_id"], "user", [(SupportTicketEventType.CREATED, None, category)])
    await _notify_admins(db, "New support ticket", f"New ticket: {subject}", ticket_id)
    await _commit_notifications_safely(db)
    ticket = await _load_ticket_for_user(db, ticket_id, str(current_user["user_id"]), include_messages=True)
    return success_response(_ticket_payload(ticket), "Support ticket created successfully")


@router.get("/{ticket_id}")
async def get_support_ticket(ticket_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    ticket = await _load_ticket_for_user(db, ticket_id, str(current_user["user_id"]), include_messages=True)
    return success_response(_ticket_payload(ticket))


@router.post("/{ticket_id}/messages", status_code=status.HTTP_201_CREATED)
async def user_reply_to_ticket(ticket_id: UUID, request: Request, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    data, files = await _parse_ticket_request(request)
    message = str(data.get("message") or "").strip()
    if not message and not files:
        raise HTTPException(status_code=422, detail="message or attachment is required")
    ticket = await _load_ticket_for_user(db, ticket_id, str(current_user["user_id"]))
    events: list[EventSpec] = []
    if ticket.status == TicketStatus.CLOSED.value:
        events.append((SupportTicketEventType.REOPENED, ticket.status, TicketStatus.OPEN.value))
        ticket.status = TicketStatus.OPEN.value
        ticket.closed_at = None
    msg = SupportTicketMessage(ticket_id=ticket.id, sender_id=as_uuid_or_str(current_user["user_id"]), sender_role="user", message=message or "Attachment uploaded")
    db.add(msg)
    await db.flush()
    await _save_attachments(db, ticket_id=ticket.id, uploaded_by_id=current_user["user_id"], files=files, message_id=msg.id)
    ticket.last_reply_by = "user"
    ticket.last_reply_at = _now()
    ticket.updated_at = _now()
    subject_for_notification = ticket.subject
    assigned_admin_id = ticket.assigned_admin_id
    await db.commit()
    await _record_events(db, ticket_id, current_user["user_id"], "user", [(SupportTicketEventType.USER_REPLY, None, None), *events])
    await _notify_admins(db, "User replied to support ticket", f"User replied: {subject_for_notification}", ticket_id, assigned_admin_id)
    await _commit_notifications_safely(db)
    refreshed = await _load_ticket_for_user(db, ticket_id, str(current_user["user_id"]), include_messages=True)
    return success_response(_message_payload(refreshed.messages[-1]), "Reply added successfully")


@router.post("/{ticket_id}/reply", status_code=status.HTTP_201_CREATED)
async def user_reply_legacy(ticket_id: UUID, request: Request, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    return await user_reply_to_ticket(ticket_id, request, db, current_user)


@router.patch("/{ticket_id}/close")
async def close_support_ticket(ticket_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    ticket = await _load_ticket_for_user(db, ticket_id, str(current_user["user_id"]))
    previous_status = ticket.status
    ticket.status = TicketStatus.CLOSED.value
    ticket.closed_at = _now()
    ticket.updated_at = _now()
    ticket.last_reply_by = "user"
    await db.commit()
    if previous_status != TicketStatus.CLOSED.value:
        await _record_events(db, ticket_id, current_user["user_id"], "user", [(SupportTicketEventType.CLOSED_BY_USER, previous_status, TicketStatus.CLOSED.value)])
    return success_response({"id": str(ticket.id), "status": ticket.status}, "Ticket closed successfully")


@router.get("/{ticket_id}/attachments/{attachment_id}")
async def download_support_attachment(ticket_id: UUID, attachment_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_current_user)):
    att = (await db.execute(select(SupportTicketAttachment).where(SupportTicketAttachment.id == attachment_id, SupportTicketAttachment.ticket_id == ticket_id))).scalar_one_or_none()
    if not att:
        raise HTTPException(status_code=404, detail="Attachment not found")
    ticket = await _load_ticket_admin(db, ticket_id) if str(current_user.get("role", "")).lower() == "admin" else await _load_ticket_for_user(db, ticket_id, str(current_user["user_id"]))
    path = Path(att.file_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Attachment file missing")
    return FileResponse(path, media_type=att.content_type or "application/octet-stream", filename=att.original_filename)


admin_router = APIRouter()

# Ticket states that need no further work. Queues use last_reply_by as the source of truth for
# "whose turn it is": a user reply does not change status, so status alone would misclassify.
DONE_STATUSES = (TicketStatus.RESOLVED.value, TicketStatus.CLOSED.value)
ADMIN_QUEUES = ("all", "mine", "unassigned", "urgent", "waiting_admin", "waiting_user", "resolved")
NOTE_MAX_CHARS = 5000


def _queue_condition(queue: str, admin_id: str):
    not_done = SupportTicket.status.notin_(DONE_STATUSES)
    if queue == "mine":
        return and_(not_done, SupportTicket.assigned_admin_id == as_uuid_or_str(admin_id))
    if queue == "unassigned":
        return and_(not_done, SupportTicket.assigned_admin_id.is_(None))
    if queue == "urgent":
        return and_(not_done, SupportTicket.priority == TicketPriority.URGENT.value)
    if queue == "waiting_admin":
        return and_(not_done, SupportTicket.last_reply_by == "user")
    if queue == "waiting_user":
        return and_(not_done, SupportTicket.last_reply_by == "admin")
    if queue == "resolved":
        return SupportTicket.status.in_(DONE_STATUSES)
    return None


def _first_admin_reply_subquery():
    return (
        select(func.min(SupportTicketMessage.created_at))
        .where(SupportTicketMessage.ticket_id == SupportTicket.id, SupportTicketMessage.sender_role == "admin")
        .correlate(SupportTicket)
        .scalar_subquery()
    )


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if value else None


def _admin_extras(ticket: SupportTicket, *, assignee_email: Optional[str], assignee_name: Optional[str], first_admin_reply_at: Any) -> dict[str, Any]:
    """Admin-only fields (assignee identity, response timing). Never added to user payloads."""
    done = ticket.status in DONE_STATUSES
    return {
        "assigned_admin_email": assignee_email,
        "assigned_admin_name": assignee_name or assignee_email,
        "first_admin_reply_at": _iso(first_admin_reply_at),
        "waiting_on": None if done else ("admin" if (ticket.last_reply_by or "user") == "user" else "user"),
        "last_activity_at": _iso(ticket.last_reply_at or ticket.updated_at or ticket.created_at),
    }


@admin_router.get("")
@admin_router.get("/")
async def admin_list_support_tickets(
    status_filter: Optional[str] = Query(None, alias="status"),
    category: Optional[str] = None,
    priority: Optional[str] = None,
    search: Optional[str] = None,
    user_id: Optional[str] = None,
    queue: Optional[str] = Query(None, description="all | mine | unassigned | urgent | waiting_admin | waiting_user | resolved"),
    sort: str = Query("updated", pattern="^(updated|oldest_waiting|priority|created)$"),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_admin_user),
):
    if queue and queue not in ADMIN_QUEUES:
        raise HTTPException(status_code=422, detail=f"Unknown queue. Use one of: {', '.join(ADMIN_QUEUES)}")
    assignee = aliased(User)
    first_reply = _first_admin_reply_subquery().label("first_admin_reply_at")
    stmt = (
        select(SupportTicket, User.email, User.fullname, assignee.email, assignee.fullname, first_reply)
        .join(User, User.id == SupportTicket.user_id)
        .outerjoin(assignee, assignee.id == SupportTicket.assigned_admin_id)
    )
    count_stmt = select(func.count()).select_from(SupportTicket).join(User, User.id == SupportTicket.user_id)
    filters = []
    if status_filter:
        filters.append(SupportTicket.status == status_filter)
    if category:
        filters.append(SupportTicket.category == category)
    if priority:
        filters.append(SupportTicket.priority == priority)
    if user_id:
        filters.append(column_text(SupportTicket.user_id) == str(user_id))
    queue_condition = _queue_condition(queue or "all", str(current_user["user_id"]))
    if queue_condition is not None:
        filters.append(queue_condition)
    if search and search.strip():
        term = search.strip()
        pattern = f"%{term}%"
        conditions = [SupportTicket.subject.ilike(pattern), SupportTicket.message.ilike(pattern), User.email.ilike(pattern), User.fullname.ilike(pattern)]
        try:
            conditions.append(SupportTicket.id == UUID(term))  # paste a ticket id to jump to it
        except ValueError:
            pass
        filters.append(or_(*conditions))
    for condition in filters:
        stmt = stmt.where(condition)
        count_stmt = count_stmt.where(condition)
    total = int((await db.execute(count_stmt)).scalar() or 0)
    if sort == "oldest_waiting":
        order = (SupportTicket.last_reply_at.asc(), SupportTicket.created_at.asc())
    elif sort == "priority":
        rank = case(
            (SupportTicket.priority == TicketPriority.URGENT.value, 0),
            (SupportTicket.priority == TicketPriority.HIGH.value, 1),
            (SupportTicket.priority == TicketPriority.MEDIUM.value, 2),
            else_=3,
        )
        order = (rank, SupportTicket.updated_at.desc())
    elif sort == "created":
        order = (SupportTicket.created_at.desc(),)
    else:
        order = (SupportTicket.updated_at.desc(), SupportTicket.created_at.desc())
    rows = (await db.execute(stmt.order_by(*order).offset(skip).limit(limit))).all()
    items = []
    for ticket, email, fullname, assignee_email, assignee_name, first_admin_reply_at in rows:
        payload = _ticket_payload(ticket, include_messages=False, user_email=email, user_name=fullname or email)
        payload.update(_admin_extras(ticket, assignee_email=assignee_email, assignee_name=assignee_name, first_admin_reply_at=first_admin_reply_at))
        items.append(payload)
    return success_response({"items": items, "total": total, "skip": skip, "limit": limit, "queue": queue or "all", "sort": sort})


@admin_router.get("/stats")
async def admin_support_ticket_stats(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    """Accurate queue counters across ALL tickets (not just the loaded page)."""
    admin_id = str(current_user["user_id"])
    columns = [func.count().label("all")]
    for queue in ADMIN_QUEUES[1:]:
        columns.append(func.coalesce(func.sum(case((_queue_condition(queue, admin_id), 1), else_=0)), 0).label(queue))
    columns.append(func.coalesce(func.sum(case((SupportTicket.status.notin_(DONE_STATUSES), 1), else_=0)), 0).label("active"))
    row = (await db.execute(select(*columns).select_from(SupportTicket))).one()
    return success_response({key: int(value or 0) for key, value in row._mapping.items()})


@admin_router.get("/assignees")
async def admin_support_assignees(db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    """Admins a ticket can be assigned to (id, name, email only)."""
    rows = (
        await db.execute(
            select(User.id, User.email, User.fullname)
            .where(func.lower(cast(User.role, String)) == "admin")
            .order_by(User.fullname.asc(), User.email.asc())
        )
    ).all()
    items = []
    for admin_id, email, fullname in rows:
        if not await _admin_is_active(db, admin_id):
            continue
        items.append({"id": str(admin_id), "email": email, "name": fullname or email, "is_me": str(admin_id) == str(current_user["user_id"])})
    return success_response({"items": items})


async def _admin_is_active(db: AsyncSession, admin_id: Any) -> bool:
    """Deactivated admins cannot be assigned. Runs in its own session so a failure here can
    never roll back (and expire) the caller's session."""
    try:
        from app.core.account_status import load_account_state

        async with AsyncSession(bind=db.bind, expire_on_commit=False) as check_db:
            state = await load_account_state(check_db, admin_id)
        return bool(state.exists and state.is_active and state.role == "admin")
    except Exception:
        return True  # schema without is_active / non-PostgreSQL: the role check already applied


async def _require_assignable_admin(db: AsyncSession, admin_id: Any) -> UUID:
    try:
        uid = UUID(str(admin_id))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Assignee must be an admin account")
    role = (await db.execute(select(User.role).where(User.id == uid))).scalar_one_or_none()
    if role is None or str(role).lower() != "admin" or not await _admin_is_active(db, uid):
        raise HTTPException(status_code=422, detail="Assignee must be an active admin account")
    return uid


async def _admin_ticket_extras(db: AsyncSession, ticket: SupportTicket) -> dict[str, Any]:
    assignee = None
    if ticket.assigned_admin_id:
        assignee = (await db.execute(select(User.email, User.fullname).where(User.id == ticket.assigned_admin_id))).first()
    first_reply = (
        await db.execute(
            select(func.min(SupportTicketMessage.created_at)).where(SupportTicketMessage.ticket_id == ticket.id, SupportTicketMessage.sender_role == "admin")
        )
    ).scalar()
    return _admin_extras(
        ticket,
        assignee_email=assignee[0] if assignee else None,
        assignee_name=assignee[1] if assignee else None,
        first_admin_reply_at=first_reply,
    )


@admin_router.get("/{ticket_id}")
async def admin_get_support_ticket(ticket_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    ticket = await _load_ticket_admin(db, ticket_id, include_messages=True)
    user = (await db.execute(select(User).where(User.id == ticket.user_id))).scalar_one_or_none()
    payload = _ticket_payload(ticket, user_email=getattr(user, "email", None), user_name=getattr(user, "fullname", None) or getattr(user, "email", None))
    payload.update(await _admin_ticket_extras(db, ticket))
    return success_response(payload)


@admin_router.get("/{ticket_id}/context")
async def admin_ticket_customer_context(ticket_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    """Customer panel for a ticket: profile, plan, ticket history and platform reference COUNTS.

    Deliberately excludes passwords/hashes, mobile number, OAuth subject ids, broker credentials
    and any broker/deployment row data: support only needs to know whether these exist.
    """
    ticket = await _load_ticket_admin(db, ticket_id)
    owner_id, current_ticket_id = ticket.user_id, ticket.id
    user = (await db.execute(select(User).where(User.id == owner_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="Customer not found")
    # Snapshot now: the optional lookups below may roll back, which expires ORM objects.
    customer = {
        "id": str(user.id),
        "email": user.email,
        "name": user.fullname or user.email,
        "role": str(user.role or "user"),
        "created_at": _iso(user.created_at),
        "email_verified": bool(user.email_verified),
        "auth_provider": user.auth_provider,
        "last_login_at": _iso(user.last_login_at),
        "is_active": None,
    }
    is_active: Optional[bool] = None
    try:
        from app.core.account_status import load_account_state

        is_active = bool((await load_account_state(db, owner_id, use_cache=False)).is_active)
    except Exception:
        await db.rollback()

    plan: dict[str, Any] = {}
    try:
        from app.services.subscriptions.entitlements import get_user_entitlements

        ent = await get_user_entitlements(db, owner_id)
        plan = {
            "plan_code": ent.plan_code,
            "billing_period": ent.billing_period,
            "subscription_status": ent.subscription_status,
            "subscription_active": ent.subscription_active,
            "end_at": _iso(ent.end_at),
            "support_level": ent.features.get("support_level", "standard"),
        }
    except Exception:
        await db.rollback()

    owned = SupportTicket.user_id == owner_id
    counts = (
        await db.execute(
            select(
                func.count(),
                func.coalesce(func.sum(case((SupportTicket.status.notin_(DONE_STATUSES), 1), else_=0)), 0),
            ).where(owned)
        )
    ).one()
    recent = (
        await db.execute(
            select(SupportTicket.id, SupportTicket.subject, SupportTicket.status, SupportTicket.priority, SupportTicket.category, SupportTicket.created_at, SupportTicket.updated_at)
            .where(owned, SupportTicket.id != current_ticket_id)
            .order_by(SupportTicket.updated_at.desc())
            .limit(5)
        )
    ).all()

    references: dict[str, Optional[int]] = {"broker_connections": None, "live_deployments": None}
    try:
        from app.db.models.live_trading import BrokerAccount, StrategyDeployment

        references["broker_connections"] = int((await db.execute(select(func.count()).select_from(BrokerAccount).where(BrokerAccount.user_id == owner_id))).scalar() or 0)
        references["live_deployments"] = int((await db.execute(select(func.count()).select_from(StrategyDeployment).where(StrategyDeployment.user_id == owner_id))).scalar() or 0)
    except Exception:
        await db.rollback()

    return success_response(
        {
            "customer": {**customer, "is_active": is_active},
            "plan": plan or None,
            "tickets": {
                "total": int(counts[0] or 0),
                "open": int(counts[1] or 0),
                "recent": [
                    {"id": str(r[0]), "subject": r[1], "status": r[2], "priority": r[3], "category": r[4], "created_at": _iso(r[5]), "updated_at": _iso(r[6])}
                    for r in recent
                ],
            },
            "references": references,
        }
    )


def _note_payload(note: SupportTicketInternalNote, author_email: Optional[str], author_name: Optional[str]) -> dict[str, Any]:
    return {
        "id": str(note.id),
        "ticket_id": str(note.ticket_id),
        "author_id": str(note.author_id) if note.author_id else None,
        "author_name": author_name or author_email or "Admin",
        "body": note.body,
        "created_at": _iso(note.created_at),
        "internal": True,
    }


@admin_router.get("/{ticket_id}/notes")
async def admin_list_internal_notes(ticket_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    await _load_ticket_admin(db, ticket_id)
    rows = (
        await db.execute(
            select(SupportTicketInternalNote, User.email, User.fullname)
            .outerjoin(User, User.id == SupportTicketInternalNote.author_id)
            .where(SupportTicketInternalNote.ticket_id == ticket_id)
            .order_by(SupportTicketInternalNote.created_at.asc())
        )
    ).all()
    return success_response({"items": [_note_payload(n, e, f) for n, e, f in rows]})


@admin_router.post("/{ticket_id}/notes", status_code=status.HTTP_201_CREATED)
async def admin_add_internal_note(ticket_id: UUID, payload: SupportTicketInternalNoteCreate, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    """Private note visible to admins only. Does not notify the customer or change status."""
    body = payload.body.strip()
    if not body:
        raise HTTPException(status_code=422, detail="Note cannot be empty")
    await _load_ticket_admin(db, ticket_id)
    note = SupportTicketInternalNote(ticket_id=ticket_id, author_id=as_uuid_or_str(current_user["user_id"]), body=body[:NOTE_MAX_CHARS], created_at=_now())
    db.add(note)
    await db.commit()
    await db.refresh(note)
    await _record_events(db, ticket_id, current_user["user_id"], "admin", [(SupportTicketEventType.NOTE_ADDED, None, None)])
    author = (await db.execute(select(User.email, User.fullname).where(User.id == note.author_id))).first()
    return success_response(_note_payload(note, author[0] if author else None, author[1] if author else None), "Internal note added")


@admin_router.get("/{ticket_id}/activity")
async def admin_ticket_activity(ticket_id: UUID, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    ticket = await _load_ticket_admin(db, ticket_id)
    rows = (
        await db.execute(
            select(SupportTicketEvent, User.email, User.fullname)
            .outerjoin(User, User.id == SupportTicketEvent.actor_id)
            .where(SupportTicketEvent.ticket_id == ticket_id)
            .order_by(SupportTicketEvent.created_at.asc())
            .limit(300)
        )
    ).all()
    items = [
        {
            "id": str(event.id),
            "event_type": event.event_type,
            "actor_role": event.actor_role,
            "actor_name": fullname or email or ("Customer" if event.actor_role == "user" else "System"),
            "from_value": event.from_value,
            "to_value": event.to_value,
            "created_at": _iso(event.created_at),
        }
        for event, email, fullname in rows
    ]
    if not any(i["event_type"] == SupportTicketEventType.CREATED for i in items):
        # Tickets created before activity tracking: the creation time is still known.
        items.insert(0, {"id": f"{ticket.id}-created", "event_type": SupportTicketEventType.CREATED, "actor_role": "user", "actor_name": "Customer", "from_value": None, "to_value": ticket.category, "created_at": _iso(ticket.created_at), "derived": True})
    return success_response({"items": items})


@admin_router.post("/{ticket_id}/messages", status_code=status.HTTP_201_CREATED)
async def admin_reply_to_ticket(ticket_id: UUID, request: Request, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    data, files = await _parse_ticket_request(request)
    message = str(data.get("message") or "").strip()
    if not message and not files:
        raise HTTPException(status_code=422, detail="message or attachment is required")
    ticket = await _load_ticket_admin(db, ticket_id)
    new_status = str(data.get("status") or TicketStatus.WAITING_USER.value)
    if new_status not in {s.value for s in TicketStatus}:
        new_status = TicketStatus.WAITING_USER.value
    msg = SupportTicketMessage(ticket_id=ticket.id, sender_id=as_uuid_or_str(current_user["user_id"]), sender_role="admin", message=message or "Attachment uploaded")
    db.add(msg)
    await db.flush()
    await _save_attachments(db, ticket_id=ticket.id, uploaded_by_id=current_user["user_id"], files=files, message_id=msg.id)
    events: list[EventSpec] = [(SupportTicketEventType.ADMIN_REPLY, None, None)]
    if ticket.status != new_status:
        events.append((SupportTicketEventType.STATUS_CHANGED, ticket.status, new_status))
    if not ticket.assigned_admin_id:
        events.append((SupportTicketEventType.ASSIGNED, None, str(current_user["user_id"])))
    ticket.status = new_status
    ticket.assigned_admin_id = ticket.assigned_admin_id or as_uuid_or_str(current_user["user_id"])
    ticket.last_reply_by = "admin"
    ticket.last_reply_at = _now()
    ticket.updated_at = _now()
    ticket_owner_id = ticket.user_id
    subject_for_notification = ticket.subject
    await db.commit()
    await _record_events(db, ticket_id, current_user["user_id"], "admin", events)
    await _create_notification(db, ticket_owner_id, "Support ticket updated", f"Admin replied to: {subject_for_notification}", "SUPPORT_TICKET_REPLY", {"entity_type": "support_ticket", "entity_id": str(ticket_id), "action_url": f"/support-tickets?ticket={ticket_id}"})
    await _commit_notifications_safely(db)
    refreshed = await _load_ticket_admin(db, ticket_id, include_messages=True)
    return success_response(_message_payload(refreshed.messages[-1]), "Admin reply sent successfully")


@admin_router.post("/{ticket_id}/reply", status_code=status.HTTP_201_CREATED)
async def admin_reply_legacy(ticket_id: UUID, request: Request, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    return await admin_reply_to_ticket(ticket_id, request, db, current_user)


@admin_router.patch("/{ticket_id}")
async def admin_update_support_ticket(ticket_id: UUID, payload: SupportTicketAdminUpdate, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    ticket = await _load_ticket_admin(db, ticket_id)
    if payload.assigned_admin_id is not None and str(payload.assigned_admin_id) != str(ticket.assigned_admin_id or ""):
        await _require_assignable_admin(db, payload.assigned_admin_id)
    changed = False
    old_status = ticket.status
    events: list[EventSpec] = []
    event_types = {
        "status": SupportTicketEventType.STATUS_CHANGED,
        "priority": SupportTicketEventType.PRIORITY_CHANGED,
        "category": SupportTicketEventType.CATEGORY_CHANGED,
        "assigned_admin_id": SupportTicketEventType.ASSIGNED,
    }
    for field in ("status", "priority", "category", "assigned_admin_id"):
        value = getattr(payload, field, None)
        if value is not None:
            previous = getattr(ticket, field)
            new_value = as_uuid_or_str(str(value)) if field == "assigned_admin_id" else _enum_value(value, previous)
            if str(previous or "") != str(new_value or ""):
                events.append((event_types[field], str(previous) if previous is not None else None, str(new_value)))
            setattr(ticket, field, new_value)
            changed = True
    if ticket.status == TicketStatus.CLOSED.value and not ticket.closed_at:
        ticket.closed_at = _now()
    elif ticket.status != TicketStatus.CLOSED.value:
        ticket.closed_at = None
    if changed:
        ticket.updated_at = _now()
    ticket_owner_id = ticket.user_id
    subject_for_notification = ticket.subject
    new_status_for_notification = ticket.status
    status_changed = old_status != ticket.status
    await db.commit()
    # Serialise now, while the committed ticket is loaded. The notification commit below is best
    # effort: if it fails, its rollback expires ``ticket`` and reading it afterwards would turn an
    # already-saved update into an HTTP 500 (async lazy load / MissingGreenlet).
    payload = _ticket_payload(ticket, include_messages=False)
    await _record_events(db, ticket_id, current_user["user_id"], "admin", events)
    if status_changed:
        await _create_notification(db, ticket_owner_id, "Support ticket status changed", f"Ticket '{subject_for_notification}' status is now {new_status_for_notification}.", "SUPPORT_TICKET_STATUS", {"entity_type": "support_ticket", "entity_id": str(ticket_id), "status": new_status_for_notification, "action_url": f"/support-tickets?ticket={ticket_id}"})
        await _commit_notifications_safely(db)
    return success_response(payload, "Ticket updated successfully")


@admin_router.post("/{ticket_id}/assign")
async def admin_assign_support_ticket(ticket_id: UUID, payload: SupportTicketAssign | None = None, db: AsyncSession = Depends(get_db), current_user: dict = Depends(get_admin_user)):
    """Assign to me (no body), to another active admin (admin_id), or unassign (unassign=true)."""
    ticket = await _load_ticket_admin(db, ticket_id)
    previous = str(ticket.assigned_admin_id) if ticket.assigned_admin_id else None
    if payload and payload.unassign:
        ticket.assigned_admin_id = None
        ticket.updated_at = _now()
        await db.commit()
        if previous:
            await _record_events(db, ticket_id, current_user["user_id"], "admin", [(SupportTicketEventType.UNASSIGNED, previous, None)])
        return success_response({"id": str(ticket_id), "assigned_admin_id": None, "status": ticket.status}, "Ticket unassigned")

    assign_to = str(payload.admin_id) if payload and payload.admin_id else str(current_user["user_id"])
    if assign_to != str(current_user["user_id"]):
        await _require_assignable_admin(db, assign_to)
    ticket.assigned_admin_id = as_uuid_or_str(assign_to)
    old_status = ticket.status
    ticket.status = TicketStatus.IN_PROGRESS.value if ticket.status == TicketStatus.OPEN.value else ticket.status
    ticket.updated_at = _now()
    new_status, subject_for_notification = ticket.status, ticket.subject
    await db.commit()
    events: list[EventSpec] = []
    if previous != assign_to:
        events.append((SupportTicketEventType.ASSIGNED, previous, assign_to))
    if old_status != new_status:
        events.append((SupportTicketEventType.STATUS_CHANGED, old_status, new_status))
    await _record_events(db, ticket_id, current_user["user_id"], "admin", events)
    if previous != assign_to and assign_to != str(current_user["user_id"]):
        await _create_notification(db, assign_to, "Support ticket assigned to you", f"Ticket: {subject_for_notification}", "SUPPORT_TICKET", {"entity_type": "support_ticket", "entity_id": str(ticket_id), "action_url": f"/admin/support-tickets?ticket={ticket_id}"})
        await _commit_notifications_safely(db)
    return success_response({"id": str(ticket_id), "assigned_admin_id": assign_to, "status": new_status}, "Ticket assigned successfully")

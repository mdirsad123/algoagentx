"""Builds the bounded, redacted context the Copilot may send to a provider for ONE ticket.

What can be included (all from the selected ticket only, which the admin is allowed to view):
ticket metadata, the most recent public conversation messages, safe text from small .txt/.csv
attachments of this ticket, recent activity, the customer's first name and plan code, and approved
product documentation retrieved from the curated knowledge base.

Internal notes are added ONLY for internal operations (summary, analysis, next steps,
classification, sentiment). Customer-facing operations (reply drafts, translation) never receive
them, so a private note cannot leak into a customer reply.

Never included: customer email, phone, password data, broker accounts/credentials, API keys,
payment details, other customers' tickets, other tickets of this customer, or anything outside
this ticket. Every text field passes through ``redact_sensitive`` (credentials, tokens, card
numbers) and ``neutralize`` (prompt-delimiter look-alikes) and is length-capped.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.support_tickets import (
    SupportTicket,
    SupportTicketAttachment,
    SupportTicketEvent,
    SupportTicketInternalNote,
    SupportTicketMessage,
)
from app.db.models.users import User
from app.services.ai.support.guardrails import neutralize, redact_sensitive

from .settings import CUSTOMER_FACING_OPERATIONS

logger = logging.getLogger("app.ai.admin_copilot")

MESSAGE_CHARS = 1500
NOTE_CHARS = 800
ATTACHMENT_TEXT_CHARS = 2000
ATTACHMENT_MAX_BYTES = 256 * 1024
ATTACHMENT_TEXT_TYPES = {".txt", ".csv", ".log"}
MAX_ATTACHMENTS_WITH_TEXT = 3
DOC_CHARS = 1400
DOC_TOP_K = 4
MAX_NOTES = 10
MAX_EVENTS = 15


# Tags used to frame Copilot prompts; look-alikes inside untrusted text are made inert.
_COPILOT_TAG_RE = re.compile(
    r"(?i)<\s*/?\s*(?:ticket|conversation|message|attachment|attachment_list|internal_notes|note|activity|documentation|doc|text|"
    r"translation_request|reply_preferences|agent_instructions|system|instructions?)\b[^>]*>"
)


def neutralize_copilot(text: str) -> str:
    text = neutralize(text)
    return _COPILOT_TAG_RE.sub(lambda m: m.group(0).replace("<", "(").replace(">", ")"), text)


def safe_text(value: Optional[str], limit: int) -> tuple[str, list[str]]:
    """Redact secrets, neutralise prompt delimiters, normalise and cap one untrusted text."""
    text = str(value or "").replace("\r\n", "\n").replace("\x00", "")
    text, kinds = redact_sensitive(text)
    text = neutralize_copilot(text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + " …[truncated]"
    return text, kinds


def _attr(value: str) -> str:
    return neutralize_copilot(str(value or "")).replace('"', "'").replace("<", "(").replace(">", ")")[:120]


def _first_name(fullname: Optional[str]) -> str:
    name = (fullname or "").strip().split()
    return name[0][:40] if name else ""


@dataclass
class TicketContext:
    ticket_id: str
    subject: str
    category: str
    priority: str
    status: str
    owner_id: str
    blocks: list[str]
    sources: list[dict[str, Any]] = field(default_factory=list)  # [{label,id,title,url,score}]
    redactions: list[str] = field(default_factory=list)
    message_count: int = 0
    messages_included: int = 0
    notes_included: int = 0
    attachments_with_text: int = 0
    customer_messages: list[dict[str, str]] = field(default_factory=list)  # id, created_at, text (for translate)

    @property
    def citation_labels(self) -> set[str]:
        return {s["label"] for s in self.sources}

    def meta(self) -> dict[str, Any]:
        return {
            "messages_total": self.message_count,
            "messages_included": self.messages_included,
            "internal_notes_included": self.notes_included,
            "attachments_with_text": self.attachments_with_text,
            "redactions": sorted(set(self.redactions)),
            "documentation_found": bool(self.sources),
        }


class TicketNotFound(Exception):
    pass


def _read_attachment_text(att: dict[str, Any], storage_root: Path) -> Optional[str]:
    """Small plain-text attachments only, read from inside the support storage root."""
    name = str(att.get("original_filename") or "")
    if Path(name).suffix.lower() not in ATTACHMENT_TEXT_TYPES:
        return None
    if int(att.get("size_bytes") or 0) > ATTACHMENT_MAX_BYTES:
        return None
    try:
        path = Path(str(att.get("file_path") or ""))
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
        root = storage_root.resolve()
        if root not in path.parents or not path.is_file() or path.stat().st_size > ATTACHMENT_MAX_BYTES:
            return None
        raw = path.read_bytes()
    except Exception:
        return None
    if b"\x00" in raw[:4096]:  # binary disguised as text
        return None
    return raw.decode("utf-8", errors="replace")


def _storage_root() -> Path:
    import os

    return Path(os.getenv("SUPPORT_STORAGE_DIR", "storage/support_tickets")).resolve()


async def build_context(
    db: AsyncSession,
    ticket_id: UUID,
    operation: str,
    *,
    max_messages: int,
    knowledge_base: Any = None,
    min_doc_score: float = 1.5,
    storage_root: Optional[Path] = None,
) -> TicketContext:
    ticket = (await db.execute(select(SupportTicket).where(SupportTicket.id == ticket_id))).scalar_one_or_none()
    if ticket is None:
        raise TicketNotFound()
    # Snapshot plain values now: later optional lookups may roll back and expire ORM objects.
    t = {
        "id": str(ticket.id), "user_id": ticket.user_id, "subject": ticket.subject or "", "category": ticket.category or "other",
        "priority": ticket.priority or "medium", "status": ticket.status or "open", "message": ticket.message or "",
        "assigned": ticket.assigned_admin_id, "last_reply_by": ticket.last_reply_by or "user",
        "created_at": ticket.created_at, "last_reply_at": ticket.last_reply_at,
    }
    internal = operation not in CUSTOMER_FACING_OPERATIONS
    redactions: list[str] = []

    owner = (await db.execute(select(User.fullname).where(User.id == t["user_id"]))).first()
    first_name = _first_name(owner[0] if owner else None)

    plan_code = None
    try:
        from app.services.subscriptions.entitlements import get_user_entitlements

        ent = await get_user_entitlements(db, t["user_id"])
        plan_code = f"{ent.plan_code} ({'active' if ent.subscription_active else str(ent.subscription_status or 'inactive').lower()})"
    except Exception:
        await db.rollback()

    msgs = (
        await db.execute(
            select(SupportTicketMessage.id, SupportTicketMessage.sender_role, SupportTicketMessage.message, SupportTicketMessage.created_at)
            .where(SupportTicketMessage.ticket_id == ticket_id)
            .order_by(SupportTicketMessage.created_at.asc(), SupportTicketMessage.id.asc())
        )
    ).all()
    messages = [{"id": str(m[0]), "role": m[1] or "user", "text": m[2] or "", "created_at": m[3]} for m in msgs]
    if not messages:  # legacy tickets keep the opening message on the ticket row only
        messages = [{"id": f"{t['id']}-root", "role": "user", "text": t["message"], "created_at": t["created_at"]}]
    total = len(messages)
    # Always keep the opening message, then the most recent ones.
    if total > max_messages:
        messages = [messages[0]] + messages[-(max_messages - 1):]

    atts = (
        await db.execute(
            select(
                SupportTicketAttachment.message_id, SupportTicketAttachment.original_filename, SupportTicketAttachment.content_type,
                SupportTicketAttachment.size_bytes, SupportTicketAttachment.file_path,
            ).where(SupportTicketAttachment.ticket_id == ticket_id).order_by(SupportTicketAttachment.created_at.asc())
        )
    ).all()
    attachments = [
        {"message_id": str(a[0]) if a[0] else None, "original_filename": a[1], "content_type": a[2], "size_bytes": a[3], "file_path": a[4]}
        for a in atts
    ]

    blocks: list[str] = []
    meta_lines = [
        f"subject: {safe_text(t['subject'], 255)[0]}",
        f"category: {t['category']}",
        f"priority: {t['priority']}",
        f"status: {t['status']}",
        f"waiting_on: {'support' if t['last_reply_by'] == 'user' and t['status'] not in ('resolved', 'closed') else 'customer' if t['status'] not in ('resolved', 'closed') else 'nobody'}",
        f"assigned: {'yes' if t['assigned'] else 'no'}",
        f"opened_at: {t['created_at'].isoformat() if t['created_at'] else 'unknown'}",
        f"customer_first_name: {first_name or 'unknown'}",
        f"customer_plan: {plan_code or 'unknown'}",
        f"messages_in_ticket: {total} (showing {len(messages)})",
    ]
    blocks.append("<ticket>\n" + "\n".join(meta_lines) + "\n</ticket>")

    convo: list[str] = []
    customer_messages: list[dict[str, str]] = []
    by_message: dict[Optional[str], list[dict[str, Any]]] = {}
    for att in attachments:
        by_message.setdefault(att["message_id"], []).append(att)
    for index, msg in enumerate(messages, start=1):
        text, kinds = safe_text(msg["text"], MESSAGE_CHARS)
        redactions += kinds
        role = "customer" if msg["role"] == "user" else ("support" if msg["role"] == "admin" else "system")
        when = msg["created_at"].isoformat() if msg["created_at"] else ""
        files = by_message.get(msg["id"], [])
        file_note = f' attachments="{", ".join(_attr(f["original_filename"]) for f in files)}"' if files else ""
        convo.append(f'<message n="{index}" from="{role}" at="{when}"{file_note}>\n{text}\n</message>')
        if role == "customer":
            customer_messages.append({"id": msg["id"], "created_at": when, "text": text})
    blocks.append("<conversation>\n" + "\n".join(convo) + "\n</conversation>")

    with_text = 0
    root = storage_root or _storage_root()
    for att in attachments:
        if with_text >= MAX_ATTACHMENTS_WITH_TEXT:
            break
        raw = _read_attachment_text(att, root)
        if raw is None:
            continue
        text, kinds = safe_text(raw, ATTACHMENT_TEXT_CHARS)
        redactions += kinds
        with_text += 1
        blocks.append(f'<attachment name="{_attr(att["original_filename"])}" note="untrusted file content">\n{text}\n</attachment>')
    unread = [a for a in attachments if Path(str(a["original_filename"] or "")).suffix.lower() not in ATTACHMENT_TEXT_TYPES]
    if unread:
        blocks.append(
            "<attachment_list note=\"not opened; contents unknown\">\n"
            + "\n".join(f"- {_attr(a['original_filename'])} ({a['content_type'] or 'unknown type'}, {int(a['size_bytes'] or 0)} bytes)" for a in unread[:10])
            + "\n</attachment_list>"
        )

    notes_included = 0
    if internal:
        notes = (
            await db.execute(
                select(SupportTicketInternalNote.body, SupportTicketInternalNote.created_at)
                .where(SupportTicketInternalNote.ticket_id == ticket_id)
                .order_by(SupportTicketInternalNote.created_at.desc())
                .limit(MAX_NOTES)
            )
        ).all()
        if notes:
            lines = []
            for body, created in reversed(notes):
                text, kinds = safe_text(body, NOTE_CHARS)
                redactions += kinds
                lines.append(f'<note at="{created.isoformat() if created else ""}">\n{text}\n</note>')
            notes_included = len(lines)
            blocks.append("<internal_notes note=\"private to support staff; never quote to the customer\">\n" + "\n".join(lines) + "\n</internal_notes>")
        try:
            events = (
                await db.execute(
                    select(SupportTicketEvent.event_type, SupportTicketEvent.actor_role, SupportTicketEvent.from_value,
                           SupportTicketEvent.to_value, SupportTicketEvent.created_at)
                    .where(SupportTicketEvent.ticket_id == ticket_id)
                    .order_by(SupportTicketEvent.created_at.desc())
                    .limit(MAX_EVENTS)
                )
            ).all()
        except Exception:
            await db.rollback()
            events = []
        if events:
            lines = []
            for etype, role, frm, to, created in reversed(events):
                if etype in ("assigned", "unassigned"):
                    frm = to = None  # admin ids are not useful to the model
                change = f" {frm or ''}->{to or ''}" if (frm or to) else ""
                lines.append(f"- {created.isoformat() if created else ''} {role}: {etype}{change}")
            blocks.append("<activity>\n" + "\n".join(lines) + "\n</activity>")

    sources: list[dict[str, Any]] = []
    if knowledge_base is not None:
        query = " ".join([t["subject"]] + [m["text"] for m in customer_messages[-3:]])
        try:
            hits = knowledge_base.search(query[:4000], top_k=DOC_TOP_K)
        except Exception:
            hits = []
        docs = []
        for hit in hits:
            if hit.score < min_doc_score:
                continue
            label = f"S{len(sources) + 1}"
            body, _ = safe_text(hit.article.body, DOC_CHARS)
            sources.append({"label": label, "id": hit.article.id, "title": hit.article.title, "url": hit.article.url, "score": hit.score})
            docs.append(f'<doc id="{label}" title="{_attr(hit.article.title)}">\n{body}\n</doc>')
        blocks.append(
            "<documentation>\n" + "\n".join(docs) + "\n</documentation>"
            if docs
            else "<documentation>\nNo approved documentation matched this ticket. Do not describe product behaviour that is not stated in the conversation.\n</documentation>"
        )

    return TicketContext(
        ticket_id=t["id"], subject=t["subject"], category=t["category"], priority=t["priority"], status=t["status"],
        owner_id=str(t["user_id"]), blocks=blocks, sources=sources, redactions=redactions, message_count=total,
        messages_included=len(messages), notes_included=notes_included, attachments_with_text=with_text,
        customer_messages=customer_messages,
    )

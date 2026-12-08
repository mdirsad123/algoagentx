"""Support AI assistant: ownership, quotas, grounded answering, fallback and escalation.

The assistant only ever sees: the system prompt, the approved knowledge-base excerpts that
matched the question, the last few turns of THIS conversation, and the user's (redacted)
message. It has no tools and no access to the database or account data; nothing it returns is
executed. All conversation reads and writes are scoped to the authenticated user.
"""
from __future__ import annotations

import hashlib
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import rate_limit
from app.core.config import settings
from app.db.models.support_ai import (
    SupportAIConversation,
    SupportAIConversationStatus,
    SupportAIMessage,
    SupportAIMessageRole,
    SupportAIFeedback,
    SupportAIOutcome,
)
from app.services.ai.gateway import FEATURE_SUPPORT_AI, AIGateway
from app.services.ai.providers import AIRequestRejected, AllProvidersFailed, ChatMessage, CompletionRequest, ProviderRouter

from . import guardrails
from .knowledge_base import KnowledgeBase, SearchHit

logger = logging.getLogger("app.ai.support")

TOP_K_SOURCES = 4
HISTORY_MESSAGE_CHARS = 1500
ESCALATION_PER_HOUR = rate_limit.Limit("support_ai_escalate", 5, 60 * 60)

EntitlementsLoader = Callable[[AsyncSession, Any], Awaitable[Any]]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _day_start(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _month_start(now: datetime) -> datetime:
    return _day_start(now).replace(day=1)


def user_ref(user_id: Any) -> str:
    """Stable pseudonymous id for logs (never log raw user ids with AI usage)."""
    return hashlib.sha256(f"support-ai:{user_id}".encode()).hexdigest()[:16]


def _uid(value: Any) -> UUID:
    """Typed owner id: compared as UUID so the (user_id, ...) indexes are usable."""
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid authentication credentials") from None


def _http_error(code: int, error_code: str, message: str, headers: Optional[dict[str, str]] = None) -> HTTPException:
    return HTTPException(status_code=code, detail={"code": error_code, "message": message}, headers=headers)


async def _default_entitlements(db: AsyncSession, user_id: Any):
    from app.services.subscriptions.entitlements import get_user_entitlements

    return await get_user_entitlements(db, user_id)


@dataclass
class AnswerOutcome:
    text: str
    outcome: str
    sources: list[dict[str, str]]
    provider: Optional[str] = None
    model: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: Optional[int] = None

    @property
    def escalation_suggested(self) -> bool:
        return self.outcome != SupportAIOutcome.ANSWERED


# ------------------------------------------------------------------ serialisation

def message_payload(msg: SupportAIMessage) -> dict[str, Any]:
    return {
        "id": str(msg.id),
        "conversation_id": str(msg.conversation_id),
        "role": msg.role,
        "content": msg.content,
        "sources": list(msg.sources or []),
        "outcome": msg.outcome,
        "escalation_suggested": msg.role == SupportAIMessageRole.ASSISTANT and msg.outcome not in (None, SupportAIOutcome.ANSWERED),
        "feedback": msg.feedback,
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
    }


def conversation_payload(conv: SupportAIConversation, messages: Optional[list[SupportAIMessage]] = None) -> dict[str, Any]:
    payload = {
        "id": str(conv.id),
        "title": conv.title,
        "status": conv.status,
        "escalated_ticket_id": str(conv.escalated_ticket_id) if conv.escalated_ticket_id else None,
        "message_count": int(conv.message_count or 0),
        "created_at": conv.created_at.isoformat() if conv.created_at else None,
        "updated_at": conv.updated_at.isoformat() if conv.updated_at else None,
        "last_message_at": conv.last_message_at.isoformat() if conv.last_message_at else None,
    }
    if messages is not None:
        payload["messages"] = [message_payload(m) for m in messages]
    return payload


# ------------------------------------------------------------------ escalation summary

SUMMARY_MAX_EXCHANGES = 8
SUMMARY_QUESTION_CHARS = 280
SUMMARY_ANSWER_CHARS = 400
_OUTCOME_SUMMARY = {
    SupportAIOutcome.ANSWERED: "answered",
    SupportAIOutcome.NO_EVIDENCE: "no reliable answer in the help articles",
    SupportAIOutcome.MODEL_DECLINED: "no reliable answer in the help articles",
    SupportAIOutcome.PROVIDER_ERROR: "assistant unavailable",
    SupportAIOutcome.BLOCKED: "outside what the assistant can do",
}


def _clip(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rsplit(" ", 1)[0] + "…"


def build_escalation_summary(conv: SupportAIConversation, messages: list[SupportAIMessage]) -> str:
    """Concise, deterministic summary of a conversation for the support team.

    Built from stored (already redacted) messages only - no extra AI call, so it can never
    invent facts. Lists the questions, what the assistant could do with each, the articles it
    used and the user's feedback, plus a short excerpt of the latest answer.
    """
    exchanges: list[tuple[SupportAIMessage, Optional[SupportAIMessage]]] = []
    for m in messages:
        if m.role == SupportAIMessageRole.USER:
            exchanges.append((m, None))
        elif exchanges and exchanges[-1][1] is None:
            exchanges[-1] = (exchanges[-1][0], m)
    if not exchanges:
        return ""
    omitted = max(0, len(exchanges) - SUMMARY_MAX_EXCHANGES)
    shown = exchanges[-SUMMARY_MAX_EXCHANGES:]
    lines = [f"Support Assistant summary: {len(exchanges)} question(s) asked."]
    if omitted:
        lines.append(f"(First {omitted} question(s) omitted.)")
    for i, (question, answer) in enumerate(shown, start=omitted + 1):
        lines.append(f"{i}. Q: {_clip(question.content, SUMMARY_QUESTION_CHARS)}")
        if answer is None:
            lines.append("   Result: no assistant reply")
            continue
        result = _OUTCOME_SUMMARY.get(answer.outcome or "", "answered")
        titles = [str(src.get("title")) for src in (answer.sources or []) if isinstance(src, dict) and src.get("title")]
        if titles and answer.outcome == SupportAIOutcome.ANSWERED:
            result += f" using: {'; '.join(titles[:3])}"
        if answer.feedback == SupportAIFeedback.NOT_HELPFUL:
            result += " (user marked NOT helpful)"
        elif answer.feedback == SupportAIFeedback.HELPFUL:
            result += " (user marked helpful)"
        lines.append(f"   Result: {result}")
    last_answer = next((a for _, a in reversed(shown) if a is not None and a.outcome == SupportAIOutcome.ANSWERED), None)
    if last_answer is not None:
        lines.append(f"Latest assistant answer (excerpt): {_clip(last_answer.content, SUMMARY_ANSWER_CHARS)}")
    return "\n".join(lines)


# ------------------------------------------------------------------ service

class SupportAIService:
    def __init__(
        self,
        db: AsyncSession,
        provider_router: ProviderRouter,
        knowledge_base: KnowledgeBase,
        *,
        entitlements_loader: Optional[EntitlementsLoader] = None,
        config: Any = None,
        gateway: Optional[AIGateway] = None,
    ):
        self.db = db
        self.router = provider_router
        self.kb = knowledge_base
        self.cfg = config or settings
        self._entitlements = entitlements_loader or _default_entitlements
        # Shared AI accounting (usage log + optional credit charge). Support AI keeps enforcing its
        # own per-message quota on durable message rows, so the gateway does not re-check it.
        self.gateway = gateway or AIGateway(
            db, provider_router, config=self.cfg, entitlements_loader=lambda d, u: self._entitlements(d, u)
        )

    # ---- gates -------------------------------------------------------

    def _ensure_enabled(self) -> None:
        if not bool(getattr(self.cfg, "support_ai_enabled", True)):
            raise _http_error(503, "SUPPORT_AI_DISABLED", "The support assistant is currently unavailable. Please create a support ticket instead.")

    async def _ensure_runtime_enabled(self) -> None:
        """AC-2: the AI Control Center master / Support AI switch blocks new assistant requests."""
        self._ensure_enabled()
        from app.services.ai.control import runtime_block

        if runtime_block(await self.gateway.control_config(), FEATURE_SUPPORT_AI):
            raise _http_error(503, "SUPPORT_AI_DISABLED", "The support assistant is currently unavailable. Please create a support ticket instead.")

    async def _daily_message_limit(self, user_id: str) -> int:
        ent = await self._entitlements(self.db, user_id)
        features = getattr(ent, "features", None) or {}
        if not bool(features.get("support_ai_access", False)):
            raise _http_error(403, "SUPPORT_AI_NOT_INCLUDED", "The support assistant is not included in your plan. You can still create a support ticket.")
        limit = int(features.get("support_ai_daily_messages") or 0)
        if limit <= 0:
            raise _http_error(403, "SUPPORT_AI_NOT_INCLUDED", "The support assistant is not included in your plan. You can still create a support ticket.")
        return limit

    async def _monthly_message_limit(self, user_id: str) -> Optional[int]:
        """Monthly cap from Pricing Master (``monthly_support_ai_messages``); None = not configured.

        Loaders that predate AC-1 (tests, older callers) may not send the key: no monthly cap then,
        exactly the previous behaviour. Real entitlements always resolve it (default 30 x daily).
        """
        ent = await self._entitlements(self.db, user_id)
        features = getattr(ent, "features", None) or {}
        if "monthly_support_ai_messages" not in features:
            return None
        return max(int(features.get("monthly_support_ai_messages") or 0), 0)

    async def _usage_this_month(self, user_id: str) -> int:
        since = _month_start(_utcnow())
        return int(
            (
                await self.db.execute(
                    select(func.count()).select_from(SupportAIMessage).where(
                        SupportAIMessage.user_id == _uid(user_id),
                        SupportAIMessage.role == SupportAIMessageRole.USER,
                        SupportAIMessage.created_at >= since,
                    )
                )
            ).scalar()
            or 0
        )

    async def _usage_today(self, user_id: str) -> tuple[int, int]:
        """(user messages sent today, provider tokens used today) for this user, from durable rows."""
        since = _day_start(_utcnow())
        owner = SupportAIMessage.user_id == _uid(user_id)
        sent = (
            await self.db.execute(
                select(func.count()).select_from(SupportAIMessage).where(owner, SupportAIMessage.role == SupportAIMessageRole.USER, SupportAIMessage.created_at >= since)
            )
        ).scalar() or 0
        tokens = (
            await self.db.execute(
                select(func.coalesce(func.sum(SupportAIMessage.input_tokens + SupportAIMessage.output_tokens), 0)).where(owner, SupportAIMessage.created_at >= since)
            )
        ).scalar() or 0
        return int(sent), int(tokens)

    async def _enforce_message_quota(self, user_id: str) -> None:
        per_minute = rate_limit.Limit("support_ai_msg", int(self.cfg.support_ai_per_minute_limit), 60)
        await rate_limit.enforce(per_minute, str(user_id), detail="You're sending messages too quickly. Please wait a moment.")
        daily_limit = await self._daily_message_limit(user_id)
        # Serialise this user's quota check with the commit of their message row (the lock is
        # released at that commit), so parallel requests cannot both pass the daily/monthly cap.
        if self.db.get_bind().dialect.name == "postgresql":
            await self.db.execute(sql_text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"support-ai-quota:{user_id}"})
        sent, tokens = await self._usage_today(user_id)
        if sent >= daily_limit:
            raise _http_error(429, "SUPPORT_AI_DAILY_LIMIT", f"You've reached today's limit of {daily_limit} assistant messages. You can still create a support ticket.")
        monthly_limit = await self._monthly_message_limit(user_id)
        if monthly_limit is not None and await self._usage_this_month(user_id) >= monthly_limit:
            raise _http_error(429, "SUPPORT_AI_MONTHLY_LIMIT", f"You've reached this month's limit of {monthly_limit} assistant messages. You can still create a support ticket.")
        if tokens >= int(self.cfg.support_ai_daily_token_budget):
            raise _http_error(429, "SUPPORT_AI_TOKEN_BUDGET", "You've reached today's assistant usage limit. You can still create a support ticket.")

    # ---- ownership ---------------------------------------------------

    async def get_owned_conversation(self, conversation_id: UUID, user_id: str, *, for_update: bool = False) -> SupportAIConversation:
        stmt = select(SupportAIConversation).where(
            SupportAIConversation.id == conversation_id,
            SupportAIConversation.user_id == _uid(user_id),
        )
        if for_update:
            stmt = stmt.with_for_update()
        conv = (await self.db.execute(stmt)).scalar_one_or_none()
        if conv is None:
            # Same response whether it doesn't exist or belongs to someone else.
            raise _http_error(404, "CONVERSATION_NOT_FOUND", "Conversation not found")
        return conv

    async def list_messages(self, conv: SupportAIConversation) -> list[SupportAIMessage]:
        rows = await self.db.execute(
            select(SupportAIMessage)
            .where(SupportAIMessage.conversation_id == conv.id, SupportAIMessage.user_id == _uid(conv.user_id))
            .order_by(SupportAIMessage.created_at, SupportAIMessage.id)
        )
        return list(rows.scalars().all())

    async def list_conversations(self, user_id: str, *, skip: int, limit: int) -> tuple[list[SupportAIConversation], int]:
        owner = SupportAIConversation.user_id == _uid(user_id)
        total = (await self.db.execute(select(func.count()).select_from(SupportAIConversation).where(owner))).scalar() or 0
        rows = await self.db.execute(
            select(SupportAIConversation).where(owner).order_by(SupportAIConversation.last_message_at.desc()).offset(skip).limit(limit)
        )
        return list(rows.scalars().all()), int(total)

    # ---- conversations -----------------------------------------------

    async def create_conversation(self, user_id: str, *, title: Optional[str] = None) -> SupportAIConversation:
        await self._ensure_runtime_enabled()
        await self._daily_message_limit(user_id)  # entitlement check
        since = _day_start(_utcnow())
        created_today = (
            await self.db.execute(
                select(func.count()).select_from(SupportAIConversation).where(
                    SupportAIConversation.user_id == _uid(user_id), SupportAIConversation.created_at >= since
                )
            )
        ).scalar() or 0
        if int(created_today) >= int(self.cfg.support_ai_max_conversations_per_day):
            raise _http_error(429, "SUPPORT_AI_CONVERSATION_LIMIT", "You've started the maximum number of assistant conversations for today.")
        clean_title = None
        if title:
            try:
                clean_title, _ = guardrails.redact_sensitive(guardrails.clean_user_text(title, 120))
            except guardrails.InputRejected:
                clean_title = None
        conv = SupportAIConversation(
            user_id=_uid(user_id),
            title=(clean_title or "Support conversation")[:120],
            status=SupportAIConversationStatus.ACTIVE,
            message_count=0,
            last_message_at=_utcnow(),
        )
        self.db.add(conv)
        await self.db.flush()
        return conv

    async def delete_conversation(self, conversation_id: UUID, user_id: str) -> None:
        conv = await self.get_owned_conversation(conversation_id, user_id)
        await self.db.execute(delete(SupportAIMessage).where(SupportAIMessage.conversation_id == conv.id))
        await self.db.execute(delete(SupportAIConversation).where(SupportAIConversation.id == conv.id))
        await self.db.commit()

    # ---- messaging ---------------------------------------------------

    async def send_message(self, conversation_id: UUID, user_id: str, raw_text: str) -> dict[str, Any]:
        await self._ensure_runtime_enabled()
        try:
            text = guardrails.clean_user_text(raw_text, int(self.cfg.support_ai_max_input_chars))
        except guardrails.InputRejected as exc:
            raise _http_error(422, exc.code, str(exc))
        conv = await self.get_owned_conversation(conversation_id, user_id)
        if conv.status == SupportAIConversationStatus.CLOSED:
            raise _http_error(409, "CONVERSATION_CLOSED", "This conversation is closed. Please start a new one.")
        if int(conv.message_count or 0) + 2 > int(self.cfg.support_ai_max_messages_per_conversation):
            raise _http_error(409, "CONVERSATION_FULL", "This conversation has reached its message limit. Please start a new one.")
        await self._enforce_message_quota(user_id)

        stored_text, redacted = guardrails.redact_sensitive(text)
        history = await self.list_messages(conv)
        user_msg_id = uuid.uuid4()
        user_msg = SupportAIMessage(
            id=user_msg_id, conversation_id=conv.id, user_id=conv.user_id, role=SupportAIMessageRole.USER, content=stored_text, created_at=_utcnow()
        )
        self.db.add(user_msg)
        if int(conv.message_count or 0) == 0 and conv.title == "Support conversation":
            conv.title = (stored_text.splitlines()[0][:80] or "Support conversation")
        conv.message_count = int(conv.message_count or 0) + 1
        conv.last_message_at = _utcnow()
        conv_id = conv.id
        # Persist the question before the (slow) provider call; no transaction is held open over it.
        await self.db.commit()

        answer = await self._answer(stored_text, history, conv_id=conv_id, user_id=user_id, request_id=str(user_msg_id))
        if redacted:
            answer.text = (
                "Note: I removed what looked like a password, code, key or card number from your message. "
                "Never share these with anyone, including support.\n\n" + answer.text
            )

        conv = await self.get_owned_conversation(conv_id, user_id)
        assistant_msg = SupportAIMessage(
            conversation_id=conv.id,
            user_id=conv.user_id,
            role=SupportAIMessageRole.ASSISTANT,
            content=answer.text,
            sources=answer.sources,
            outcome=answer.outcome,
            provider=answer.provider,
            model=answer.model,
            input_tokens=answer.input_tokens,
            output_tokens=answer.output_tokens,
            latency_ms=answer.latency_ms,
            created_at=_utcnow(),
        )
        self.db.add(assistant_msg)
        conv.message_count = int(conv.message_count or 0) + 1
        conv.last_message_at = _utcnow()
        await self.db.commit()
        for obj in (conv, user_msg, assistant_msg):
            await self.db.refresh(obj)
        self._log_usage(user_id, conv_id, answer, redacted)
        return {
            "conversation": conversation_payload(conv),
            "user_message": message_payload(user_msg),
            "assistant_message": message_payload(assistant_msg),
            "escalation": {
                "suggested": answer.escalation_suggested,
                "available": conv.escalated_ticket_id is None,
                "requires_consent": True,
            },
        }

    async def _answer(self, question: str, history: list[SupportAIMessage], *, conv_id: Any, user_id: str, request_id: Optional[str] = None) -> AnswerOutcome:
        refusal = guardrails.check_disallowed(question)
        if refusal is not None:
            return AnswerOutcome(
                text=f"{refusal.message} If you need help with your account, I can pass this conversation to our support team.",
                outcome=SupportAIOutcome.BLOCKED,
                sources=[],
            )

        # Retrieval uses the current question plus the previous user turn for follow-ups.
        previous_user = next((m.content for m in reversed(history) if m.role == SupportAIMessageRole.USER), "")
        hits = self.kb.search(question, top_k=TOP_K_SOURCES)
        if previous_user and (not hits or hits[0].score < float(self.cfg.support_ai_min_retrieval_score)):
            hits = self.kb.search(f"{previous_user}\n{question}", top_k=TOP_K_SOURCES)
        threshold = float(self.cfg.support_ai_min_retrieval_score)
        relevant = [h for h in hits if h.score >= threshold]
        if not relevant:
            return self._fallback(SupportAIOutcome.NO_EVIDENCE, hits)

        if not self.router.available:
            return self._fallback(SupportAIOutcome.PROVIDER_ERROR, relevant)

        labelled = [(f"S{i + 1}", hit) for i, hit in enumerate(relevant)]
        request = CompletionRequest(
            system=guardrails.SYSTEM_PROMPT,
            messages=self._history_messages(history)
            + [ChatMessage("user", guardrails.build_grounded_user_turn(question, [(label, h.article.title, h.article.body) for label, h in labelled]))],
            max_output_tokens=int(self.cfg.support_ai_max_output_tokens),
            temperature=0.1,
        )
        try:
            reservation = await self.gateway.reserve(
                FEATURE_SUPPORT_AI, user_id, idempotency_key=f"message:{request_id or uuid.uuid4()}",
                input_chars=len(request.system) + sum(len(m.content) for m in request.messages), enforce_entitlement=False,
            )
        except HTTPException as exc:
            # e.g. 402 when an admin prices Support AI and the user is out of credits: still help
            # with the matching knowledge-base articles, without calling the provider.
            logger.info("support_ai.not_reserved user=%s conversation=%s status=%s", user_ref(user_id), conv_id, exc.status_code)
            return self._fallback(SupportAIOutcome.PROVIDER_ERROR, relevant)
        started = time.monotonic()
        try:
            result = await self.gateway.call(reservation, request)  # AC-2 routed provider + token limits
        except (AllProvidersFailed, AIRequestRejected) as exc:
            errors = [str(e) for e in getattr(exc, "errors", [])] or [getattr(exc, "code", "rejected")]
            logger.warning(
                "support_ai.provider_failed user=%s conversation=%s errors=%s latency_ms=%d",
                user_ref(user_id), conv_id, errors, int((time.monotonic() - started) * 1000),
            )
            kind = exc.error_kind if isinstance(exc, AllProvidersFailed) else exc.code.lower()
            await self.gateway.fail(reservation, kind, attempts=len(getattr(exc, "errors", [])))
            return self._fallback(SupportAIOutcome.PROVIDER_ERROR, relevant)
        await self.gateway.complete(reservation, result)

        usage = dict(provider=result.provider, model=result.model, input_tokens=result.input_tokens, output_tokens=result.output_tokens, latency_ms=result.latency_ms)
        if guardrails.is_no_answer(result.text):
            fb = self._fallback(SupportAIOutcome.MODEL_DECLINED, relevant)
            for key, value in usage.items():
                setattr(fb, key, value)
            return fb
        text, cited = guardrails.sanitize_output(result.text, [label for label, _ in labelled], self._allowed_hosts())
        if not text:
            fb = self._fallback(SupportAIOutcome.MODEL_DECLINED, relevant)
            for key, value in usage.items():
                setattr(fb, key, value)
            return fb
        by_label = dict(labelled)
        used = [by_label[label] for label in cited] or [h for _, h in labelled[:2]]
        sources = [dict(h.article.reference(), label=label) for label, h in labelled if h in used]
        return AnswerOutcome(text=text, outcome=SupportAIOutcome.ANSWERED, sources=sources, **usage)

    def _history_messages(self, history: list[SupportAIMessage]) -> list[ChatMessage]:
        turns = int(self.cfg.support_ai_history_turns)
        if turns <= 0:
            return []
        recent = [m for m in history if m.role in (SupportAIMessageRole.USER, SupportAIMessageRole.ASSISTANT)][-turns:]
        messages: list[ChatMessage] = []
        for m in recent:
            content = m.content[:HISTORY_MESSAGE_CHARS]
            if m.role == SupportAIMessageRole.USER:
                content = f"<user_message>\n{guardrails.neutralize(content)}\n</user_message>"
            role = "user" if m.role == SupportAIMessageRole.USER else "assistant"
            if messages and messages[-1].role == role:  # providers require alternating roles
                messages[-1] = ChatMessage(role, messages[-1].content + "\n\n" + content)
            else:
                messages.append(ChatMessage(role, content))
        while messages and messages[0].role != "user":
            messages.pop(0)
        if messages and messages[-1].role == "user":
            # The grounded turn that follows is also "user": keep roles alternating.
            messages.append(ChatMessage("assistant", "(no reply)"))
        return messages

    def _allowed_hosts(self) -> list[str]:
        hosts = []
        for url in (getattr(self.cfg, "frontend_url", ""), getattr(self.cfg, "base_url", "")):
            host = urlparse(str(url or "")).hostname
            if host:
                hosts.append(host)
        return hosts

    def _fallback(self, outcome: str, hits: list[SearchHit]) -> AnswerOutcome:
        suggestions = [h for h in hits[:3] if h.score > 0]
        if outcome == SupportAIOutcome.PROVIDER_ERROR:
            lead = "The assistant is temporarily unavailable, but these help articles look related to your question:"
            none = "The assistant is temporarily unavailable."
        else:
            lead = "I couldn't find a reliable answer to that in the AlgoAgentX help articles. These may be related:"
            none = "I couldn't find a reliable answer to that in the AlgoAgentX help articles."
        lines = [lead if suggestions else none]
        lines += [f"- {h.article.title}" for h in suggestions]
        lines.append(
            "\nIf this doesn't solve it, I can pass this conversation to our support team as a support ticket. "
            "Nothing is shared until you confirm."
        )
        return AnswerOutcome(text="\n".join(lines), outcome=outcome, sources=[h.article.reference() for h in suggestions])

    def _log_usage(self, user_id: str, conv_id: Any, answer: AnswerOutcome, redacted: list[str]) -> None:
        # Metadata only: never the question, the answer or the retrieved text.
        logger.info(
            "support_ai.usage user=%s conversation=%s outcome=%s provider=%s model=%s tokens_in=%d tokens_out=%d latency_ms=%s sources=%d redacted=%s",
            user_ref(user_id), conv_id, answer.outcome, answer.provider, answer.model,
            answer.input_tokens, answer.output_tokens, answer.latency_ms, len(answer.sources), ",".join(redacted) or "-",
        )

    # ---- status & feedback -------------------------------------------

    async def status(self, user_id: str) -> dict[str, Any]:
        """Read-only availability and today's quota (never calls a provider)."""
        enabled = bool(getattr(self.cfg, "support_ai_enabled", True))
        if enabled:
            from app.services.ai.control import runtime_block

            enabled = runtime_block(await self.gateway.control_config(), FEATURE_SUPPORT_AI) is None
        data: dict[str, Any] = {
            "enabled": enabled,
            "access": False,
            "daily_limit": 0,
            "used_today": 0,
            "remaining_today": 0,
            "max_input_chars": int(self.cfg.support_ai_max_input_chars),
            "ai_available": self.router.available,
            "reason": None,
        }
        if not enabled:
            data["reason"] = "SUPPORT_AI_DISABLED"
            return data
        try:
            limit = await self._daily_message_limit(user_id)
        except HTTPException as exc:
            data["reason"] = (exc.detail or {}).get("code") if isinstance(exc.detail, dict) else "SUPPORT_AI_NOT_INCLUDED"
            return data
        sent, tokens = await self._usage_today(user_id)
        remaining = max(0, limit - sent)
        monthly_limit = await self._monthly_message_limit(user_id)
        used_month = await self._usage_this_month(user_id) if monthly_limit is not None else None
        monthly_remaining = max(0, monthly_limit - used_month) if monthly_limit is not None else None
        if tokens >= int(self.cfg.support_ai_daily_token_budget):
            remaining = 0
            data["reason"] = "SUPPORT_AI_TOKEN_BUDGET"
        elif remaining == 0:
            data["reason"] = "SUPPORT_AI_DAILY_LIMIT"
        elif monthly_remaining == 0:
            remaining = 0
            data["reason"] = "SUPPORT_AI_MONTHLY_LIMIT"
        data.update(access=True, daily_limit=limit, used_today=sent, remaining_today=remaining,
                    monthly_limit=monthly_limit, used_this_month=used_month, remaining_this_month=monthly_remaining)
        return data

    async def set_feedback(self, conversation_id: UUID, message_id: UUID, user_id: str, rating: Optional[str]) -> dict[str, Any]:
        if rating is not None and rating not in SupportAIFeedback.VALUES:
            raise _http_error(422, "INVALID_FEEDBACK", "Feedback must be 'helpful', 'not_helpful' or null.")
        conv = await self.get_owned_conversation(conversation_id, user_id)
        msg = (
            await self.db.execute(
                select(SupportAIMessage).where(
                    SupportAIMessage.id == message_id,
                    SupportAIMessage.conversation_id == conv.id,
                    SupportAIMessage.user_id == _uid(user_id),
                    SupportAIMessage.role == SupportAIMessageRole.ASSISTANT,
                )
            )
        ).scalar_one_or_none()
        if msg is None:
            raise _http_error(404, "MESSAGE_NOT_FOUND", "Message not found")
        msg.feedback = rating
        msg.feedback_at = _utcnow() if rating else None
        await self.db.commit()
        await self.db.refresh(msg)
        logger.info("support_ai.feedback user=%s conversation=%s outcome=%s rating=%s", user_ref(user_id), conv.id, msg.outcome, rating or "-")
        return message_payload(msg)

    # ---- escalation --------------------------------------------------

    async def escalation_preview(self, conversation_id: UUID, user_id: str) -> dict[str, Any]:
        """Exactly what escalation would share, for the confirmation dialog."""
        conv = await self.get_owned_conversation(conversation_id, user_id)
        summary = build_escalation_summary(conv, await self.list_messages(conv))
        return {
            "conversation_id": str(conv.id),
            "already_escalated": conv.escalated_ticket_id is not None,
            "ticket_id": str(conv.escalated_ticket_id) if conv.escalated_ticket_id else None,
            "suggested_subject": _clip(f"Assistant: {conv.title}", 255),
            "summary": summary,
        }

    async def escalate(
        self,
        conversation_id: UUID,
        user_id: str,
        *,
        consent: bool,
        subject: Optional[str],
        note: Optional[str],
        include_transcript: bool,
        category: Optional[str] = None,
    ) -> dict[str, Any]:
        """Create a SupportTicket from this conversation. Only with explicit user consent."""
        if consent is not True:
            raise _http_error(422, "CONSENT_REQUIRED", "Please confirm that this conversation may be shared with the support team.")
        conv = await self.get_owned_conversation(conversation_id, user_id, for_update=True)
        if conv.escalated_ticket_id:
            return {"ticket_id": str(conv.escalated_ticket_id), "created": False, "conversation": conversation_payload(conv)}
        await rate_limit.enforce(ESCALATION_PER_HOUR, str(user_id), detail="Too many support tickets created from the assistant. Please try again later.")

        from app.db.models.support_tickets import SupportTicket, SupportTicketMessage
        from app.schemas.support_tickets import TicketCategory, TicketPriority, TicketStatus

        try:
            clean_subject = guardrails.redact_sensitive(guardrails.clean_user_text(subject, 255))[0] if subject else None
        except guardrails.InputRejected:
            clean_subject = None
        try:
            clean_note = guardrails.redact_sensitive(guardrails.clean_user_text(note, int(self.cfg.support_ai_max_input_chars)))[0] if note else ""
        except guardrails.InputRejected as exc:
            raise _http_error(422, exc.code, str(exc))

        ticket_category = TicketCategory.ASK_AI.value
        if category:
            if category not in {c.value for c in TicketCategory}:
                raise _http_error(422, "INVALID_CATEGORY", "Unknown ticket category.")
            ticket_category = category

        parts: list[str] = []
        if clean_note:
            parts.append(clean_note)
        if include_transcript:
            # A concise summary (not the full transcript) is shared, with the user's consent.
            summary = build_escalation_summary(conv, await self.list_messages(conv))
            if summary:
                parts.append("--- Shared from the Support Assistant with the user's consent ---\n" + summary)
        body = "\n\n".join(parts).strip() or "Escalated from the Support Assistant (no conversation summary shared)."

        priority = TicketPriority.MEDIUM.value
        try:
            ent = await self._entitlements(self.db, user_id)
            if (getattr(ent, "features", None) or {}).get("support_level") in {"priority", "dedicated"}:
                priority = TicketPriority.HIGH.value
        except Exception:
            pass

        now = _utcnow()
        ticket = SupportTicket(
            user_id=conv.user_id,
            subject=(clean_subject or f"Assistant: {conv.title}")[:255],
            category=ticket_category,
            priority=priority,
            status=TicketStatus.OPEN.value,
            message=body,
            last_reply_by="user",
            last_reply_at=now,
        )
        self.db.add(ticket)
        await self.db.flush()
        self.db.add(SupportTicketMessage(ticket_id=ticket.id, sender_id=conv.user_id, sender_role="user", message=body))
        conv.escalated_ticket_id = ticket.id
        conv.status = SupportAIConversationStatus.ESCALATED
        ticket_id, subject_out = ticket.id, ticket.subject
        await self.db.commit()

        # Same admin notification path as tickets created on the Support Tickets page.
        try:
            from app.api.v1.support_tickets import _commit_notifications_safely, _notify_admins

            await _notify_admins(self.db, "New support ticket", f"New ticket (from assistant): {subject_out}", ticket_id)
            await _commit_notifications_safely(self.db)
        except Exception:
            logger.warning("support_ai.escalation_notify_failed ticket=%s", ticket_id)
        logger.info("support_ai.escalated user=%s conversation=%s ticket=%s transcript=%s", user_ref(user_id), conversation_id, ticket_id, include_transcript)
        conv = await self.get_owned_conversation(conversation_id, user_id)
        await self.db.refresh(conv)
        return {"ticket_id": str(ticket_id), "created": True, "conversation": conversation_payload(conv)}


# ------------------------------------------------------------------ retention

async def purge_expired_conversations(db: AsyncSession, *, retention_days: int, now: Optional[datetime] = None, batch_size: int = 500) -> int:
    """Delete conversations (and their messages) idle for longer than ``retention_days``."""
    cutoff = (now or _utcnow()) - timedelta(days=int(retention_days))
    total = 0
    while True:
        ids = list(
            (
                await db.execute(
                    select(SupportAIConversation.id).where(SupportAIConversation.last_message_at < cutoff).limit(batch_size)
                )
            ).scalars().all()
        )
        if not ids:
            break
        await db.execute(delete(SupportAIMessage).where(SupportAIMessage.conversation_id.in_(ids)))
        await db.execute(delete(SupportAIConversation).where(SupportAIConversation.id.in_(ids)))
        await db.commit()
        total += len(ids)
        if len(ids) < batch_size:
            break
    if total:
        logger.info("support_ai.retention_purged conversations=%d retention_days=%d", total, retention_days)
    return total

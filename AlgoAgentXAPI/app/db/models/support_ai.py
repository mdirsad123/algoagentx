"""Support AI assistant conversations (Phase 6).

Private to the owning user: every query must filter on ``user_id``. Rows are deleted with the
user account (FK ON DELETE CASCADE) and purged after ``SUPPORT_AI_RETENTION_DAYS`` of
inactivity by the ``support_ai_retention_purge`` beat task. These rows are never used as a
knowledge base or training corpus.
"""
from __future__ import annotations

import uuid

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from ..base import Base


class SupportAIConversationStatus:
    ACTIVE = "active"
    ESCALATED = "escalated"
    CLOSED = "closed"


class SupportAIMessageRole:
    USER = "user"
    ASSISTANT = "assistant"


class SupportAIFeedback:
    HELPFUL = "helpful"
    NOT_HELPFUL = "not_helpful"
    VALUES = (HELPFUL, NOT_HELPFUL)


class SupportAIOutcome:
    """How an assistant message was produced (also used for usage reporting)."""

    ANSWERED = "answered"              # provider answer grounded in retrieved sources
    NO_EVIDENCE = "no_evidence"        # retrieval found nothing reliable; provider not called
    MODEL_DECLINED = "model_declined"  # provider said the sources do not answer the question
    PROVIDER_ERROR = "provider_error"  # every configured provider failed / none configured
    BLOCKED = "blocked"                # request refused by a safety rule (e.g. account actions)


class SupportAIConversation(Base):
    __tablename__ = "support_ai_conversations"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String(120), nullable=False, default="Support conversation", server_default="Support conversation")
    status = Column(String(20), nullable=False, default=SupportAIConversationStatus.ACTIVE, server_default=SupportAIConversationStatus.ACTIVE)
    escalated_ticket_id = Column(PGUUID(as_uuid=True), ForeignKey("support_tickets.id", ondelete="SET NULL"), nullable=True)
    message_count = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    last_message_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)

    messages = relationship(
        "SupportAIMessage",
        back_populates="conversation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="SupportAIMessage.created_at",
    )

    __table_args__ = (Index("ix_support_ai_conversations_user_last", "user_id", "last_message_at"),)


class SupportAIMessage(Base):
    __tablename__ = "support_ai_messages"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id = Column(PGUUID(as_uuid=True), ForeignKey("support_ai_conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    # Denormalised owner: ownership checks and per-user quotas never need a join.
    user_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    role = Column(String(20), nullable=False)
    content = Column(Text, nullable=False)
    # [{"id": "...", "title": "...", "url": "..."}] - knowledge-base references only.
    sources = Column(JSON, nullable=True)
    outcome = Column(String(30), nullable=True)
    provider = Column(String(30), nullable=True)
    model = Column(String(80), nullable=True)
    input_tokens = Column(Integer, nullable=False, default=0, server_default="0")
    output_tokens = Column(Integer, nullable=False, default=0, server_default="0")
    latency_ms = Column(Integer, nullable=True)
    # User rating of an assistant answer: "helpful" | "not_helpful" | NULL.
    feedback = Column(String(20), nullable=True)
    feedback_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    conversation = relationship("SupportAIConversation", back_populates="messages")

    __table_args__ = (Index("ix_support_ai_messages_user_created", "user_id", "created_at"),)

"""Admin Support Copilot (AS-3) persistence: non-secret settings and content-free usage records.

* ``admin_ai_settings`` holds one JSON row of NON-SECRET configuration (provider choice, models,
  limits, model pricing, permissions). Provider API keys are never stored here: they are read
  only from the backend environment (``OPENAI_API_KEY`` / ``ANTHROPIC_API_KEY`` / ``COHERE_API_KEY``).
* ``admin_copilot_usage`` has one row per Copilot request: who, which ticket, which operation,
  provider/model, tokens, latency, outcome and an estimated cost. It stores no prompt, no
  completion, no ticket text and no keys. Rows survive admin/ticket deletion with the reference
  nulled (cost history stays correct) and are purged after the configured retention period.
"""
from __future__ import annotations

import uuid

from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.sql import func

from ..base import Base


class CopilotUsageStatus:
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    # Provider answered (tokens were used) but the reply failed validation.
    INVALID_OUTPUT = "invalid_output"


class AdminAISettings(Base):
    __tablename__ = "admin_ai_settings"

    id = Column(String(32), primary_key=True, default="global")
    data = Column(JSON, nullable=False, default=dict)
    updated_by_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AdminCopilotUsage(Base):
    __tablename__ = "admin_copilot_usage"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    admin_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    ticket_id = Column(PGUUID(as_uuid=True), ForeignKey("support_tickets.id", ondelete="SET NULL"), nullable=True)
    operation = Column(String(40), nullable=False)
    status = Column(String(20), nullable=False, default=CopilotUsageStatus.PENDING)
    primary_provider = Column(String(30), nullable=True)
    provider = Column(String(30), nullable=True)
    model = Column(String(120), nullable=True)
    fallback_used = Column(Boolean, nullable=False, default=False)
    attempts = Column(Integer, nullable=False, default=0)
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    total_tokens = Column(Integer, nullable=False, default=0)
    usage_reported = Column(Boolean, nullable=False, default=False)
    latency_ms = Column(Integer, nullable=True)
    error_kind = Column(String(60), nullable=True)
    estimated_cost_usd = Column(Numeric(14, 6), nullable=True)
    # "estimated" (pricing configured + usage reported), "no_pricing", "usage_unavailable", or NULL (no call)
    cost_status = Column(String(20), nullable=True)
    prompt_version = Column(String(30), nullable=True)
    request_key = Column(String(64), nullable=False)
    # AS-4 quality signals. documentation_found / retrieved_articles describe retrieval only
    # (ids, titles, scores; never ticket text). draft_action / draft_edited are reported by the
    # admin's own client for reply drafts. response_snapshot is the REDACTED, capped generated
    # output kept for human quality review only; it is cleared after a short retention period
    # (ADMIN_COPILOT_RESPONSE_RETENTION_DAYS) and is never used for training.
    documentation_found = Column(Boolean, nullable=True)
    retrieved_articles = Column(JSON, nullable=True)
    draft_action = Column(String(20), nullable=True)
    draft_edited = Column(Boolean, nullable=True)
    response_snapshot = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_admin_copilot_usage_created", "created_at"),
        Index("ix_admin_copilot_usage_admin_created", "admin_id", "created_at"),
        Index("ix_admin_copilot_usage_ticket_created", "ticket_id", "created_at"),
        Index("ix_admin_copilot_usage_request_key", "request_key"),
    )

"""Content-free AI usage log shared by every AI feature (Phase 3).

One row per AI request that reached the provider layer. It records who used which feature,
which provider/model answered, normalised token usage, latency, outcome and credits charged.
It deliberately stores NO prompt or completion text (only character counts), no API keys and
no raw provider error bodies. Rows are deleted with the user account (FK ON DELETE CASCADE).

``status`` lifecycle: ``pending`` (reserved, counts toward the daily limit) -> ``success`` or
``failed`` (failed requests are refunded and do not count toward the daily limit).
"""
from __future__ import annotations

import uuid

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.sql import func

from ..base import Base


class AIUsageStatus:
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"


class AIUsageLog(Base):
    __tablename__ = "ai_usage_logs"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    feature = Column(String(50), nullable=False)
    status = Column(String(20), nullable=False, default=AIUsageStatus.PENDING)
    provider = Column(String(30), nullable=True)
    model = Column(String(120), nullable=True)
    error_kind = Column(String(60), nullable=True)
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    latency_ms = Column(Integer, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    fallback_used = Column(Boolean, nullable=False, default=False)
    input_chars = Column(Integer, nullable=False, default=0)
    output_chars = Column(Integer, nullable=False, default=0)
    credits_charged = Column(Integer, nullable=False, default=0)
    # Deterministic per (user, feature, idempotency key); also the job_status id used for credits.
    request_key = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_ai_usage_logs_user_feature_created", "user_id", "feature", "created_at"),
        Index("ix_ai_usage_logs_request_key", "request_key"),
        Index("ix_ai_usage_logs_created", "created_at"),
    )

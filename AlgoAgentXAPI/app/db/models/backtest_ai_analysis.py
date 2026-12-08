"""Persistent AI analysis of one completed standard backtest (Phase 4).

Kept separate from ``performance_metrics.professional_summary``: the deterministic report is never
touched. A row records which provider/model produced the analysis, the prompt version, a SHA-256
fingerprint of the exact (content-free of secrets) input payload, the lifecycle status and the
validated structured analysis. Identical inputs are served from the latest completed row.

``status``: ``pending`` (one in flight per backtest, enforced by a partial unique index)
-> ``completed`` or ``failed``. Rows are deleted with the user account.

``backtest_id`` has no FK on purpose: ``performance_metrics.id`` is not the same column type in
every deployed schema (varchar vs uuid), and an analysis is harmless if its backtest is deleted
(ownership is re-checked against ``performance_metrics`` on every read).
"""
from __future__ import annotations

import uuid

from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.sql import func

from ..base import Base


class BacktestAIAnalysisStatus:
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class BacktestAIAnalysis(Base):
    __tablename__ = "backtest_ai_analyses"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(PGUUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    backtest_id = Column(String(64), nullable=False)
    status = Column(String(20), nullable=False, default=BacktestAIAnalysisStatus.PENDING)
    prompt_version = Column(String(40), nullable=False)
    input_fingerprint = Column(String(64), nullable=False)
    regenerated = Column(Boolean, nullable=False, default=False)
    provider = Column(String(30), nullable=True)
    model = Column(String(120), nullable=True)
    trade_count = Column(Integer, nullable=False, default=0)
    sample_size_level = Column(String(20), nullable=True)
    analysis = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    error_code = Column(String(60), nullable=True)
    credits_charged = Column(Integer, nullable=False, default=0)
    usage_log_id = Column(PGUUID(as_uuid=True), nullable=True)
    input_tokens = Column(Integer, nullable=True)
    output_tokens = Column(Integer, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_backtest_ai_analyses_user_backtest_created", "user_id", "backtest_id", "created_at"),
        Index("ix_backtest_ai_analyses_cache", "backtest_id", "prompt_version", "input_fingerprint", "status"),
        # At most one in-flight analysis per backtest: concurrent requests get a clean 409.
        Index(
            "uq_backtest_ai_analyses_one_pending",
            "backtest_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )

"""Independent live-trade notification outbox; not linked to PriceAlert."""
from __future__ import annotations

import uuid
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.sql import func
from ..base import Base


class LiveTradeNotificationSetting(Base):
    __tablename__ = "live_trade_notification_settings"

    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    telegram_enabled = Column(Boolean, nullable=False, server_default="false")
    enabled_at = Column(DateTime(timezone=True), nullable=True)
    # Durable discovery cursor. A disabled->enabled transition starts with new trades.
    last_discovered_at = Column(DateTime(timezone=True), nullable=True)
    last_discovered_order_id = Column(PG_UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class LiveTradeNotificationState(Base):
    __tablename__ = "live_trade_notification_states"
    __table_args__ = (Index("idx_live_trade_states_due", "next_check_at"),)

    signal_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_signals.id", ondelete="CASCADE"), primary_key=True)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    first_order_at = Column(DateTime(timezone=True), nullable=False)
    expected_account_ids = Column(JSONB, nullable=False)
    next_check_at = Column(DateTime(timezone=True), nullable=False)
    monitor_until = Column(DateTime(timezone=True), nullable=False)
    last_sent_signature = Column(String(64), nullable=True)
    revision = Column(Integer, nullable=False, server_default="0")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class LiveTradeNotificationEvent(Base):
    __tablename__ = "live_trade_notification_events"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_live_trade_notification_idempotency"),
        Index("idx_live_trade_notification_due", "status", "next_attempt_at"),
        Index("idx_live_trade_notification_signal", "signal_id", "created_at"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    signal_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_signals.id", ondelete="CASCADE"), nullable=False)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind = Column(String(30), nullable=False)
    idempotency_key = Column(String(180), nullable=False)
    signature = Column(String(64), nullable=False)
    payload = Column(JSONB, nullable=False)
    status = Column(String(25), nullable=False, server_default="PENDING")
    attempt = Column(Integer, nullable=False, server_default="0")
    requested_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    provider_message_id = Column(String(255), nullable=True)
    response_code = Column(Integer, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

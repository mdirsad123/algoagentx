"""Funded V1 Phase 4: durable account protection workflow (close all / cancel entries / verify flat).

One protection run per broker account at a time (partial unique index on the open statuses).
Every broker request is persisted as a FundedProtectionAction BEFORE it is sent, with a stable
idempotency key, so a crash or timeout leaves a record that is reconciled against a fresh broker
read before anything is sent again. Every row carries origin FUNDED_GUARD: these are never
strategy signals and never enter copy-trading fan-out.
"""
import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.sql import func, text

from ..base import Base

ORIGIN = "FUNDED_GUARD"

PROTECTION_STATUSES = (
    "PENDING",                  # created with the account lock; not yet worked
    "IN_PROGRESS",              # close/cancel requests sent or being reconciled
    "VERIFIED_FLAT",            # a fresh successful broker read showed nothing open (terminal)
    "MANUAL_ACTION_REQUIRED",   # retries exhausted or execution disabled; still re-verified periodically
    "UNSUPPORTED",              # provider has no verified close/cancel support; user must act
)
OPEN_PROTECTION_STATUSES = ("PENDING", "IN_PROGRESS", "MANUAL_ACTION_REQUIRED", "UNSUPPORTED")
ACTION_TYPES = ("CLOSE_POSITION", "CANCEL_ORDER")
ACTION_STATUSES = (
    "PENDING",    # persisted, not sent yet
    "SENDING",    # attempt recorded; request may or may not have left (crash window => reconcile)
    "SENT",       # broker acknowledged; awaiting a fresh read that shows it gone
    "AMBIGUOUS",  # timeout/transport error after send: outcome unknown, reconcile before resend
    "FAILED",     # definite rejection; retried with backoff while the object is still open
    "CONFIRMED",  # a fresh broker read no longer shows the position/order
)
_P_SQL = ", ".join(f"'{s}'" for s in PROTECTION_STATUSES)
_OPEN_SQL = ", ".join(f"'{s}'" for s in OPEN_PROTECTION_STATUSES)
_A_SQL = ", ".join(f"'{s}'" for s in ACTION_STATUSES)
_T_SQL = ", ".join(f"'{s}'" for s in ACTION_TYPES)


class FundedAccountProtection(Base):
    __tablename__ = "funded_account_protections"
    __table_args__ = (
        Index("uq_funded_account_protections_open", "broker_account_id", unique=True,
              postgresql_where=text(f"status IN ({_OPEN_SQL})")),
        Index("idx_funded_account_protections_due", "status", "next_attempt_at"),
        Index("idx_funded_account_protections_state", "account_state_id", "created_at"),
        CheckConstraint(f"status IN ({_P_SQL})", name="ck_funded_account_protections_status"),
        CheckConstraint(f"origin = '{ORIGIN}'", name="ck_funded_account_protections_origin"),
        CheckConstraint("status <> 'VERIFIED_FLAT' OR flat_verified_at IS NOT NULL",
                        name="ck_funded_account_protections_flat"),
        CheckConstraint("cycles >= 0", name="ck_funded_account_protections_cycles"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_state_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_broker_account_states.id", ondelete="CASCADE"),
                              nullable=False)
    broker_account_id = Column(PG_UUID(as_uuid=True), nullable=False)
    user_id = Column(PG_UUID(as_uuid=True), nullable=False)
    trigger = Column(String(40), nullable=False)          # PASS_READY | TARGET_REACHED | *_DRAWDOWN_BREACH
    trigger_reason = Column(Text, nullable=True)
    trigger_state_version = Column(BigInteger, nullable=False)
    origin = Column(String(20), nullable=False, server_default=ORIGIN)
    status = Column(String(30), nullable=False, server_default="PENDING")
    provider_code = Column(String(40), nullable=True)
    cycles = Column(Integer, nullable=False, server_default="0")
    failures = Column(Integer, nullable=False, server_default="0")   # consecutive failed cycles (backoff)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    lease_owner = Column(String(120), nullable=True)
    lease_until = Column(DateTime(timezone=True), nullable=True)
    last_cycle_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    manual_reason = Column(Text, nullable=True)
    positions_open = Column(Integer, nullable=True)
    entry_orders_open = Column(Integer, nullable=True)
    protective_orders_open = Column(Integer, nullable=True)
    flat_verified_at = Column(DateTime(timezone=True), nullable=True)
    flat_snapshot = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)


class FundedProtectionAction(Base):
    __tablename__ = "funded_protection_actions"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_funded_protection_actions_idempotency"),
        Index("idx_funded_protection_actions_run", "protection_id", "status"),
        CheckConstraint(f"status IN ({_A_SQL})", name="ck_funded_protection_actions_status"),
        CheckConstraint(f"action_type IN ({_T_SQL})", name="ck_funded_protection_actions_type"),
        CheckConstraint(f"origin = '{ORIGIN}'", name="ck_funded_protection_actions_origin"),
        CheckConstraint("attempts >= 0", name="ck_funded_protection_actions_attempts"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    protection_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_account_protections.id", ondelete="CASCADE"),
                           nullable=False)
    broker_account_id = Column(PG_UUID(as_uuid=True), nullable=False)
    action_type = Column(String(20), nullable=False)
    broker_ref = Column(String(100), nullable=False)
    order_class = Column(String(30), nullable=True)   # ENTRY | DANGLING_PROTECTIVE (cancels only)
    symbol = Column(String(100), nullable=True)
    side = Column(String(10), nullable=True)
    qty = Column(Numeric(18, 8), nullable=True)       # last requested quantity (partial closes re-request the rest)
    idempotency_key = Column(String(200), nullable=False)
    origin = Column(String(20), nullable=False, server_default=ORIGIN)
    status = Column(String(20), nullable=False, server_default="PENDING")
    attempts = Column(Integer, nullable=False, server_default="0")
    last_sent_at = Column(DateTime(timezone=True), nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    response = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

"""Funded V1 Phase 1C: account-wide risk reservation ledger and broker exposure.

PostgreSQL is authoritative. Every write happens while the account's
funded_broker_account_states row is locked (SELECT ... FOR UPDATE), so all deployments that share
one broker account draw on one budget and can never reserve the same remaining risk twice.
"""
import uuid

from sqlalchemy import (
    Boolean,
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

MONEY = Numeric(20, 8)
QTY = Numeric(18, 8)
PRICE = Numeric(18, 8)

RESERVATION_STATUSES = (
    "RESERVED",          # budget held; not yet sent to the broker
    "SUBMITTED",         # sent (and possibly acknowledged); unfilled part still held
    "UNKNOWN",           # submission outcome ambiguous (timeout etc.): held until reconciled
    "PARTIALLY_FILLED",  # filled part became exposure; unfilled part still held
    "FILLED",            # nothing left to fill (fully filled, or remainder cancelled after a fill)
    "RELEASED",          # broker-confirmed rejection/cancellation with no fill, or never submitted
    "CLOSED",            # every position from this reservation is closed
    "REJECTED",          # refused at reserve time (budget/unsafe); never held risk
)
ACTIVE_RESERVATION_STATUSES = ("RESERVED", "SUBMITTED", "UNKNOWN", "PARTIALLY_FILLED")
_STATUS_SQL = ", ".join(f"'{s}'" for s in RESERVATION_STATUSES)


class FundedRiskReservation(Base):
    __tablename__ = "funded_risk_reservations"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_funded_risk_reservations_idempotency"),
        Index("uq_funded_risk_reservations_broker_order", "broker_account_id", "broker_order_id", unique=True,
              postgresql_where=text("broker_order_id IS NOT NULL")),
        Index("idx_funded_risk_reservations_account_status", "account_state_id", "status"),
        Index("idx_funded_risk_reservations_deployment", "deployment_id", "created_at"),
        Index("idx_funded_risk_reservations_signal", "signal_id"),
        CheckConstraint(f"status IN ({_STATUS_SQL})", name="ck_funded_risk_reservations_status"),
        CheckConstraint("side IN ('LONG', 'SHORT')", name="ck_funded_risk_reservations_side"),
        CheckConstraint("requested_qty > 0 AND filled_qty >= 0 AND filled_qty <= requested_qty",
                        name="ck_funded_risk_reservations_qty"),
        CheckConstraint("approved_risk >= 0 AND (status = 'REJECTED' OR (requested_risk > 0 AND approved_risk <= requested_risk "
                        "AND entry_price IS NOT NULL AND stop_loss IS NOT NULL))",
                        name="ck_funded_risk_reservations_risk"),
        CheckConstraint("status <> 'REJECTED' OR approved_risk = 0", name="ck_funded_risk_reservations_rejected"),
        CheckConstraint("status <> 'RELEASED' OR (released_at IS NOT NULL AND filled_qty = 0)",
                        name="ck_funded_risk_reservations_released"),
        CheckConstraint("status NOT IN ('FILLED', 'CLOSED') OR filled_qty > 0", name="ck_funded_risk_reservations_filled"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_state_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_broker_account_states.id", ondelete="CASCADE"), nullable=False)
    broker_account_id = Column(PG_UUID(as_uuid=True), nullable=False)
    user_id = Column(PG_UUID(as_uuid=True), nullable=False)
    deployment_id = Column(PG_UUID(as_uuid=True), ForeignKey("strategy_deployments.id", ondelete="SET NULL"), nullable=True)
    signal_id = Column(PG_UUID(as_uuid=True), ForeignKey("live_signals.id", ondelete="SET NULL"), nullable=True)
    order_intent_key = Column(String(160), nullable=False)
    idempotency_key = Column(String(160), nullable=False)
    symbol = Column(String(100), nullable=False)
    side = Column(String(10), nullable=False)
    quantity_unit = Column(String(20), nullable=False)
    requested_qty = Column(QTY, nullable=False)
    filled_qty = Column(QTY, nullable=False, server_default="0")
    entry_price = Column(PRICE, nullable=True)   # NULL only on REJECTED records
    stop_loss = Column(PRICE, nullable=True)     # NULL only on REJECTED records (unknown stop)
    requested_risk = Column(MONEY, nullable=True)  # NULL only on REJECTED records (risk not valued)
    approved_risk = Column(MONEY, nullable=False, server_default="0")
    currency = Column(String(12), nullable=False)
    risk_basis = Column(JSONB, nullable=False, server_default="{}")
    status = Column(String(30), nullable=False, server_default="RESERVED")
    status_reason = Column(Text, nullable=True)
    broker_order_id = Column(String(255), nullable=True)
    broker_position_id = Column(String(255), nullable=True)
    reserved_at = Column(DateTime(timezone=True), nullable=True)
    submitted_at = Column(DateTime(timezone=True), nullable=True)
    acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    unknown_at = Column(DateTime(timezone=True), nullable=True)
    first_fill_at = Column(DateTime(timezone=True), nullable=True)
    filled_at = Column(DateTime(timezone=True), nullable=True)
    released_at = Column(DateTime(timezone=True), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    last_broker_event_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class FundedAccountExposure(Base):
    """One broker-visible open position or pending entry order on a funded account.

    Covers every deployment on the account and positions opened outside the platform.
    counted_risk is what this row adds to the account's committed risk: 0 for a pending order
    that an active reservation already covers (never counted twice).
    """

    __tablename__ = "funded_account_exposures"
    __table_args__ = (
        UniqueConstraint("broker_account_id", "kind", "broker_ref", name="uq_funded_account_exposures_ref"),
        Index("idx_funded_account_exposures_account_status", "account_state_id", "status"),
        Index("idx_funded_account_exposures_reservation", "reservation_id"),
        CheckConstraint("kind IN ('POSITION', 'ORDER')", name="ck_funded_account_exposures_kind"),
        CheckConstraint("side IN ('LONG', 'SHORT')", name="ck_funded_account_exposures_side"),
        CheckConstraint("status IN ('OPEN', 'CLOSED')", name="ck_funded_account_exposures_status"),
        CheckConstraint("risk_status IN ('KNOWN', 'UNKNOWN')", name="ck_funded_account_exposures_risk_status"),
        CheckConstraint("risk_status = 'UNKNOWN' OR downside_risk IS NOT NULL", name="ck_funded_account_exposures_known"),
        CheckConstraint("risk_status = 'KNOWN' OR unknown_reason IS NOT NULL", name="ck_funded_account_exposures_unknown"),
        CheckConstraint("counted_risk >= 0 AND (downside_risk IS NULL OR downside_risk >= 0)", name="ck_funded_account_exposures_risk"),
        CheckConstraint("status <> 'CLOSED' OR closed_at IS NOT NULL", name="ck_funded_account_exposures_closed"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_state_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_broker_account_states.id", ondelete="CASCADE"), nullable=False)
    broker_account_id = Column(PG_UUID(as_uuid=True), nullable=False)
    kind = Column(String(10), nullable=False)
    broker_ref = Column(String(255), nullable=False)
    reservation_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_risk_reservations.id", ondelete="SET NULL"), nullable=True)
    symbol = Column(String(100), nullable=False)
    side = Column(String(10), nullable=False)
    quantity_unit = Column(String(20), nullable=True)
    qty = Column(QTY, nullable=False)
    entry_price = Column(PRICE, nullable=True)
    mark_price = Column(PRICE, nullable=True)
    stop_loss = Column(PRICE, nullable=True)
    unrealized_pnl = Column(MONEY, nullable=True)
    downside_risk = Column(MONEY, nullable=True)
    counted_risk = Column(MONEY, nullable=False, server_default="0")
    costs_included = Column(Boolean, nullable=False, server_default="false")
    risk_status = Column(String(10), nullable=False)
    unknown_reason = Column(Text, nullable=True)
    status = Column(String(10), nullable=False, server_default="OPEN")
    first_seen_at = Column(DateTime(timezone=True), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=False)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class FundedReservationEvent(Base):
    """Append-only history of reservation/exposure transitions; event_key dedupes broker events."""

    __tablename__ = "funded_reservation_events"
    __table_args__ = (
        UniqueConstraint("event_key", name="uq_funded_reservation_events_key"),
        Index("idx_funded_reservation_events_reservation", "reservation_id", "created_at"),
        Index("idx_funded_reservation_events_account", "account_state_id", "created_at"),
    )

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_state_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_broker_account_states.id", ondelete="CASCADE"), nullable=False)
    reservation_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_risk_reservations.id", ondelete="CASCADE"), nullable=True)
    exposure_id = Column(PG_UUID(as_uuid=True), ForeignKey("funded_account_exposures.id", ondelete="SET NULL"), nullable=True)
    event_key = Column(String(200), nullable=False)
    event_type = Column(String(40), nullable=False)
    from_status = Column(String(30), nullable=True)
    to_status = Column(String(30), nullable=True)
    outcome = Column(String(20), nullable=False, server_default="APPLIED")
    broker_event_at = Column(DateTime(timezone=True), nullable=True)
    payload = Column(JSONB, nullable=False, server_default="{}")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

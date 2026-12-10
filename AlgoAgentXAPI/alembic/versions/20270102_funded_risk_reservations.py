"""Funded V1 Phase 1C: account-wide risk reservation ledger and broker exposure.

Adds:
  funded_broker_account_states: exposure_synced_at, exposure_complete, exposure_incomplete_reason,
      reserved_risk, open_exposure_risk, unknown_exposure_count (derived totals, recomputed under the
      account row lock; defaults block new risk until a complete broker snapshot is reconciled).
  funded_risk_reservations: reservation ledger (idempotency key unique; one reservation per broker order).
  funded_account_exposures: broker-visible open positions / pending entry orders per funded account.
  funded_reservation_events: append-only history; event_key unique (broker event dedupe).

Additive only; no existing data changed. Not applied to any persistent database by this change.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20270102_funded_risk_reservations"
down_revision = "20270101_funded_account_state_events"
branch_labels = None
depends_on = None

MONEY = sa.Numeric(20, 8)
QTY = sa.Numeric(18, 8)
PRICE = sa.Numeric(18, 8)
STATE = "funded_broker_account_states"
STATUSES = ("RESERVED", "SUBMITTED", "UNKNOWN", "PARTIALLY_FILLED", "FILLED", "RELEASED", "CLOSED", "REJECTED")
STATUS_SQL = ", ".join(f"'{s}'" for s in STATUSES)


def _ts(name, **kw):
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(STATE, _ts("exposure_synced_at"))
    op.add_column(STATE, sa.Column("exposure_complete", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column(STATE, sa.Column("exposure_incomplete_reason", sa.Text()))
    op.add_column(STATE, sa.Column("reserved_risk", MONEY, nullable=False, server_default="0"))
    op.add_column(STATE, sa.Column("open_exposure_risk", MONEY, nullable=False, server_default="0"))
    op.add_column(STATE, sa.Column("unknown_exposure_count", sa.Integer(), nullable=False, server_default="0"))

    op.create_table(
        "funded_risk_reservations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("account_state_id", UUID(as_uuid=True), sa.ForeignKey(f"{STATE}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("broker_account_id", UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("deployment_id", UUID(as_uuid=True), sa.ForeignKey("strategy_deployments.id", ondelete="SET NULL")),
        sa.Column("signal_id", UUID(as_uuid=True), sa.ForeignKey("live_signals.id", ondelete="SET NULL")),
        sa.Column("order_intent_key", sa.String(160), nullable=False),
        sa.Column("idempotency_key", sa.String(160), nullable=False),
        sa.Column("symbol", sa.String(100), nullable=False),
        sa.Column("side", sa.String(10), nullable=False),
        sa.Column("quantity_unit", sa.String(20), nullable=False),
        sa.Column("requested_qty", QTY, nullable=False),
        sa.Column("filled_qty", QTY, nullable=False, server_default="0"),
        sa.Column("entry_price", PRICE),
        sa.Column("stop_loss", PRICE),
        sa.Column("requested_risk", MONEY),
        sa.Column("approved_risk", MONEY, nullable=False, server_default="0"),
        sa.Column("currency", sa.String(12), nullable=False),
        sa.Column("risk_basis", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("status", sa.String(30), nullable=False, server_default="RESERVED"),
        sa.Column("status_reason", sa.Text()),
        sa.Column("broker_order_id", sa.String(255)),
        sa.Column("broker_position_id", sa.String(255)),
        _ts("reserved_at"), _ts("submitted_at"), _ts("acknowledged_at"), _ts("unknown_at"),
        _ts("first_fill_at"), _ts("filled_at"), _ts("released_at"), _ts("closed_at"), _ts("last_broker_event_at"),
        _ts("created_at", nullable=False, server_default=sa.func.now()),
        _ts("updated_at", nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_funded_risk_reservations_idempotency"),
        sa.CheckConstraint(f"status IN ({STATUS_SQL})", name="ck_funded_risk_reservations_status"),
        sa.CheckConstraint("side IN ('LONG', 'SHORT')", name="ck_funded_risk_reservations_side"),
        sa.CheckConstraint("requested_qty > 0 AND filled_qty >= 0 AND filled_qty <= requested_qty",
                           name="ck_funded_risk_reservations_qty"),
        sa.CheckConstraint("approved_risk >= 0 AND (status = 'REJECTED' OR (requested_risk > 0 AND approved_risk <= requested_risk "
                           "AND entry_price IS NOT NULL AND stop_loss IS NOT NULL))",
                           name="ck_funded_risk_reservations_risk"),
        sa.CheckConstraint("status <> 'REJECTED' OR approved_risk = 0", name="ck_funded_risk_reservations_rejected"),
        sa.CheckConstraint("status <> 'RELEASED' OR (released_at IS NOT NULL AND filled_qty = 0)",
                           name="ck_funded_risk_reservations_released"),
        sa.CheckConstraint("status NOT IN ('FILLED', 'CLOSED') OR filled_qty > 0", name="ck_funded_risk_reservations_filled"),
    )
    op.create_index("uq_funded_risk_reservations_broker_order", "funded_risk_reservations",
                    ["broker_account_id", "broker_order_id"], unique=True,
                    postgresql_where=sa.text("broker_order_id IS NOT NULL"))
    op.create_index("idx_funded_risk_reservations_account_status", "funded_risk_reservations", ["account_state_id", "status"])
    op.create_index("idx_funded_risk_reservations_deployment", "funded_risk_reservations", ["deployment_id", "created_at"])
    op.create_index("idx_funded_risk_reservations_signal", "funded_risk_reservations", ["signal_id"])

    op.create_table(
        "funded_account_exposures",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("account_state_id", UUID(as_uuid=True), sa.ForeignKey(f"{STATE}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("broker_account_id", UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("broker_ref", sa.String(255), nullable=False),
        sa.Column("reservation_id", UUID(as_uuid=True), sa.ForeignKey("funded_risk_reservations.id", ondelete="SET NULL")),
        sa.Column("symbol", sa.String(100), nullable=False),
        sa.Column("side", sa.String(10), nullable=False),
        sa.Column("quantity_unit", sa.String(20)),
        sa.Column("qty", QTY, nullable=False),
        sa.Column("entry_price", PRICE),
        sa.Column("mark_price", PRICE),
        sa.Column("stop_loss", PRICE),
        sa.Column("unrealized_pnl", MONEY),
        sa.Column("downside_risk", MONEY),
        sa.Column("counted_risk", MONEY, nullable=False, server_default="0"),
        sa.Column("costs_included", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("risk_status", sa.String(10), nullable=False),
        sa.Column("unknown_reason", sa.Text()),
        sa.Column("status", sa.String(10), nullable=False, server_default="OPEN"),
        _ts("first_seen_at", nullable=False),
        _ts("last_seen_at", nullable=False),
        _ts("closed_at"),
        _ts("created_at", nullable=False, server_default=sa.func.now()),
        _ts("updated_at", nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("broker_account_id", "kind", "broker_ref", name="uq_funded_account_exposures_ref"),
        sa.CheckConstraint("kind IN ('POSITION', 'ORDER')", name="ck_funded_account_exposures_kind"),
        sa.CheckConstraint("side IN ('LONG', 'SHORT')", name="ck_funded_account_exposures_side"),
        sa.CheckConstraint("status IN ('OPEN', 'CLOSED')", name="ck_funded_account_exposures_status"),
        sa.CheckConstraint("risk_status IN ('KNOWN', 'UNKNOWN')", name="ck_funded_account_exposures_risk_status"),
        sa.CheckConstraint("risk_status = 'UNKNOWN' OR downside_risk IS NOT NULL", name="ck_funded_account_exposures_known"),
        sa.CheckConstraint("risk_status = 'KNOWN' OR unknown_reason IS NOT NULL", name="ck_funded_account_exposures_unknown"),
        sa.CheckConstraint("counted_risk >= 0 AND (downside_risk IS NULL OR downside_risk >= 0)", name="ck_funded_account_exposures_risk"),
        sa.CheckConstraint("status <> 'CLOSED' OR closed_at IS NOT NULL", name="ck_funded_account_exposures_closed"),
    )
    op.create_index("idx_funded_account_exposures_account_status", "funded_account_exposures", ["account_state_id", "status"])
    op.create_index("idx_funded_account_exposures_reservation", "funded_account_exposures", ["reservation_id"])

    op.create_table(
        "funded_reservation_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("account_state_id", UUID(as_uuid=True), sa.ForeignKey(f"{STATE}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reservation_id", UUID(as_uuid=True), sa.ForeignKey("funded_risk_reservations.id", ondelete="CASCADE")),
        sa.Column("exposure_id", UUID(as_uuid=True), sa.ForeignKey("funded_account_exposures.id", ondelete="SET NULL")),
        sa.Column("event_key", sa.String(200), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("from_status", sa.String(30)),
        sa.Column("to_status", sa.String(30)),
        sa.Column("outcome", sa.String(20), nullable=False, server_default="APPLIED"),
        _ts("broker_event_at"),
        sa.Column("payload", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        _ts("created_at", nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("event_key", name="uq_funded_reservation_events_key"),
    )
    op.create_index("idx_funded_reservation_events_reservation", "funded_reservation_events", ["reservation_id", "created_at"])
    op.create_index("idx_funded_reservation_events_account", "funded_reservation_events", ["account_state_id", "created_at"])


def downgrade():
    op.drop_table("funded_reservation_events")
    op.drop_table("funded_account_exposures")
    op.drop_table("funded_risk_reservations")
    for column in ("unknown_exposure_count", "open_exposure_risk", "reserved_risk", "exposure_incomplete_reason",
                   "exposure_complete", "exposure_synced_at"):
        op.drop_column(STATE, column)

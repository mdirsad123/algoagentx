"""Saved broker trade history for the Brokers account overview.

Two new tables, nothing else changes:

* broker_closed_trades: one row per broker close (TradeLocker closeTradeId) or MT5 deal, unique per
  (broker account, external account, broker trade id) so a repeated sync never adds duplicates;
* broker_trade_sync_state: one row per broker account with the last sync status and open positions.

Both are written only by the broker trade sync (Sync button / daily job) and deleted with the account.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20270109_broker_closed_trades"
down_revision = "20270108_live_order_status_values"
branch_labels = None
depends_on = None


def upgrade():
    uuid, jsonb = postgresql.UUID(as_uuid=True), postgresql.JSONB()
    now = sa.text("now()")
    op.create_table(
        "broker_closed_trades",
        sa.Column("id", uuid, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("broker_account_id", uuid, sa.ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_account_id", sa.String(100), nullable=False),
        sa.Column("external_trade_id", sa.String(100), nullable=False),
        sa.Column("position_id", sa.String(100), nullable=True),
        sa.Column("deal_kind", sa.String(10), nullable=False, server_default="CLOSE"),
        sa.Column("symbol", sa.String(100), nullable=True),
        sa.Column("side", sa.String(10), nullable=True),
        sa.Column("quantity", sa.Numeric(28, 10), nullable=True),
        sa.Column("open_price", sa.Numeric(28, 10), nullable=True),
        sa.Column("close_price", sa.Numeric(28, 10), nullable=True),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("gross_pnl", sa.Numeric(20, 8), nullable=False, server_default="0"),
        sa.Column("commission", sa.Numeric(20, 8), nullable=False, server_default="0"),
        sa.Column("swap", sa.Numeric(20, 8), nullable=False, server_default="0"),
        sa.Column("net_pnl", sa.Numeric(20, 8), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.UniqueConstraint("broker_account_id", "external_account_id", "external_trade_id",
                            name="uq_broker_closed_trades_account_trade"),
        sa.CheckConstraint("deal_kind IN ('CLOSE', 'OPEN')", name="ck_broker_closed_trades_deal_kind"),
    )
    op.create_index("idx_broker_closed_trades_account_date", "broker_closed_trades",
                    ["broker_account_id", "external_account_id", "trade_date"])
    op.create_index("idx_broker_closed_trades_account_position", "broker_closed_trades",
                    ["broker_account_id", "external_account_id", "position_id"])

    op.create_table(
        "broker_trade_sync_state",
        sa.Column("broker_account_id", uuid, sa.ForeignKey("broker_accounts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="IDLE"),
        sa.Column("last_trigger", sa.String(20), nullable=True),
        sa.Column("external_account_id", sa.String(100), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("history_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("history_complete", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("open_positions", jsonb, nullable=True),
        sa.Column("open_positions_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("details", jsonb, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.CheckConstraint("status IN ('IDLE', 'QUEUED', 'RUNNING', 'SUCCESS', 'FAILED', 'SKIPPED')",
                           name="ck_broker_trade_sync_state_status"),
    )


def downgrade():
    op.drop_table("broker_trade_sync_state")
    op.drop_index("idx_broker_closed_trades_account_position", table_name="broker_closed_trades")
    op.drop_index("idx_broker_closed_trades_account_date", table_name="broker_closed_trades")
    op.drop_table("broker_closed_trades")

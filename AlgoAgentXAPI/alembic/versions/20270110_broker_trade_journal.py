"""Trade journal for the Brokers account overview: a note and tags per trade.

One new table, nothing else changes. Rows are keyed by (broker account, external account, trade id), the
same trade id the overview shows, so notes survive every re-sync; they are deleted with the account.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20270110_broker_trade_journal"
down_revision = "20270109_broker_closed_trades"
branch_labels = None
depends_on = None


def upgrade():
    uuid, jsonb = postgresql.UUID(as_uuid=True), postgresql.JSONB()
    now = sa.text("now()")
    op.create_table(
        "broker_trade_journal",
        sa.Column("id", uuid, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("broker_account_id", uuid, sa.ForeignKey("broker_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_account_id", sa.String(100), nullable=False),
        sa.Column("trade_id", sa.String(100), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("tags", jsonb, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.UniqueConstraint("broker_account_id", "external_account_id", "trade_id", name="uq_broker_trade_journal_trade"),
    )
    op.create_index("idx_broker_trade_journal_account", "broker_trade_journal", ["broker_account_id", "external_account_id"])


def downgrade():
    op.drop_index("idx_broker_trade_journal_account", table_name="broker_trade_journal")
    op.drop_table("broker_trade_journal")

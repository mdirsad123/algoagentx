"""Funded V1 Phase 1B: transactional outbox for account-level funded state.

Adds funded_account_state_events: one row per FundedBrokerAccountState version, written in the
same transaction as the state change, relayed to a Redis Stream at-least-once.

No generic outbox exists in this codebase (live_trade_notification_events is Telegram/signal
specific), so this table is required. Additive only; no existing data is touched or backfilled.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20270101_funded_account_state_events"
down_revision = "20261231_funded_broker_account_state"
branch_labels = None
depends_on = None

TABLE = "funded_account_state_events"


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        TABLE,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("account_state_id", UUID(as_uuid=True),
                  sa.ForeignKey("funded_broker_account_states.id", ondelete="CASCADE"), nullable=False),
        sa.Column("broker_account_id", UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(60), nullable=False),
        sa.Column("state_version", sa.BigInteger(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("stream_message_id", sa.String(64)),
        sa.Column("publish_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.UniqueConstraint("account_state_id", "state_version", name="uq_funded_account_state_events_version"),
        sa.CheckConstraint("state_version >= 1", name="ck_funded_account_state_events_version"),
        sa.CheckConstraint("publish_attempts >= 0", name="ck_funded_account_state_events_attempts"),
        sa.CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_funded_account_state_events_payload"),
    )
    op.create_index("idx_funded_account_state_events_unpublished", TABLE, ["created_at"],
                    postgresql_where=sa.text("published_at IS NULL"))
    op.create_index("idx_funded_account_state_events_account", TABLE, ["broker_account_id", "state_version"])


def downgrade():
    op.drop_index("idx_funded_account_state_events_account", table_name=TABLE)
    op.drop_index("idx_funded_account_state_events_unpublished", table_name=TABLE)
    op.drop_table(TABLE)

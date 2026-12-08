"""One-time starter credit grant ledger (Phase E).

Creates ``user_starter_credit_grants`` (PK user_id) so the free starter
allocation is granted at most once per user, across email signup, Google
signup, admin-created accounts and the first FREE plan activation.

Schema only: no rows are inserted, and no existing wallet, credit transaction,
subscription or plan row is read or modified. Existing users are NOT granted
anything retroactively; the application decides eligibility lazily (users who
already had a FREE subscription get a zero-amount marker instead of a grant).

Reversible: downgrade drops only the new table.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "20261207_user_starter_credit_grants"
down_revision = "20261206_strategy_version_snapshot"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "user_starter_credit_grants",
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("amount", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("plan_id", UUID(as_uuid=True), nullable=True),
        sa.Column("credit_transaction_id", sa.String(36), nullable=True),
        sa.Column("granted_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("amount >= 0", name="ck_user_starter_credit_grants_amount_nonneg"),
    )


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("user_starter_credit_grants")

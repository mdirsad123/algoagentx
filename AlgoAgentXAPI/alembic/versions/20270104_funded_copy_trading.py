"""Funded V1 Phase 5: independent funded copy trading (follower mapping + durable dispatch).

Adds:
  funded_copy_followers: explicit source FUNDED deployment -> follower FUNDED deployment mapping
      (pair unique, one leader per follower, no self-mapping). Standard copy_broker_account_ids unchanged.
  funded_copy_dispatches: one durable record per (signal, follower deployment) with independent
      status/result, lease, bounded retry and deadline.

Additive only. Not applied to any persistent database by this change.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20270104_funded_copy_trading"
down_revision = "20270103_funded_account_protection"
branch_labels = None
depends_on = None

DISPATCH_STATUSES = ("PENDING", "RUNNING", "RETRY", "SUBMITTED", "UNKNOWN", "REJECTED", "SKIPPED", "EXPIRED", "FAILED")


def _ts(name, **kw):
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def _uuid_pk():
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "funded_copy_followers",
        _uuid_pk(),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_deployment_id", UUID(as_uuid=True), sa.ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_deployment_id", UUID(as_uuid=True), sa.ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="true"),
        _ts("created_at", nullable=False, server_default=sa.func.now()),
        _ts("updated_at", nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("source_deployment_id", "target_deployment_id", name="uq_funded_copy_followers_pair"),
        sa.UniqueConstraint("target_deployment_id", name="uq_funded_copy_followers_target"),
        sa.CheckConstraint("source_deployment_id <> target_deployment_id", name="ck_funded_copy_followers_not_self"),
    )
    op.create_index("idx_funded_copy_followers_source", "funded_copy_followers", ["source_deployment_id", "enabled"])

    op.create_table(
        "funded_copy_dispatches",
        _uuid_pk(),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("signal_id", UUID(as_uuid=True), sa.ForeignKey("live_signals.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_deployment_id", UUID(as_uuid=True), sa.ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_deployment_id", UUID(as_uuid=True), sa.ForeignKey("strategy_deployments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_broker_account_id", UUID(as_uuid=True)),
        sa.Column("signal_type", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _ts("deadline_at"),
        _ts("next_attempt_at"),
        sa.Column("lease_owner", sa.String(120)),
        _ts("lease_until"),
        sa.Column("client_order_id", sa.String(128)),
        sa.Column("live_order_id", UUID(as_uuid=True), sa.ForeignKey("live_orders.id", ondelete="SET NULL")),
        sa.Column("broker_order_id", sa.String(255)),
        sa.Column("reason", sa.Text()),
        sa.Column("result_json", JSONB(), nullable=False, server_default="{}"),
        _ts("created_at", nullable=False, server_default=sa.func.now()),
        _ts("updated_at", nullable=False, server_default=sa.func.now()),
        _ts("completed_at"),
        sa.UniqueConstraint("signal_id", "target_deployment_id", name="uq_funded_copy_dispatches_signal_target"),
        sa.CheckConstraint("status IN (" + ", ".join(f"'{s}'" for s in DISPATCH_STATUSES) + ")",
                           name="ck_funded_copy_dispatches_status"),
        sa.CheckConstraint("signal_type IN ('BUY', 'SELL', 'EXIT')", name="ck_funded_copy_dispatches_signal_type"),
        sa.CheckConstraint("attempts >= 0", name="ck_funded_copy_dispatches_attempts"),
    )
    op.create_index("idx_funded_copy_dispatches_due", "funded_copy_dispatches", ["status", "next_attempt_at"])
    op.create_index("idx_funded_copy_dispatches_target", "funded_copy_dispatches", ["target_deployment_id", "created_at"])
    op.create_index("idx_funded_copy_dispatches_source", "funded_copy_dispatches", ["source_deployment_id", "created_at"])


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    for name in ("idx_funded_copy_dispatches_source", "idx_funded_copy_dispatches_target", "idx_funded_copy_dispatches_due"):
        op.drop_index(name, table_name="funded_copy_dispatches")
    op.drop_table("funded_copy_dispatches")
    op.drop_index("idx_funded_copy_followers_source", table_name="funded_copy_followers")
    op.drop_table("funded_copy_followers")

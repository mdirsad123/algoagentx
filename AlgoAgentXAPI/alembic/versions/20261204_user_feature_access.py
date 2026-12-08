"""Per-user feature access (brokers, live_trading, alerts) + audit trail.

Additive only: creates two new tables. No existing user, subscription, credit,
broker or strategy row is read or changed. A missing grant row means DISABLED,
so every existing and every new user starts with all gated features off.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "20261204_user_feature_access"
down_revision = "20261111_live_registry_state"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "user_feature_access",
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("feature_key", sa.String(64), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "user_feature_access_audit",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("feature_key", sa.String(64), nullable=False),
        sa.Column("old_enabled", sa.Boolean(), nullable=False),
        sa.Column("new_enabled", sa.Boolean(), nullable=False),
        sa.Column("changed_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_user_feature_access_audit_user_changed",
        "user_feature_access_audit",
        ["user_id", "changed_at"],
    )


def downgrade():
    # Dropping only removes feature grants/audit; all features revert to disabled.
    op.drop_index("ix_user_feature_access_audit_user_changed", table_name="user_feature_access_audit")
    op.drop_table("user_feature_access_audit")
    op.drop_table("user_feature_access")

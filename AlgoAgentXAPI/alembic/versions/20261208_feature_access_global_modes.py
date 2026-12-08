"""Global access mode per gated feature (brokers, live_trading, alerts) + audit trail.

Additive only: creates two new tables and does not touch user_feature_access. A missing
global row means mode 'selected' (only individually granted users), so behaviour after
upgrade is identical to before until an admin changes a mode.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "20261208_feature_access_global_modes"
down_revision = "20261207_user_starter_credit_grants"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "feature_access_global_settings",
        sa.Column("feature_key", sa.String(64), primary_key=True),
        sa.Column("mode", sa.String(16), nullable=False, server_default="selected"),
        sa.Column("updated_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("mode IN ('disabled', 'selected', 'everyone')", name="ck_feature_access_global_mode"),
    )
    op.create_table(
        "feature_access_global_audit",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("feature_key", sa.String(64), nullable=False),
        sa.Column("old_mode", sa.String(16), nullable=False),
        sa.Column("new_mode", sa.String(16), nullable=False),
        sa.Column("changed_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_feature_access_global_audit_feature_changed",
        "feature_access_global_audit",
        ["feature_key", "changed_at"],
    )


def downgrade():
    # Dropping reverts every feature to 'selected' (individual grants only); grants are untouched.
    op.drop_index("ix_feature_access_global_audit_feature_changed", table_name="feature_access_global_audit")
    op.drop_table("feature_access_global_audit")
    op.drop_table("feature_access_global_settings")

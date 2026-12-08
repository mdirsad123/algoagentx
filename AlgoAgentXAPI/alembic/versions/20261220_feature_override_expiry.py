"""AC-1: temporary per-user feature overrides (expiry + admin reason) and richer audit rows.

Additive only. Existing grants/blocks get ``expires_at = NULL`` (permanent) and keep working
unchanged. Existing audit rows keep their values; ``old_enabled``/``new_enabled`` become
nullable so a "clear" (back to the global default) can be recorded truthfully.
New feature keys need no data change: a missing global row resolves to each feature's
code-level default mode.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261220_feature_override_expiry"
down_revision = "20261218_support_ticket_admin_workspace"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("user_feature_access", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("user_feature_access", sa.Column("reason", sa.Text(), nullable=True))
    op.add_column("user_feature_access_audit", sa.Column("action", sa.String(16), nullable=True))
    op.add_column("user_feature_access_audit", sa.Column("reason", sa.Text(), nullable=True))
    op.add_column("user_feature_access_audit", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.alter_column("user_feature_access_audit", "old_enabled", existing_type=sa.Boolean(), nullable=True)
    op.alter_column("user_feature_access_audit", "new_enabled", existing_type=sa.Boolean(), nullable=True)


def downgrade():
    # Rows recorded as "clear" have NULL values; map them to False before restoring NOT NULL.
    op.execute("UPDATE user_feature_access_audit SET old_enabled = COALESCE(old_enabled, FALSE), new_enabled = COALESCE(new_enabled, FALSE)")
    op.alter_column("user_feature_access_audit", "new_enabled", existing_type=sa.Boolean(), nullable=False)
    op.alter_column("user_feature_access_audit", "old_enabled", existing_type=sa.Boolean(), nullable=False)
    op.drop_column("user_feature_access_audit", "expires_at")
    op.drop_column("user_feature_access_audit", "reason")
    op.drop_column("user_feature_access_audit", "action")
    op.drop_column("user_feature_access", "reason")
    op.drop_column("user_feature_access", "expires_at")

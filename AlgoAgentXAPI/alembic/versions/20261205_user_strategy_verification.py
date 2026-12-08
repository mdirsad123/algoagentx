"""User-authored strategies: creation method, content hash, verification runs.

Additive and reversible. Existing strategies are untouched: the new strategy
columns are NULL for every admin/template/request-built row, which is how the
code distinguishes them from user-authored strategies. Lifecycle states reuse
the existing strategies.lifecycle_status column (no new state column):

    DRAFT -> VERIFICATION_PENDING -> VERIFICATION_RUNNING
          -> VERIFICATION_FAILED | BACKTEST_READY ; any -> ARCHIVED
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20261205_user_strategy_verification"
down_revision = "20261204_user_feature_access"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "strategy_verifications",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("strategy_id", sa.String(64), sa.ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("requested_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="QUEUED"),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("contract_version", sa.String(32), nullable=False),
        sa.Column("errors", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("warnings", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("report", JSONB, nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_strategy_verifications_strategy_id", "strategy_verifications", ["strategy_id"])
    op.create_index("ix_strategy_verifications_requested_by", "strategy_verifications", ["requested_by"])
    op.create_index("ix_strategy_verifications_status", "strategy_verifications", ["status"])

    # Nullable columns without defaults: metadata-only change on PostgreSQL (no table rewrite).
    op.add_column("strategies", sa.Column("creation_method", sa.String(32), nullable=True))
    op.add_column("strategies", sa.Column("content_sha256", sa.String(64), nullable=True))
    op.add_column("strategies", sa.Column("latest_verification_id", UUID(as_uuid=True), nullable=True))
    op.create_index("ix_strategies_creation_method", "strategies", ["creation_method"])
    op.create_foreign_key(
        "fk_strategies_latest_verification", "strategies", "strategy_verifications",
        ["latest_verification_id"], ["id"], ondelete="SET NULL",
    )


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("fk_strategies_latest_verification", "strategies", type_="foreignkey")
    op.drop_index("ix_strategies_creation_method", table_name="strategies")
    op.drop_column("strategies", "latest_verification_id")
    op.drop_column("strategies", "content_sha256")
    op.drop_column("strategies", "creation_method")
    op.drop_index("ix_strategy_verifications_status", table_name="strategy_verifications")
    op.drop_index("ix_strategy_verifications_requested_by", table_name="strategy_verifications")
    op.drop_index("ix_strategy_verifications_strategy_id", table_name="strategy_verifications")
    op.drop_table("strategy_verifications")

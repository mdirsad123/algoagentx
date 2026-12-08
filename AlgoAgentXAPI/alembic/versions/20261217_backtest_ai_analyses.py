"""Persistent backtest AI analysis (Phase 4).

Creates ``backtest_ai_analyses`` only. ``performance_metrics`` (including
``professional_summary``) and ``trades`` are not read or altered.
Reversible: downgrade drops the new table.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261217_backtest_ai_analyses"
down_revision = "20261216_ai_usage_logs"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "backtest_ai_analyses",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("backtest_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("prompt_version", sa.String(40), nullable=False),
        sa.Column("input_fingerprint", sa.String(64), nullable=False),
        sa.Column("regenerated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("provider", sa.String(30), nullable=True),
        sa.Column("model", sa.String(120), nullable=True),
        sa.Column("trade_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sample_size_level", sa.String(20), nullable=True),
        sa.Column("analysis", postgresql.JSONB(), nullable=True),
        sa.Column("error_code", sa.String(60), nullable=True),
        sa.Column("credits_charged", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("usage_log_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('pending', 'completed', 'failed')", name="ck_backtest_ai_analyses_status"),
    )
    op.create_index(
        "ix_backtest_ai_analyses_user_backtest_created", "backtest_ai_analyses", ["user_id", "backtest_id", "created_at"]
    )
    op.create_index(
        "ix_backtest_ai_analyses_cache", "backtest_ai_analyses", ["backtest_id", "prompt_version", "input_fingerprint", "status"]
    )
    op.create_index(
        "uq_backtest_ai_analyses_one_pending",
        "backtest_ai_analyses",
        ["backtest_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("backtest_ai_analyses")

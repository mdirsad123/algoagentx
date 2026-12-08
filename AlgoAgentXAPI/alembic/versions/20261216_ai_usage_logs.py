"""Shared AI infrastructure: content-free AI usage log (Phase 3).

Creates ``ai_usage_logs`` only. No existing table or data is read or rewritten.
Reversible: downgrade drops the new table.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261216_ai_usage_logs"
down_revision = "20261215_support_ai_feedback"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "ai_usage_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("feature", sa.String(50), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("provider", sa.String(30), nullable=True),
        sa.Column("model", sa.String(120), nullable=True),
        sa.Column("error_kind", sa.String(60), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("fallback_used", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("input_chars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_chars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("credits_charged", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("request_key", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('pending', 'success', 'failed')", name="ck_ai_usage_logs_status"),
    )
    op.create_index("ix_ai_usage_logs_user_feature_created", "ai_usage_logs", ["user_id", "feature", "created_at"])
    op.create_index("ix_ai_usage_logs_request_key", "ai_usage_logs", ["request_key"])
    op.create_index("ix_ai_usage_logs_created", "ai_usage_logs", ["created_at"])


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("ai_usage_logs")

"""Support AI assistant: helpful / not-helpful feedback on assistant messages (Phase 7).

Adds two nullable columns to ``support_ai_messages``; no data is read or rewritten.
Reversible: downgrade drops only these columns.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261215_support_ai_feedback"
down_revision = "20261214_support_ai_conversations"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("support_ai_messages", sa.Column("feedback", sa.String(20), nullable=True))
    op.add_column("support_ai_messages", sa.Column("feedback_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        "ck_support_ai_messages_feedback",
        "support_ai_messages",
        "feedback IS NULL OR feedback IN ('helpful', 'not_helpful')",
    )


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("ck_support_ai_messages_feedback", "support_ai_messages", type_="check")
    op.drop_column("support_ai_messages", "feedback_at")
    op.drop_column("support_ai_messages", "feedback")

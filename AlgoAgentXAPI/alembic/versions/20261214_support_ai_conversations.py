"""Support AI assistant: private per-user conversations and messages (Phase 6).

Creates ``support_ai_conversations`` and ``support_ai_messages``. Schema only: no existing
table (support tickets included) is read or modified. Both tables cascade-delete with the
owning user; ``escalated_ticket_id`` is SET NULL if a ticket is removed.

Retention: rows idle longer than SUPPORT_AI_RETENTION_DAYS (default 90) are purged by the
``app.tasks.support_ai_retention_purge_task`` beat job.

Reversible: downgrade drops only the two new tables.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "20261214_support_ai_conversations"
down_revision = "20261212_basic_plan_tier"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "support_ai_conversations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(120), nullable=False, server_default="Support conversation"),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("escalated_ticket_id", UUID(as_uuid=True), sa.ForeignKey("support_tickets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("message_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_message_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('active', 'escalated', 'closed')", name="ck_support_ai_conversations_status"),
    )
    op.create_index("ix_support_ai_conversations_user_id", "support_ai_conversations", ["user_id"])
    op.create_index("ix_support_ai_conversations_last_message_at", "support_ai_conversations", ["last_message_at"])
    op.create_index("ix_support_ai_conversations_user_last", "support_ai_conversations", ["user_id", "last_message_at"])

    op.create_table(
        "support_ai_messages",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("conversation_id", UUID(as_uuid=True), sa.ForeignKey("support_ai_conversations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("sources", sa.JSON(), nullable=True),
        sa.Column("outcome", sa.String(30), nullable=True),
        sa.Column("provider", sa.String(30), nullable=True),
        sa.Column("model", sa.String(80), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("role IN ('user', 'assistant')", name="ck_support_ai_messages_role"),
    )
    op.create_index("ix_support_ai_messages_conversation_id", "support_ai_messages", ["conversation_id"])
    op.create_index("ix_support_ai_messages_user_created", "support_ai_messages", ["user_id", "created_at"])


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index("ix_support_ai_messages_user_created", table_name="support_ai_messages")
    op.drop_index("ix_support_ai_messages_conversation_id", table_name="support_ai_messages")
    op.drop_table("support_ai_messages")
    op.drop_index("ix_support_ai_conversations_user_last", table_name="support_ai_conversations")
    op.drop_index("ix_support_ai_conversations_last_message_at", table_name="support_ai_conversations")
    op.drop_index("ix_support_ai_conversations_user_id", table_name="support_ai_conversations")
    op.drop_table("support_ai_conversations")

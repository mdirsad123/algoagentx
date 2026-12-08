"""AS-4: support knowledge base, AI quality review, knowledge gaps and admin audit log.

Creates knowledge_articles, knowledge_article_versions, knowledge_gap_suggestions,
ai_quality_feedback, ai_review_items and admin_audit_log; adds quality columns to
admin_copilot_usage; adds indexes used by support analytics. Schema only: no existing row is
read or modified.

On PostgreSQL a trigger makes admin_audit_log append-only (UPDATE/DELETE raise). Guarded like
earlier migrations because the API's startup ``create_all`` may already have created tables.
Downgrade drops only what this migration adds.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "20261224_knowledge_base_quality"
down_revision = "20261222_admin_support_copilot"
branch_labels = None
depends_on = None

_USAGE_COLUMNS = (
    ("documentation_found", sa.Boolean()),
    ("retrieved_articles", sa.JSON()),
    ("draft_action", sa.String(20)),
    ("draft_edited", sa.Boolean()),
    ("response_snapshot", sa.Text()),
)

_INDEXES = (
    ("knowledge_articles", "ix_knowledge_articles_category", ["category"]),
    ("knowledge_articles", "ix_knowledge_articles_status", ["status"]),
    ("knowledge_articles", "ix_knowledge_articles_status_updated", ["status", "updated_at"]),
    ("knowledge_gap_suggestions", "ix_knowledge_gap_suggestions_status", ["status"]),
    ("ai_quality_feedback", "ix_ai_quality_feedback_created", ["created_at"]),
    ("ai_review_items", "ix_ai_review_items_status", ["status"]),
    ("admin_audit_log", "ix_admin_audit_log_entity", ["entity_type", "entity_id"]),
    ("admin_audit_log", "ix_admin_audit_log_created", ["created_at"]),
    # Support analytics (aggregate queries over the full ticket dataset).
    ("support_tickets", "ix_support_tickets_created_at", ["created_at"]),
    ("support_ticket_messages", "ix_support_ticket_messages_ticket_role_created", ["ticket_id", "sender_role", "created_at"]),
    ("support_ticket_events", "ix_support_ticket_events_type_created", ["event_type", "created_at"]),
)


def _inspector():
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return _inspector().has_table(name)


def _has_index(table: str, name: str) -> bool:
    return any(ix.get("name") == name for ix in _inspector().get_indexes(table))


def _has_column(table: str, name: str) -> bool:
    return any(c.get("name") == name for c in _inspector().get_columns(table))


def _users_fk():
    return sa.ForeignKey("users.id", ondelete="SET NULL")


def upgrade():
    bind = op.get_bind()
    postgres = bind.dialect.name == "postgresql"
    if postgres:
        op.execute("SET LOCAL lock_timeout = '5s'")

    if not _has_table("knowledge_articles"):
        op.create_table(
            "knowledge_articles",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("slug", sa.String(120), nullable=False, unique=True),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("summary", sa.String(500), nullable=False, server_default=""),
            sa.Column("body", sa.Text(), nullable=False, server_default=""),
            sa.Column("category", sa.String(60), nullable=False),
            sa.Column("tags", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
            sa.Column("verification_status", sa.String(20), nullable=False, server_default="unverified"),
            sa.Column("owner_id", UUID(as_uuid=True), _users_fk(), nullable=True),
            sa.Column("current_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("published_version", sa.Integer(), nullable=True),
            sa.Column("source_type", sa.String(30), nullable=False, server_default="manual"),
            sa.Column("source_meta", sa.JSON(), nullable=True),
            sa.Column("created_by_id", UUID(as_uuid=True), _users_fk(), nullable=True),
            sa.Column("updated_by_id", UUID(as_uuid=True), _users_fk(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("published_by_id", UUID(as_uuid=True), _users_fk(), nullable=True),
            sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("verified_by_id", UUID(as_uuid=True), _users_fk(), nullable=True),
        )

    if not _has_table("knowledge_article_versions"):
        op.create_table(
            "knowledge_article_versions",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("article_id", UUID(as_uuid=True), sa.ForeignKey("knowledge_articles.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("summary", sa.String(500), nullable=False, server_default=""),
            sa.Column("body", sa.Text(), nullable=False, server_default=""),
            sa.Column("category", sa.String(60), nullable=False),
            sa.Column("tags", sa.JSON(), nullable=False),
            sa.Column("change_note", sa.String(300), nullable=False, server_default=""),
            sa.Column("created_by_id", UUID(as_uuid=True), _users_fk(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("article_id", "version", name="uq_knowledge_article_version"),
        )

    if not _has_table("knowledge_gap_suggestions"):
        op.create_table(
            "knowledge_gap_suggestions",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("signature", sa.String(200), nullable=False, unique=True),
            sa.Column("kind", sa.String(20), nullable=False),
            sa.Column("source", sa.String(20), nullable=False, server_default="detected"),
            sa.Column("category", sa.String(60), nullable=True),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("keywords", sa.JSON(), nullable=False),
            sa.Column("ticket_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("ticket_refs", sa.JSON(), nullable=False),
            sa.Column("article_id", UUID(as_uuid=True), sa.ForeignKey("knowledge_articles.id", ondelete="SET NULL"), nullable=True),
            sa.Column("detail", sa.String(500), nullable=False, server_default=""),
            sa.Column("status", sa.String(20), nullable=False, server_default="open"),
            sa.Column("draft_article_id", UUID(as_uuid=True), sa.ForeignKey("knowledge_articles.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_by_id", UUID(as_uuid=True), _users_fk(), nullable=True),
            sa.Column("resolved_by_id", UUID(as_uuid=True), _users_fk(), nullable=True),
            sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        )

    if not _has_table("ai_quality_feedback"):
        op.create_table(
            "ai_quality_feedback",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("usage_id", UUID(as_uuid=True), sa.ForeignKey("admin_copilot_usage.id", ondelete="CASCADE"), nullable=False),
            sa.Column("admin_id", UUID(as_uuid=True), _users_fk(), nullable=True),
            sa.Column("rating", sa.String(30), nullable=False),
            sa.Column("comment", sa.String(1000), nullable=False, server_default=""),
            sa.Column("article_refs", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("usage_id", "admin_id", name="uq_ai_quality_feedback_usage_admin"),
        )

    if not _has_table("ai_review_items"):
        op.create_table(
            "ai_review_items",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("usage_id", UUID(as_uuid=True), sa.ForeignKey("admin_copilot_usage.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("reason", sa.String(40), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="open"),
            sa.Column("reviewer_id", UUID(as_uuid=True), _users_fk(), nullable=True),
            sa.Column("review_note", sa.String(1000), nullable=False, server_default=""),
            sa.Column("kb_task_id", UUID(as_uuid=True), sa.ForeignKey("knowledge_gap_suggestions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        )

    if not _has_table("admin_audit_log"):
        op.create_table(
            "admin_audit_log",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("actor_id", sa.String(36), nullable=True),
            sa.Column("action", sa.String(60), nullable=False),
            sa.Column("entity_type", sa.String(40), nullable=False),
            sa.Column("entity_id", sa.String(64), nullable=True),
            sa.Column("details", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("prev_hash", sa.String(64), nullable=False),
            sa.Column("entry_hash", sa.String(64), nullable=False, unique=True),
        )

    for name, column in _USAGE_COLUMNS:
        if _has_table("admin_copilot_usage") and not _has_column("admin_copilot_usage", name):
            op.add_column("admin_copilot_usage", sa.Column(name, column, nullable=True))

    for table, name, columns in _INDEXES:
        if _has_table(table) and not _has_index(table, name):
            op.create_index(name, table, columns)

    if postgres:
        op.execute(
            """
            CREATE OR REPLACE FUNCTION admin_audit_log_append_only() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'admin_audit_log is append-only';
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute("DROP TRIGGER IF EXISTS admin_audit_log_no_change ON admin_audit_log")
        op.execute(
            "CREATE TRIGGER admin_audit_log_no_change BEFORE UPDATE OR DELETE ON admin_audit_log "
            "FOR EACH ROW EXECUTE FUNCTION admin_audit_log_append_only()"
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS admin_audit_log_no_change ON admin_audit_log")
        op.execute("DROP FUNCTION IF EXISTS admin_audit_log_append_only()")
    for table, name, _ in _INDEXES:
        if table in ("support_tickets", "support_ticket_messages", "support_ticket_events") and _has_table(table) and _has_index(table, name):
            op.drop_index(name, table_name=table)
    for name, _ in _USAGE_COLUMNS:
        if _has_table("admin_copilot_usage") and _has_column("admin_copilot_usage", name):
            op.drop_column("admin_copilot_usage", name)
    op.execute("DROP TABLE IF EXISTS ai_review_items")
    op.execute("DROP TABLE IF EXISTS ai_quality_feedback")
    op.execute("DROP TABLE IF EXISTS knowledge_gap_suggestions")
    op.execute("DROP TABLE IF EXISTS knowledge_article_versions")
    op.execute("DROP TABLE IF EXISTS admin_audit_log")
    op.execute("DROP TABLE IF EXISTS knowledge_articles")

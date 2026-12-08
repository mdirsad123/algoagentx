"""Admin support workspace: private internal notes and ticket activity history (AS-2).

Creates ``support_ticket_internal_notes`` and ``support_ticket_events``. Schema only: no
existing ticket, message or attachment row is read or modified.

Guarded: the API's startup ``create_all`` may already have created these tables, so each
table/index is created only if missing. Downgrade drops only these two tables.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "20261218_support_ticket_admin_workspace"
down_revision = "20261217_backtest_ai_analyses"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _has_index(table: str, name: str) -> bool:
    return any(ix.get("name") == name for ix in sa.inspect(op.get_bind()).get_indexes(table))


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    if not _has_table("support_ticket_internal_notes"):
        op.create_table(
            "support_ticket_internal_notes",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("ticket_id", UUID(as_uuid=True), sa.ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False),
            sa.Column("author_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    if not _has_index("support_ticket_internal_notes", "ix_support_ticket_internal_notes_ticket_id"):
        op.create_index("ix_support_ticket_internal_notes_ticket_id", "support_ticket_internal_notes", ["ticket_id"])

    if not _has_table("support_ticket_events"):
        op.create_table(
            "support_ticket_events",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("ticket_id", UUID(as_uuid=True), sa.ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False),
            sa.Column("actor_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("actor_role", sa.String(20), nullable=False, server_default="system"),
            sa.Column("event_type", sa.String(40), nullable=False),
            sa.Column("from_value", sa.String(120), nullable=True),
            sa.Column("to_value", sa.String(120), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    if not _has_index("support_ticket_events", "ix_support_ticket_events_ticket_id"):
        op.create_index("ix_support_ticket_events_ticket_id", "support_ticket_events", ["ticket_id"])


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE IF EXISTS support_ticket_events")
    op.execute("DROP TABLE IF EXISTS support_ticket_internal_notes")

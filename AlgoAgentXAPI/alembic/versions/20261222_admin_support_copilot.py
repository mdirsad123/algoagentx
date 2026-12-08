"""Admin Support Copilot (AS-3): non-secret AI settings and content-free Copilot usage records.

Creates ``admin_ai_settings`` (one JSON row; never API keys) and ``admin_copilot_usage``
(one row per Copilot request: operation, provider/model, tokens, latency, outcome, estimated
cost; no prompt or ticket text). Schema only: no existing row is read or modified.

Guarded: the API's startup ``create_all`` may already have created these tables, so each
table/index is created only if missing. Downgrade drops only these two tables.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "20261222_admin_support_copilot"
down_revision = "20261220_feature_override_expiry"
branch_labels = None
depends_on = None

_USAGE_INDEXES = (
    ("ix_admin_copilot_usage_created", ["created_at"]),
    ("ix_admin_copilot_usage_admin_created", ["admin_id", "created_at"]),
    ("ix_admin_copilot_usage_ticket_created", ["ticket_id", "created_at"]),
    ("ix_admin_copilot_usage_request_key", ["request_key"]),
)


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _has_index(table: str, name: str) -> bool:
    return any(ix.get("name") == name for ix in sa.inspect(op.get_bind()).get_indexes(table))


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    if not _has_table("admin_ai_settings"):
        op.create_table(
            "admin_ai_settings",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("data", sa.JSON(), nullable=False),
            sa.Column("updated_by_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )

    if not _has_table("admin_copilot_usage"):
        op.create_table(
            "admin_copilot_usage",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("admin_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("ticket_id", UUID(as_uuid=True), sa.ForeignKey("support_tickets.id", ondelete="SET NULL"), nullable=True),
            sa.Column("operation", sa.String(40), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("primary_provider", sa.String(30), nullable=True),
            sa.Column("provider", sa.String(30), nullable=True),
            sa.Column("model", sa.String(120), nullable=True),
            sa.Column("fallback_used", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("usage_reported", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("latency_ms", sa.Integer(), nullable=True),
            sa.Column("error_kind", sa.String(60), nullable=True),
            sa.Column("estimated_cost_usd", sa.Numeric(14, 6), nullable=True),
            sa.Column("cost_status", sa.String(20), nullable=True),
            sa.Column("prompt_version", sa.String(30), nullable=True),
            sa.Column("request_key", sa.String(64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        )
    for name, columns in _USAGE_INDEXES:
        if not _has_index("admin_copilot_usage", name):
            op.create_index(name, "admin_copilot_usage", columns)


def downgrade():
    op.execute("DROP TABLE IF EXISTS admin_copilot_usage")
    op.execute("DROP TABLE IF EXISTS admin_ai_settings")

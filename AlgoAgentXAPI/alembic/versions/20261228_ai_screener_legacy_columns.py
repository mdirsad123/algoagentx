"""AI Screener: add the 11 columns the models use but legacy databases never received.

The screener tables in existing databases were created by an older schema (``content``,
``sentiment``, ``parameters``, ``results``, ``completed_at``, a NOT NULL ``screener_runs.user_id``)
rather than by ``add_screener_tables``. Every ORM read or write of these tables therefore failed
with "column does not exist".

Adds (all nullable, so existing rows stay valid):
  screener_news:          stock_name, summary, sentiment_label, sentiment_score, confidence
  screener_announcements: stock_name, url
  screener_runs:          started_at (default now()), finished_at, error, meta

and relaxes screener_runs.user_id to NULL-able: news/announcement refresh runs are system runs
with no owning user, and the model never sets it.

Data safety: purely additive. No column, row or constraint is dropped; legacy columns are kept
untouched. New columns are backfilled from their legacy equivalents where one exists
(content -> summary, upper(sentiment) -> sentiment_label, symbol -> stock_name,
created_at -> started_at, completed_at -> finished_at).
"""
from alembic import op
import sqlalchemy as sa

revision = "20261228_ai_screener_legacy_columns"
down_revision = "20261226_platform_settings_singleton"
branch_labels = None
depends_on = None

COLUMNS = {
    "screener_news": [
        ("stock_name", "VARCHAR(200)"),
        ("summary", "TEXT"),
        ("sentiment_label", "VARCHAR(20)"),
        ("sentiment_score", "DOUBLE PRECISION"),
        ("confidence", "DOUBLE PRECISION"),
    ],
    "screener_announcements": [
        ("stock_name", "VARCHAR(200)"),
        ("url", "TEXT"),
    ],
    "screener_runs": [
        ("started_at", "TIMESTAMP WITH TIME ZONE"),
        ("finished_at", "TIMESTAMP WITH TIME ZONE"),
        ("error", "TEXT"),
        ("meta", "JSON"),
    ],
}


def _columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    inspector = sa.inspect(bind)
    for table, columns in COLUMNS.items():
        if not inspector.has_table(table):
            continue
        for name, ddl in columns:
            op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {ddl}")

    # Backfill from legacy columns, only where they exist and only into still-empty values.
    if inspector.has_table("screener_news"):
        legacy = _columns(bind, "screener_news")
        if "content" in legacy:
            op.execute("UPDATE screener_news SET summary = content WHERE summary IS NULL AND content IS NOT NULL")
        if "sentiment" in legacy:
            op.execute(
                "UPDATE screener_news SET sentiment_label = upper(sentiment) "
                "WHERE sentiment_label IS NULL AND sentiment IS NOT NULL"
            )
        op.execute("UPDATE screener_news SET stock_name = symbol WHERE stock_name IS NULL")
    if inspector.has_table("screener_announcements"):
        op.execute("UPDATE screener_announcements SET stock_name = symbol WHERE stock_name IS NULL")
    if inspector.has_table("screener_runs"):
        legacy = _columns(bind, "screener_runs")
        if "created_at" in legacy:
            op.execute("UPDATE screener_runs SET started_at = created_at WHERE started_at IS NULL")
        op.execute("ALTER TABLE screener_runs ALTER COLUMN started_at SET DEFAULT now()")
        if "completed_at" in legacy:
            op.execute("UPDATE screener_runs SET finished_at = completed_at WHERE finished_at IS NULL AND completed_at IS NOT NULL")
        if "user_id" in legacy:
            op.execute("ALTER TABLE screener_runs ALTER COLUMN user_id DROP NOT NULL")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    inspector = sa.inspect(bind)
    if inspector.has_table("screener_runs") and "user_id" in _columns(bind, "screener_runs"):
        nulls = bind.execute(sa.text("SELECT count(*) FROM screener_runs WHERE user_id IS NULL")).scalar() or 0
        if nulls:
            raise RuntimeError(
                f"screener_runs has {nulls} rows without user_id (system refresh runs); "
                "delete or assign them before downgrading."
            )
        op.execute("ALTER TABLE screener_runs ALTER COLUMN user_id SET NOT NULL")
    for table, columns in COLUMNS.items():
        if not inspector.has_table(table):
            continue
        for name, _ in columns:
            op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {name}")

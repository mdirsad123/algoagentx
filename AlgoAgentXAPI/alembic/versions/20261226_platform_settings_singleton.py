"""Final QA: platform_trading_settings is a singleton (one row, one kill switch).

Adds a unique index on a constant expression so the table can hold at most one row; the
application creates the row with INSERT ... ON CONFLICT DO NOTHING, which removes the
read-then-insert race between API and worker processes.

Data safety: no row is deleted or modified. If more than one row already exists the upgrade
STOPS with an error, because choosing which row (and which kill-switch value) to keep is an
operator decision, not a migration's.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261226_platform_settings_singleton"
down_revision = "20261224_knowledge_base_quality"
branch_labels = None
depends_on = None

INDEX = "uq_platform_trading_settings_singleton"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if not sa.inspect(bind).has_table("platform_trading_settings"):
        return
    rows = bind.execute(sa.text("SELECT count(*) FROM platform_trading_settings")).scalar() or 0
    if rows > 1:
        raise RuntimeError(
            f"platform_trading_settings has {rows} rows; resolve the duplicates manually (keep the row "
            "with the intended kill-switch state) before applying this migration."
        )
    op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX} ON platform_trading_settings ((true))")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"DROP INDEX IF EXISTS {INDEX}")

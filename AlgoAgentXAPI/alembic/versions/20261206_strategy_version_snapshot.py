"""Immutable executable snapshot per strategy verification run (Phase D).

A verification run now stores the exact content it verified (source, strategy
params, builder configuration, default runtime config). A backtest pins
(strategy_id, content_sha256, verification_id) and executes that snapshot, so
editing a strategy later cannot change an already-queued, running or completed
backtest, and every report remains reproducible.

Additive and reversible: one nullable JSONB column, no default (metadata-only
change on PostgreSQL, no table rewrite). Runs created before this migration
have NULL and fall back to the strategy row only while its content hash still
equals the pinned hash.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261206_strategy_version_snapshot"
down_revision = "20261205_user_strategy_verification"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("strategy_verifications", sa.Column("content_snapshot", JSONB, nullable=True))


def downgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("strategy_verifications", "content_snapshot")

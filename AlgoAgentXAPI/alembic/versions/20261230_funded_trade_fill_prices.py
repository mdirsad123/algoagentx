"""Funded trade intended/fill prices from the funded simulation's own cost model.

Adds (all nullable, so existing rows and stored results are unchanged):
  funded_backtest_trades: intended_entry_price, fill_entry_price, intended_exit_price, fill_exit_price

No backfill: historical funded runs never recorded these values, so they stay NULL and the
report shows them as unavailable instead of reconstructing them. Idempotent: ADD COLUMN IF NOT EXISTS.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261230_funded_trade_fill_prices"
down_revision = "20261229_backtest_trading_costs"
branch_labels = None
depends_on = None

TABLE = "funded_backtest_trades"
COLUMNS = ("intended_entry_price", "fill_entry_price", "intended_exit_price", "fill_exit_price")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or not sa.inspect(bind).has_table(TABLE):
        return
    for name in COLUMNS:
        op.execute(f'ALTER TABLE "{TABLE}" ADD COLUMN IF NOT EXISTS "{name}" NUMERIC(20, 8)')


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or not sa.inspect(bind).has_table(TABLE):
        return
    for name in COLUMNS:
        op.execute(f'ALTER TABLE "{TABLE}" DROP COLUMN IF EXISTS "{name}"')

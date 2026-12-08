"""Forex/CFD backtest trading costs: instrument defaults, candle price basis, trade cost columns.

Adds (all nullable, so existing rows and stored results are unchanged):
  instruments:              default_spread_price, commission_per_lot_round_turn,
                            default_slippage_price, historical_price_basis
  market_data_sync_configs: price_basis
  trades:                   gross_pnl, spread_cost, commission_cost, slippage_cost, total_cost,
                            intended_entry_price, fill_entry_price, intended_exit_price, fill_exit_price
  funded_backtest_trades:   gross_pnl, spread_cost, commission_cost, slippage_cost, total_cost

Backfill: only market_data_sync_configs.price_basis = 'BID' for cTrader feeds, whose
history comes from ProtoOAGetTrendbarsReq (bid-built trendbars, no price-type selector).
Every other feed and every instrument stays NULL (= UNKNOWN) until an admin verifies it;
costs are refused on UNKNOWN candles. Idempotent: ADD COLUMN IF NOT EXISTS, and the
backfill only touches NULL values.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261229_backtest_trading_costs"
down_revision = "20261228_ai_screener_legacy_columns"
branch_labels = None
depends_on = None

MONEY = "NUMERIC(20, 8)"
TRADE_COST_COLUMNS = [
    ("gross_pnl", "NUMERIC"), ("spread_cost", "NUMERIC"), ("commission_cost", "NUMERIC"),
    ("slippage_cost", "NUMERIC"), ("total_cost", "NUMERIC"),
    ("intended_entry_price", "NUMERIC"), ("fill_entry_price", "NUMERIC"),
    ("intended_exit_price", "NUMERIC"), ("fill_exit_price", "NUMERIC"),
]
COLUMNS = {
    "instruments": [
        ("default_spread_price", MONEY),
        ("commission_per_lot_round_turn", MONEY),
        ("default_slippage_price", MONEY),
        ("historical_price_basis", "VARCHAR(16)"),
    ],
    "market_data_sync_configs": [("price_basis", "VARCHAR(16)")],
    "trades": TRADE_COST_COLUMNS,
    "funded_backtest_trades": [
        ("gross_pnl", MONEY), ("spread_cost", MONEY), ("commission_cost", MONEY),
        ("slippage_cost", MONEY), ("total_cost", MONEY),
    ],
}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    inspector = sa.inspect(bind)
    for table, columns in COLUMNS.items():
        if not inspector.has_table(table):
            continue
        for name, ddl in columns:
            op.execute(f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{name}" {ddl}')
    if inspector.has_table("market_data_sync_configs"):
        op.execute(
            "UPDATE market_data_sync_configs SET price_basis = 'BID' "
            "WHERE price_basis IS NULL AND upper(provider) IN ('CTRADER', 'CTRADER_API')"
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    inspector = sa.inspect(bind)
    for table, columns in COLUMNS.items():
        if not inspector.has_table(table):
            continue
        for name, _ in columns:
            op.execute(f'ALTER TABLE "{table}" DROP COLUMN IF EXISTS "{name}"')

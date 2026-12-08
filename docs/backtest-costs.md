# Backtest trading costs (Forex / CFD)

Standard and funded backtests can deduct spread, commission and slippage, so results are
reported as **gross → costs → net**. Costs apply to Forex/CFD instruments in `LOTS` mode only.
Shares, NSE/BSE, crypto and quantity-based commission are not supported.

Code:

| Piece | File |
| --- | --- |
| Cost arithmetic (pure, `Decimal`) | `AlgoAgentXAPI/app/services/trading/cost_model.py` |
| Runtime `costs` section, instrument-default resolution | `AlgoAgentXAPI/app/services/trading/cost_settings.py` |
| Candle price basis of a dataset | `AlgoAgentXAPI/app/services/market_data/price_basis.py` |
| Standard engine | `AlgoAgentXAPI/engine/backtest_engine.py` |
| Funded simulator | `AlgoAgentXAPI/app/services/funded_backtest/simulator.py` |
| Migration | `alembic/versions/20261229_backtest_trading_costs.py` |

## 1. Candle price basis

Costs are only correct when we know what the candle prices are. Every dataset is labelled
`BID`, `MID`, `ASK` or `UNKNOWN`. **Non-zero costs are only accepted on `BID` candles.** Any
other basis, or a mix of bases inside the selected range, is reported as `UNKNOWN`, and the
backtest is refused with "Trading costs cannot be applied". Nothing is guessed.

How each source was checked, from the ingestion code:

| Source | Basis | Evidence |
| --- | --- | --- |
| cTrader feed | `BID` | History uses `ProtoOAGetTrendbarsReq` (`brokers/ctrader.py`). That request has no bid/ask selector, and cTrader builds trendbars from bid prices. |
| TradeLocker feed | `UNKNOWN` | `/trade/history` is called with no bar-type parameter (`brokers/tradelocker.py`), so the basis is the broker's undocumented default. |
| MT5 import | not recorded | `copy_rates_*` bars follow the symbol's chart mode: bid for most FX/CFD symbols, last price for exchange symbols. The import stores neither the mode nor MT5's per-bar `spread`. |
| Upstox / Binance | n/a | Last-traded prices. Out of scope. |

Where the basis is stored:

- **Feed candles.** `market_data_sync_configs.price_basis` is set from the provider when an
  admin creates a feed. The migration backfills existing cTrader feeds to `BID`. Every candle a
  feed publishes into `market_data` is linked to its feed in `market_data_canonical_provenance`.
- **Legacy or admin-imported candles** have no provenance. Their basis is the admin-declared
  `instruments.historical_price_basis`. `NULL` means `UNKNOWN`.

At run time, `resolve_dataset_price_basis` counts the selected candles by basis and stores the
result and the counts with the run (`cost_model.price_basis`, `cost_model.candle_counts_by_basis`).

**Admin action:** for an instrument whose candles came from an MT5 import of an FX/CFD symbol
that charts on bid, set **Historical price basis = BID** in Market Master. Until you do, costs
are refused for that instrument.

## 2. Instrument defaults (Market Master)

New optional fields on the Market Master instrument API (`/admin/market-master/instruments`):

| Field | Unit | Example (XAUUSD) |
| --- | --- | --- |
| `default_spread_price` | price units, same as the candles | `0.25` |
| `commission_per_lot_round_turn` | account currency per 1 lot, open + close | `7` |
| `default_slippage_price` | price units | `0.05` |
| `historical_price_basis` | `BID` / `MID` / `ASK` / `UNKNOWN` | `BID` |

"Price units" means a price difference, not broker points. For XAUUSD, 0.25 means 25 cents.
It does not mean 25 MT5 points. A spread or slippage value smaller than the tick size is
rejected as a likely unit mistake.

## 3. Runtime config `costs` section

```json
"costs": {
  "enabled": true,
  "spread_price": null,
  "commission_per_lot_round_turn": null,
  "slippage_price": 0.05,
  "slippage_on": "ENTRY_AND_STOP"
}
```

- `null` or omitted values come from the instrument defaults. A value that is missing in both
  places resolves to `0`, its source is recorded as `NOT_CONFIGURED`, and the result carries a
  warning.
- `slippage_on`:
  - `ENTRY_AND_STOP` (default) applies slippage to every non-limit fill: the entry, stop exits
    and market exits.
  - `NONE` turns slippage off.
  - Take-profit fills never slip.
- **Backward compatibility.** A config without `costs` (old API calls, old presets, stored
  runs) runs exactly as before, with no costs. `{"enabled": false}` behaves the same.
  Admin runtime presets store and apply the section like the other sections.
- **Resolved before execution.** The service resolves the settings once and validates the
  price basis, the values and the LOTS instrument spec before the engine runs. It saves the
  exact settings (values, source of each value, price basis, model version) in the run's
  runtime config and in `summary.cost_model`.

## 4. Fill model (BID candles)

`S` is the spread, `L` the slippage, and every price is a BID candle price.

| | LONG | SHORT |
| --- | --- | --- |
| Entry | `open + S + L` (buys at ask) | `open − L` (sells at bid) |
| Stop triggers when | bid `low ≤ stop` | ask `high + S ≥ stop` |
| Stop fill | `stop − L` | `stop + L` |
| Target triggers when | bid `high ≥ target` | ask `low + S ≤ target` |
| Target fill (limit) | `target` | `target` |
| Market exit (opposite signal, end of data) | `bid − L` | `bid + S + L` (buys at ask) |
| Partial exit (limit at the R level) | fills at the level once bid reaches it | fills at the level once ask reaches it |

Each cost is charged exactly once:

- **Spread** is paid once per round turn. A long pays it at entry. A short pays it on a market
  exit. On a short's stop or target exit, the spread shows up in *when* the exit triggers, not
  in the fill price.
- **Commission** is `commission_per_lot_round_turn × lots closed`, charged per closing leg.
  Partial exits therefore pay for the volume they actually close.

The strategy's levels are untouched. Stop, target, sizing, risk amount and the planned R come
from the intended (signal) entry price. A trade's `entry_price` and `exit_price` stay the
intended prices. The executed prices are recorded separately.

## 5. Calculations and stored fields

Converting a price distance to money: `(distance / tick_size) × tick_value_per_lot × lots`.
Each part is computed with `Decimal`:

```
gross_pnl = intended entry → intended exit level (stop/target level, or bid for a market exit)
net_pnl   = gross_pnl − spread_cost − slippage_cost − commission_cost
```

**Per trade** (engine `Trade`, the `trades` table, the `performance_metrics.trade_details`
JSON, the report APIs):

- `gross_pnl`, `spread_cost`, `commission_cost`, `slippage_cost`, `total_cost`
- `intended_entry_price`, `fill_entry_price`, `intended_exit_price`, `fill_exit_price`
- `pnl` is **net**. The equity curve, drawdown, win rate, Sharpe, the P&L calendar and every
  other existing consumer use it unchanged.

**Run summary:**

- `gross_pnl`, `total_spread_cost`, `total_commission_cost`, `total_slippage_cost`,
  `total_costs`, `avg_cost_per_trade`
- `costs_pct_of_gross_profit`: total costs ÷ the sum of positive gross trade P&L × 100
- `cost_model`: the resolved settings

## 6. Funded backtests

The funded source run uses the same resolved runtime config as a standard run. Its trades are
therefore generated with the same spread-aware triggers. A short stopped out only by the
spread exists in the source trades as well.

- The simulator receives the same resolved `costs` and validates them again.
- Source trades carry intended prices only, with no costs inside them. For each trade, the
  simulator:
  1. sizes the position at the funded lot size from the intended entry and stop,
  2. computes gross P&L at that funded lot size,
  3. deducts costs once, at that funded lot size.
- Daily drawdown, maximum drawdown, phase targets, consistency and payout rules all read the
  **net** P&L.
- Each funded trade stores `gross_pnl`, `spread_cost`, `commission_cost`, `slippage_cost` and
  `total_cost`. The funded summary carries the same totals and `cost_model`.
- The exit fill type comes from the source exit reason: `SL` / `STOP_LOSS_HIT` → stop,
  `TAKE_PROFIT_HIT` → target, `OPPOSITE_SIGNAL` / `END_OF_BACKTEST` → market. An unknown
  reason is refused, never guessed.

Known funded limitations, all unchanged by this work:

- The funded lot is sized on the stop distance alone. Costs come on top, so a stop-out can
  lose slightly more than the effective risk amount. The floors still use the true net equity,
  so the drawdown rules are not weakened. `cost_sizing_note` in the summary records this.
- As before, the funded simulator settles each source trade from entry to final exit at the
  full funded size. It does not replay source partial exits.

## 7. Old results and comparing gross with net

- Stored results are never recalculated. Runs made before this change have no cost fields,
  so the APIs return their rows exactly as before. Their `pnl` is **gross**: it was a zero-cost
  run.
- New runs without costs store `summary.cost_model = {"enabled": false, ...}`.
- To compare an old result with a new one, run the new backtest with the same inputs and costs
  enabled. Compare the old `net_pnl` with the new `summary.gross_pnl`; these should match
  closely. The difference down to the new net P&L is `summary.total_costs`. For shorts, the
  trade list itself can differ, because a stop that the spread reaches now closes the trade.
- **The cost settings are fixed for the whole run.** There is no variable spread and no
  session- or news-time widening. MT5's per-bar spread is not stored.

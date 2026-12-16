# Read a Backtest Report

How to read the full report of one backtest, check single trades and export the results.

## What this page is for

Each completed backtest has a report with its main metrics, trading costs, a daily PnL calendar, equity and drawdown curves, every simulated trade and export options. Open it with **View Full Detailed Report** after a run, or **View Report** in [Backtest History](/backtest-history).

All numbers are hypothetical results on historical data and do not guarantee future performance.

## Main metrics

- **Net PnL** and **Return %:** the result over the whole run.
- **Win Rate:** share of winning trades.
- **Sharpe:** return relative to volatility.
- **Drawdown:** the largest fall from a previous peak. Always read it together with the return: a high return with a deep drawdown may be hard to live with.
- **Trades:** number of trades.

**Performance Breakdown** adds **Initial Capital**, **Final Capital**, **Gross Profit**, **Gross Loss**, **Profit Factor** (gross profit divided by gross loss), **Expectancy** (average result per trade), **Avg Win** and **Avg Loss**.

**Trade Outcome** shows **Winning Trades**, **Losing Trades**, **Breakeven Trades**, **TP Hits**, **SL Hits**, **Best Trade**, **Worst Trade** and **Avg R**.

## Costs and the PnL calendar

- **Trading Costs:** spread, commission and slippage recorded for this run, with the price basis it ran with.
- **PnL Calendar:** the net result of each day, with **Total Days**, **Green Days**, **Red Days**, **Best Day**, **Worst Day** and **Total Daily PnL**.

## Charts

- **Equity Curve:** the account value over the run, net of trading costs.
- **Drawdown Curve:** every decline from a peak. The deepest point is the maximum drawdown.

## Trades

**Trade List** shows every simulated trade with entry and exit time (IST), side, size, prices, net PnL, final capital and exit reason.

- **View** opens **Trade Transparency**: trade summary, **Costs & Fills**, **Risk Calculation** and **Price Levels**.
- **Chart** opens **Trade Chart Verification**: the trade on real candles with entry, stop-loss, target and exit, plus the signal reason. **Snapshot** downloads the chart as a PNG.

## Settings used

**Runtime Settings Snapshot** shows the main settings of the run. **View Runtime Details** opens every risk, execution, trade management, strategy and filter setting used, so you can repeat the test. Older backtests may not have a snapshot.

## Export and AI analysis

- **Trades CSV:** the raw trade list.
- **Export Excel:** a full workbook with trades and daily PnL.
- **Export PDF:** choose **Download Executive PDF** (short summary) or **Download Full Audit PDF** (complete trade verification).
- **Rerun** opens the Backtest Studio with the same strategy and instrument.
- **Analyze with AI** gives an evidence-based review of the run. It is available on paid plans; monthly analyses depend on the plan.

## Common problems

- **Unable to load report.** Click **Retry**, or go **Back to History** and open it again.
- **No candle data found for this trade window.** Market data is missing for that trade. Contact support.
- **Unable to load chart context for this trade.** Close the chart and try again.
- **Full Audit PDF is taking too long.** Use **Export Excel** for complete trade data.
- **No trades are available to export.** The run had no trades. Try a longer date range.

**Related guides:**

- [Run a backtest](/help/run-a-backtest)
- [Backtest history](/help/backtest-history)
- [Reports](/help/reports)

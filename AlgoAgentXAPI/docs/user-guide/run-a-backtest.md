# Run a Backtest

Test a strategy on historical candles in the Backtest Studio.

## What this page is for

The [Backtest Studio](/backtest) runs a strategy on historical market data. You choose a strategy, a market and dates, check the data and the credit cost with a preview, and then run the test in the background.

The **Standard** tab tests with normal capital. The **Funded / Prop** tab tests against prop-firm rules, see [Funded backtest](/help/funded-backtest).

## Before you start

- Each run costs **credits**. The exact cost is shown before you run.
- The bar at the top shows your total credits, the split between **Subscription** and **Wallet** credits, and the **Order** they are used in. **Manage credits** opens [Credits](/credits).
- Your plan can limit backtests per day, backtests running at the same time and the maximum date range. When a limit applies, the bar shows it, for example **Daily limit resets at 00:00 UTC**.

## Step by step

1. **Strategy.** Pick a strategy in **Strategy**. The list is grouped into your strategies, assigned strategies, platform templates and community strategies. Chips under it show the stop-loss method and reward-to-risk ratio.
2. **Market and Dates.** Choose the **Instrument** and **Timeframe**, then a date preset (**1M**, **3M**, **6M**, **1Y**, **YTD**, **Max available**) or a **Start Date** and **End Date**. Presets only use dates for which data is stored; **Stored candles** shows the available range.
3. **Risk and Execution.** Enter the **Initial Capital**. It affects position size, the equity curve and drawdown. Chips show the position sizing mode, risk per trade, maximum open positions and daily trade cap.
4. **Trading Costs.** For lot-based Forex/CFD instruments, tick **Apply trading costs** to include spread, commission and slippage. Leave a field empty to use the instrument default. Other instruments run without costs.
5. **Advanced Filters (optional).** Turn the switch on to test only certain weekdays, a session (**Asian Session**, **London Session**, **New York Session**) or a **Custom Time Window**. When off, every candle in the range is used.
6. Click **Preview Data** in the **Run Summary** card. The preview checks data coverage and shows **Run cost** and your balance **After run**.
7. Click **Run Backtest · N credits**. The run continues on the server even if you leave the page.
8. When it finishes, **Backtest Result** shows PnL, Return %, Win Rate, Sharpe, Drawdown and Trades. Click **View Full Detailed Report**, **Open Backtest History** or **Run Another Configuration**.

If you change any setting after the preview, the summary says **Settings changed since the last preview** and the button becomes **Re-preview**.

## Strategy settings

**Strategy Settings** (step 1) and **Edit risk & execution** (step 3) open the **Strategy Runtime Settings** drawer with the tabs **Risk**, **SL / TP**, **Execution**, **Trade Mgmt** and **Strategy Params**. Changes apply to this run only. Choose a **Runtime Preset** or keep **Strategy Default**, and use **Reset to Defaults** to undo. Click **Apply Settings** to close the drawer.

Useful fields: **Capital Risk %**, **Position Size Mode** (Risk Based, Fixed Lot or Fixed Quantity), **RR Ratio**, **SL Mode**, **Max Trades Per Day**, **Max Open Positions**, break-even, trailing stop and partial exit. Hover the help icon next to any field for an explanation.

## Common problems

- **Select a strategy.**, **Select an instrument.**, **Select a timeframe.** or **Select a valid date range.** Fill the field listed in the warning box.
- **End date must be after start date.** Fix the dates or use a preset.
- **Preview Data First.** Run the preview before running the backtest.
- **Data missing** or **Market data is missing for this instrument/timeframe/date range.** Choose a shorter range or another instrument. Contact support if you need the data.
- **No candles are stored for this instrument and timeframe yet.** Choose another instrument or timeframe.
- **Your backtest credits are insufficient.** Shorten the date range, or use **View Plans**, **Buy Credits** or **Review Balance**.
- Button shows **Fix trading costs.** A cost value is invalid. Correct it, set all costs to 0, or turn costs off.

**Related guides:**

- [Read a backtest report](/help/backtest-report)
- [Credits and plans](/help/credits-and-plans)
- [Funded backtest](/help/funded-backtest)

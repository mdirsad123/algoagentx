# Funded (Prop-Firm) Backtest

Simulate a strategy under funded-account rules: profit target, drawdown limits and challenge phases.

## What this is for

Prop-firm accounts have strict rules such as a daily loss limit, a maximum drawdown, a profit target and a minimum number of trading days. A funded backtest checks how a strategy would have behaved under those rules on historical data, and whether any rule would have been breached.

It is a simulation, not an official prop-firm result, and it does not guarantee that you will pass a challenge. Open it in the [Backtest Studio](/backtest?type=funded) with the **Funded / Prop** tab. It uses the same candle-based credit cost as a standard backtest.

## Set up a funded account profile

1. Click **Add Funded Account**.
2. Under **Account**, enter **Profile Name**, **Provider Name**, **Account Size**, **Currency**, **Challenge Type** and an optional **Description**.
3. Under **Firm Rules**, set the **Rule Timezone**, **Daily Reset Time** and what the profit target is measured on.
4. Under **Challenge Phases**, set for each phase the **Profit Target %**, **Daily Drawdown %** and mode, **Maximum Drawdown %** and mode, **Minimum Trading Days** and **Qualifying Day Mode**. Use **Add Phase** for more phases. Instant accounts have payout rules instead.
5. Click **Save Account**.

Use your firm's own rule sheet. You can **Edit**, **Duplicate** or **Deactivate** a profile later. Saving creates a new version; results already run keep the rules they ran with.

## Run a funded simulation

1. **Funded Account:** select the profile and the **Phase To Simulate**.
2. **Strategy & Market:** choose **Strategy**, **Instrument**, **Timeframe**, **Start Date** and **End Date**.
3. **Account Risk Management:** choose the **Risk Mode** and **Risk Per Trade %**, and an optional **Loss-Boundary Safety Buffer %**. The simulation can reduce the effective risk when the remaining daily or maximum drawdown room is smaller than the requested risk.
4. **Trading Costs:** as in a standard backtest.
5. **Runtime Settings & Advanced Filters:** optional.
6. In **Rules Preview & Run**, click **Preview Funded Backtest**, check **Run cost** and **Balance after**, then click **Run Funded Backtest**.

## Read the result

The **Funded Result** card shows the outcome, the current phase, funded trades, balance, trading days and qualifying days. **Phase Result** shows each phase's status and target progress. Possible outcomes include a rule breach, a calculated pass-ready state, or an incomplete result when the date range ended before all requirements were met.

**View Funded Report** opens the full **Funded Backtest Report**: **Daily Performance**, **Account & Rules**, **Challenge Timeline**, **Failure Analysis** or **Unmet Requirements**, **Funded Balance / Equity Curve**, **Risk Management**, **Daily Records**, **Funded Trades** and the **Funded Rule Timeline**. Use **New Simulation** to start again.

Funded runs are listed on the **Funded** tab of [Backtest History](/backtest-history?type=funded).

## Common problems

- **No funded accounts yet.** Click **Add Funded Account**.
- **Profile name is required.** or **Account size must be greater than zero.** Fill the field.
- **Profile needs correction:** a required phase has a 0% profit target. Edit the profile.
- **Available credits are insufficient for this funded backtest.** Shorten the range or add credits.
- **A funded-account rule was breached.** The strategy broke a rule in this period. Read **Failure Analysis**.

**Related guides:**

- [Run a backtest](/help/run-a-backtest)
- [Backtest history](/help/backtest-history)

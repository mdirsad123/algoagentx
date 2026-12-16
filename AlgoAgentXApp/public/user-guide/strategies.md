# Strategies

Find a strategy to test: platform templates, community strategies, or your own.

## What this page is for

Every backtest starts with a strategy. On [Strategies](/strategies) you can use a template published by the AlgoAgentX team, a strategy published by another trader, build your own, or ask our team to build one for you.

The page has four tabs: **Create Strategy**, **Templates**, **Request Strategy** and **My Strategies**.

## Templates and community strategies

Open the **Templates** tab to see **Template Strategies**. Each card shows the strategy name, its description and backtest metrics such as **Win Rate**, **Sharpe Ratio**, **Total Trades** and **Profit Factor**. These metrics are hypothetical results from past data.

- **View Details** opens the strategy page with its exact rules (**Entry Rules**, **Exit Rules**, **Risk Rules** and more) and its default **Runtime Settings**. Read them before you test.
- **Backtest Strategy** opens the Backtest Studio with this strategy already selected.
- **Request Similar** opens the request form.

Below the templates, community strategies are published by other traders and verified for backtesting. Their source code stays private.

## Build your own strategy

Open **Create Strategy** and choose a method:

- **Indicator Builder:** pick indicators and rules visually. No code required.
- **Python Code:** write or paste a strategy class in the editor.
- **Upload .py File:** bring an existing strategy file from your computer.

Fill **Strategy details** (**Strategy name** is required; **Market**, **Timeframe**, **Strategy type** and **Description** are optional).

With the Indicator Builder you set **1 · Indicators**, **2 · Entry conditions**, **3 · Exits** and **4 · Risk management**. The **Strategy logic preview** describes the rules in plain words and **Generated Python** shows the code.

Click **Save to my account** to keep a private draft. For Python, see the [Strategy Authoring Guide](/guides/STRATEGY_AUTHORING_GUIDE.md).

## Verification

Before you can backtest your own strategy, it must pass verification. Click **Save & verify** (or **Verify**). Verification runs your saved version in an isolated sandbox and checks syntax, the class, signal output and warm-up.

Status labels:

- **Draft · not verified:** saved, not checked yet.
- **Verification queued** and **Verifying…:** in progress.
- **Verification failed:** open **View result** to see why, fix it and **Verify again**.
- **Backtest ready:** you can now backtest it.

Verification is for backtesting only. It is not approval for live trading, brokers or deployment.

## My Strategies

**My Created Strategies** lists the strategies you built. They are private until you publish them, and your source code is never shared. Publishing lets other users discover and backtest the strategy. You can also archive a strategy and restore it later.

The number of active custom strategies depends on your plan. When you reach the limit, archive a strategy or upgrade.

The same tab also lists your strategy requests and the strategies built from them. See [Request a strategy](/help/strategy-requests).

## Common problems

- **No Template Strategies Yet:** the team has not published templates yet. Build your own or send a request.
- **Add a strategy name (2+ characters).** Enter a name before saving.
- **Python source has failing contract pre-checks.** Fix the code before verifying.
- **Archive a strategy or upgrade to create more.** You have reached your plan's limit.

**Related guides:**

- [Run a backtest](/help/run-a-backtest)
- [Request a strategy](/help/strategy-requests)

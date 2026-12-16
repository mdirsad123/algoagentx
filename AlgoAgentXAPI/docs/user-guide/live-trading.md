# Live Trading Deployments (Approved Accounts Only)

Run a verified strategy on a connected broker account, in DEMO or approved LIVE mode.

## Who can use live trading

Live trading is a restricted feature. It needs a plan that includes it, an active subscription, administrator authorization for your account, and a connected broker account (see [Brokers](/help/brokers)). Without access, [Live Trading](/live-trading) shows **Access Restricted**, **Upgrade Required** or **Subscription required**.

Automated trading can lose money quickly. Past backtests do not guarantee future results. Always start in **DEMO** mode.

## Create a deployment

1. On Live Trading, click **New Deployment**.
2. Under **Account Type**, choose **Standard Broker Account** or **Funded / Prop Account**.
3. Enter a **Deployment name**, choose the **Deployable strategy**, set **Mode** to **DEMO**, and choose the **Broker account**, **Instrument** and **Timeframe**.
4. Set the risk limits: **Risk per trade**, **RR ratio**, **Max daily loss**, **Max trades per day** and **Max open positions**.
5. Click **Create Deployment**.

## Monitor and control

The list shows **Running deployments**, **Open positions**, **Today PnL**, **Signals today** and **Orders today**, with **View**, **Start**, **Pause**, **Stop** and **Delete** for each deployment.

The deployment page shows **Live Engine Status**, **Strategy Runner**, **Broker Summary**, **Open Positions**, **Recent Signals**, **Recent Orders** and **Technical Logs**. **Run Full Dry Test** checks the latest signal, stop-loss, target and size without sending an order; the deployment must be started first.

## Change settings

Open **Settings** on the deployment page. **Deployment Settings** includes **Name**, **Mode**, **Broker Account**, **Instrument**, **Timeframe**, **Risk per Trade** (default recommended: 1%), **RR Ratio**, partial exit, **Max Daily Loss** and **Max Trades / Day**. Stop the deployment before you change the mode, broker account, instrument or timeframe. Click **Save Settings**.

You can also turn on **Live Trade Telegram Alerts** for trade notifications.

## Common problems

- **Access Restricted**, **Upgrade Required** or **Subscription required.** Live trading is not enabled for your account or plan.
- **Connect a broker account before creating DEMO or LIVE deployments.** See [Brokers](/help/brokers).
- **Stop the deployment before changing ...** Stop it, change the setting, then start it again.
- **Start deployment before running full dry test.** Click **Start** first.

Trading involves substantial risk of loss.

**Related guides:**

- [Brokers](/help/brokers)
- [Strategies](/help/strategies)

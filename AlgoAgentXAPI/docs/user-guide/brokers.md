# Brokers (Approved Accounts Only)

Connect, test and manage broker accounts.

## Who can use brokers

Broker integration is a restricted feature. It is enabled only for eligible accounts that an administrator has individually authorized, and it is not part of standard plans. The number of connections also depends on your plan. Without access, [Brokers](/brokers) shows **Access Restricted** or **Upgrade Required**. To ask for access, create a **Broker** support ticket.

You do not need a broker for backtesting.

## Connect a broker

1. Click **Connect Broker**.
2. Choose a provider from **Cloud Brokers**, **Crypto API Brokers** or **Forex / MT5 Brokers**. Providers marked **Coming Soon** cannot be connected yet.
3. Complete the setup flow for that provider (below) and save.

Secrets are stored encrypted and are never shown again after you save them.

## Setup flows

- **MT5 Agent (MetaTrader 5):** install MetaTrader 5 on a Windows PC or VPS, log in to your broker, enable Algo Trading, and install the AlgoAgentX MT5 Agent. Enter an **Account Label** and click **Save & Generate Agent Token**, then paste the token into the agent. Copy the token immediately: it is shown only once.
- **OAuth brokers (for example Upstox, cTrader):** enter the **Client ID / API Key** and **Client Secret** from your broker developer app, use the **Redirect URI** shown exactly as given, and click **Save & Open OAuth**. For cTrader, select the trading account to use after login.
- **Crypto exchanges:** enter the **API Key**, **API Secret** (and **API Passphrase** for OKX). Create API keys with read and trade permission only. Never enable withdrawal permission.
- **TradeLocker:** enter your login details and server, click **Fetch Accounts**, select an account and save.

## Manage a connection

Each account card shows its status: **Connected**, **Pending Auth**, **Sync Required**, **Agent Offline**, **Error** or **Disconnected**, and when it last connected.

- **Test** checks the connection.
- **Sync** refreshes account data.
- **Reconnect** and **Edit** update the connection. For security you must re-enter secrets.
- **Delete** removes the account and clears its credentials. It is blocked while active deployments use the account.

## Common problems

- **Access Restricted** or **Upgrade Required.** Broker access is not enabled for your account.
- **Agent Offline.** Start MetaTrader 5 and the MT5 Agent on your Windows PC or VPS.
- **This broker is coming soon.** Choose another provider.
- **Enter the Client Secret again before reconnecting.** Re-enter the secret.
- **This broker is used by active deployments.** Stop those deployments first.

Trading involves substantial risk of loss.

**Related guides:**

- [Live trading](/help/live-trading)
- [Alerts](/help/alerts)

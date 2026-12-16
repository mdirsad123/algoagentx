# Real-Time Price Alerts

Get a Telegram or WhatsApp message when price crosses a level or enters a zone.

## Who can use alerts

Alerts must be included in your plan and enabled for your account. If they are not, the sidebar shows **Upgrade** next to **Alerts**, and the page shows **Upgrade Required** or **Access Restricted**.

Alerts read live prices from a **connected broker account**. Broker connection is a restricted feature, enabled only for accounts an administrator has authorized. See [Brokers](/help/brokers).

Alerts only notify you. They never place trades.

## Connect Telegram

1. Create a bot with BotFather in Telegram and start a chat with it.
2. On [Alerts](/alerts), under **Telegram Setup**, enter your **Telegram Chat ID** and click **Save Chat ID**.
3. Send a test message. A successful test means the Telegram API accepted the message; it is not a delivery receipt from your phone.

WhatsApp works the same way under **WhatsApp Setup** with your **Destination WhatsApp Number** in international format (for example +919876543210), when WhatsApp is configured on the platform.

## Create an alert

1. Under **Create Alert**, choose the **Feed / Provider** and the **Broker Account** that supplies prices.
2. Search and pick the **Symbol / Instrument**.
3. Choose a **Condition**: **Crossing Up**, **Crossing Down**, **Entering Zone** or **Leaving Zone**.
4. Enter the **Target Price**, or the zone low and high.
5. Choose the **Frequency** (once or recurring). For recurring alerts, set the **Cooldown (seconds)** and **Rearm Distance**. Optionally set an **Expiration (optional, IST)**.
6. Optionally click **Enable Approach** and set the **Approach Distance** to get one early warning before price reaches the target or zone. The distance is an absolute price; for gold, 3 means 3 dollars away.
7. Turn on **Telegram** or **WhatsApp** and click **Create & Arm Alert**.

## Status and history

The health row at the top shows whether the alert service and market feed are working. **Active Alerts** lists what is being watched, and stays active even if you close the browser. **Alert History** lists every trigger with exact times; click a row for **Alert Event Timing**.

## Common problems

- **Select the connected broker account that supplies live prices.** Connect a broker account first.
- **Enable Telegram or WhatsApp for this alert.** Turn on at least one channel.
- **Enter your Telegram chat ID.** Complete Telegram Setup.
- **Enter a valid target price.** or **Zone Low must be below Zone High.** Fix the price fields.
- **Real-time alert protection is not fully healthy.** Alerts are stored but may not fire. Contact support.

**Related guides:**

- [Brokers](/help/brokers)
- [Notifications](/help/notifications)

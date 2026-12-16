# [AA-12] Alerts and Notifications

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-12` |
| Route | `/alerts`, `/notifications` |
| How to get there | Sidebar: Trading > "Alerts". Notifications: bell icon in the top bar ("Open notifications") |
| Audience | Experienced user |
| Plan or approval needed | **Alerts:** plan feature (sidebar shows "Upgrade" when missing; page shows "Upgrade Required" or "Access Restricted"). Alerts also need a **connected broker account** for live prices, and brokers are restricted to approved accounts. **Notifications:** none |
| Length | 4-5 minutes |
| Recording file | `AA-12_alerts_notifications.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-11` / `AA-13` |
| Code checked | `app/(user)/alerts/page.tsx`, `app/(user)/alerts/layout.tsx`, `components/feature-access/FeatureGate.tsx`, `features/notifications/NotificationsClient.tsx`, `components/layout/NotificationBell.tsx` on 2026-12-15 |

> **Publishing note:** because alerts need a connected broker account, publish the alerts part as **unlisted** until
> broker access is generally available. The notifications part can be public. Consider splitting into two videos.

## 2. Page guide

**What this page is for:** Real-Time Alerts watch the live price and send a Telegram or WhatsApp message when price
crosses a level or enters a zone. Notifications list in-app updates about support, trading, billing and the system.

**After this video, the viewer can:**

- Connect Telegram and create a price or zone alert
- Read the alert status and history
- Use the notifications list and mark items read

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Real-Time Alerts" health row: "Alert Worker", "Market Feed" ... | Shows whether alert protection is healthy | Read |
| "Create Alert": "Feed / Provider", "Broker Account", "Symbol / Instrument" | Where the price comes from | Demo broker account |
| "Condition": "Crossing Up", "Crossing Down", "Entering Zone", "Leaving Zone" | Trigger type | "Crossing Up" |
| "Target Price" (or zone low/high) | Level | A round level near the current price |
| "Frequency", "Cooldown (seconds)", "Rearm Distance", "Expiration (optional, IST)" | Once or recurring | Once |
| "Approach Alert Phase 2A": "Enable Approach", "Approach Distance" | One early warning before the target. "For Gold, 3 means $3 away." | Optional |
| Channel toggles "Telegram", "WhatsApp", "Browser Push" (not enabled) | Where alerts go | Telegram on |
| "Create & Arm Alert" / "Save Changes" | Saves and arms the alert | Click |
| "Telegram Setup": "Telegram Chat ID", "Save Chat ID", test button | Connect Telegram via BotFather | Demo chat ID, blurred |
| "WhatsApp Setup": "Destination WhatsApp Number", "Save Number" | Twilio WhatsApp | Skip in recording |
| "Active Alerts" table, "Alert History", "Alert Event Timing" dialog | Status and past triggers | Read |
| Notifications: "Unread only" / "Show all", "Mark all read", "Refresh", "Mark read", delete icon | Manage notifications | |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Upgrade Required" | Plan does not include alerts. "View plans" |
| "Access Restricted" | Access not enabled for this account. Contact support |
| "Select the connected broker account that supplies live prices" | Connect a broker first (restricted feature) |
| "Enable Telegram or WhatsApp for this alert" | Turn on a channel |
| "Enter your Telegram chat ID" | Complete Telegram Setup |
| "Zone Low must be below Zone High" | Fix the zone |
| "Real-time alert protection is not fully healthy." | Alerts are stored but may not fire. Open a support ticket |
| "No notifications found." | Nothing yet, or "Unread only" is on |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: alerts feature enabled; a DEMO broker account connected by an administrator; Telegram chat ID of a test chat `CHECK IN LIVE APP`
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden: blur chat ID, WhatsApp number and broker account label
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: nothing on this page places orders. Do not show the WhatsApp Setup technical text about Twilio variables

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:20 | Open `/alerts` | "Real-Time Alerts", health row | "Alerts watch the live price for you and message you on Telegram when it reaches your level. Alerts need a plan that includes them and a connected broker account for prices." | Title card "Alerts" |
| 2 | 0:20-0:50 | Scroll to "Telegram Setup", type the chat ID, "Save Chat ID", click the test button | Success message | "First connect Telegram. Create a bot with BotFather, start a chat with it, and save the chat ID here. Send a test to check it works." | Blur chat ID |
| 3 | 0:50-1:40 | In "Create Alert": choose "Broker Account", search "Symbol / Instrument", "Condition" "Crossing Up", "Target Price" | Form filled | "Now create an alert. Pick the broker account that supplies prices, the symbol, the condition, and the price." | Blur account label |
| 4 | 1:40-2:10 | Click "Enable Approach", set "Approach Distance" | Approach card | "Optionally, turn on an approach alert: one early warning when price gets close." | |
| 5 | 2:10-2:30 | Turn "Telegram" on, click "Create & Arm Alert" | "Alert created and armed" | "Choose Telegram, then Create and Arm." | |
| 6 | 2:30-3:00 | Scroll to "Active Alerts" and "Alert History", open one history row | Tables, "Alert Event Timing" | "Active Alerts shows what's being watched. Alert History shows every trigger with exact times." | |
| 7 | 3:00-3:40 | Click the bell icon, then open `/notifications` | Bell dropdown, Notifications page | "Separate from alerts, the bell shows in-app notifications: support replies, billing and strategy updates. Open the full list to filter unread items." | |
| 8 | 3:40-4:00 | Click "Unread only", then "Mark all read" | List updates | "Mark them read one by one, or all at once." | |
| Last | 4:00-4:15 | | | "Alerts only notify you; they don't place trades. Next: getting help from support." | End card |

## 5. YouTube details

- Title: `AlgoAgentX Price Alerts on Telegram, and Notifications`
- Chapters: `0:00 Intro`, `0:20 Connect Telegram`, `0:50 Create an alert`, `2:30 Alert history`, `3:00 Notifications`
- Thumbnail: headline `Price Alerts on Telegram`, picture: illustration of a phone with an alert (no real screen)

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| None planned while alerts need a restricted broker connection | | | |

### Screenshots for ads

None. Alerts depend on broker connection, which must not be advertised.

### Reel from script

None planned.

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, and no "risk-free"
- [ ] Plan requirement and broker connection requirement are said aloud
- [ ] Visibility set to unlisted if broker access is still restricted
- [ ] No private data is visible in any frame (chat ID, phone number, account label)

Status is tracked only in `video_guide/README.md`.

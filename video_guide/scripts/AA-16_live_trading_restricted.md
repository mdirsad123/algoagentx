# [AA-16] Live Trading Deployments (Restricted: Approved Accounts Only)

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.
>
> **Unlisted only.** Live trading is enabled only for accounts an administrator has authorized. Record with a **DEMO**
> deployment only. Never show a real-money order. No clips, Reels or ad screenshots.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-16` |
| Route | `/live-trading`, `/live-trading/new`, `/live-trading/[deploymentId]`, `/live-trading/[deploymentId]/settings` |
| How to get there | Sidebar: Trading > "Live Trading" |
| Audience | Authorized accounts only |
| Plan or approval needed | Plan with live trading ("Live Trading is available on the Pro plan and above." `CHECK IN LIVE APP`), administrator approval, and a connected broker account (`AA-15`) |
| Length | 5-6 minutes |
| Recording file | `AA-16_live_trading.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-15` / none |
| Code checked | `app/(user)/live-trading/page.tsx`, `.../new/page.tsx`, `.../[deploymentId]/page.tsx`, `.../[deploymentId]/settings/page.tsx`, `app/(user)/live-trading/layout.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Deploy a verified strategy to a connected broker account in DEMO (or, for approved
accounts, LIVE) mode, then monitor, pause and stop it.

**After this video, the viewer can:**

- Create a DEMO deployment
- Start, pause and stop it, and read its status
- Change deployment and risk settings safely

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Live Trading": "Monitor DEMO and approved LIVE broker deployments.", "New Deployment" | List and create | |
| Tiles "Running deployments", "Open positions", "Today PnL", "Signals today", "Orders today" | Overview | Blur PnL |
| Table actions "View", "Start", "Pause", "Stop", "Delete" | Control a deployment | |
| "Create Live Deployment": "Account Type" ("Standard Broker Account", "Funded / Prop Account") | Account policy | Standard |
| "Deployment name", "Deployable strategy", "Mode", "Broker account", "Instrument", "Timeframe" | Deployment basics. "DEMO and LIVE deployments require a connected broker account." | "Demo EMA XAUUSD", Mode DEMO |
| "Risk per trade", "RR ratio", "Max daily loss", "Max trades per day", "Max open positions", "Allow short", "Auto trade enabled" | Risk limits | 0.5%, defaults |
| "Create Deployment" | Saves it | |
| Detail page: "Refresh", "Settings", "Live Engine Status", "Run Full Dry Test", "Strategy Runner", "Broker Summary", "Open Positions", "Recent Signals", "Recent Orders", "Technical Logs" | Monitor | Read |
| Settings page "Deployment Settings": "Name", "Mode", "Broker Account", "Risk per Trade" ("Default recommended: 1%."), "RR Ratio", "Max Daily Loss", "Max Trades / Day", "Advanced Mode", "Save Settings" | Change settings. Many fields need the deployment stopped first | Show |
| "Live Trade Telegram Alerts" | Trade notifications | Show only |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Access Restricted" / "Upgrade Required" | Not enabled for this account |
| "Subscription required" / "Live trading deployment is available for active subscribers." | Needs an active plan |
| "Connect a broker account before creating DEMO or LIVE deployments." | Connect one in `AA-15` |
| "Stop the deployment before changing ..." | Stop it, change the setting, start again |
| "Start deployment before running full dry test" | Start it first |

## 3. Before recording

- [ ] Demo account is open **with live trading approved**; a connected **DEMO** broker account; one verified strategy
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden: blur broker summary, balances, PnL, account numbers
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: **Mode LIVE**, any LIVE broker account, "Create Broker Deployment Instead" on old paper deployments. If the DEMO deployment places a demo order while recording, cut it

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:20 | Open `/live-trading` | "Live Trading" | "This video is for accounts approved for live trading. We use a DEMO account the whole time." | Title card "Deployments (approved accounts)" |
| 2 | 0:20-0:40 | Click "New Deployment" | "Create Live Deployment", "Account Type" | "A deployment runs a verified strategy on a connected broker account." | |
| 3 | 0:40-1:30 | Choose "Standard Broker Account", fill "Deployment name", "Deployable strategy", "Mode" DEMO, "Broker account", "Instrument", "Timeframe" | Form | "Give it a name, choose the strategy, and set the mode to DEMO. Always test in DEMO first." | Circle DEMO |
| 4 | 1:30-2:20 | Set "Risk per trade" 0.5%, "Max daily loss", "Max trades per day", leave "Auto trade enabled" off `CHECK IN LIVE APP` | Risk fields | "Set strict limits: a small risk per trade, a maximum daily loss, and a cap on trades per day." | |
| 5 | 2:20-2:35 | Click "Create Deployment" | Deployment page | "Create it." | |
| 6 | 2:35-3:20 | Click "Start", then "Run Full Dry Test" | "Live Engine Status", dry test details | "Start the deployment, then run a full dry test. It checks the latest signal, stop-loss, target and size without sending an order." | Blur broker summary |
| 7 | 3:20-4:00 | Scroll "Strategy Runner", "Open Positions", "Recent Signals" | Status panels | "Here you see the runner status, open positions and recent signals." | Blur PnL |
| 8 | 4:00-4:40 | Click "Settings", show risk fields and the hint "Stop the deployment before ...", then back | "Deployment Settings" | "To change the broker, instrument or timeframe, stop the deployment first." | |
| 9 | 4:40-5:00 | Back on the list, click "Pause", then "Stop" | Status changes | "Pause or stop a deployment at any time." | |
| Last | 5:00-5:20 | | | "Automated trading can lose money quickly. Past backtests do not guarantee future results, and trading involves substantial risk of loss." | End card, risk line |

## 5. YouTube details

- Visibility: **Unlisted**
- Title: `AlgoAgentX Deployments (Approved Accounts): Run a Strategy in DEMO`
- Chapters: `0:00 Access`, `0:20 Create a deployment`, `1:30 Risk limits`, `2:35 Start and dry test`, `3:20 Monitor`, `4:00 Settings`, `4:40 Pause and stop`
- Thumbnail: none needed (unlisted)

## 6. Reuse

None. Restricted feature: no clips, no Reels, no ad screenshots.

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, and no "risk-free"
- [ ] Approval requirement said at the start; DEMO mode visible throughout
- [ ] No real-money order or LIVE account in any frame
- [ ] Visibility is Unlisted
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

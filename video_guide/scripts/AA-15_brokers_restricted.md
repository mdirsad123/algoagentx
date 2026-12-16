# [AA-15] Brokers (Restricted: Approved Accounts Only)

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.
>
> **Unlisted only.** Broker connection is enabled only for accounts an administrator has authorized. Do not publish
> as a public video, do not cut clips or Reels from it, and do not use it in ads.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-15` |
| Route | `/brokers` |
| How to get there | Sidebar: Trading > "Brokers" (shows "Upgrade" or "Access Restricted" when not enabled) |
| Audience | Authorized accounts only |
| Plan or approval needed | Plan feature "brokers" **and** administrator approval. Number of connections depends on the plan ("Broker Connections") |
| Length | 4-5 minutes |
| Recording file | `AA-15_brokers.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | none / `AA-16` |
| Code checked | `app/(user)/brokers/page.tsx`, `app/(user)/brokers/layout.tsx`, `components/feature-access/FeatureGate.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Connect a broker account (Cloud, Crypto API or MT5 Agent), test it, sync it and manage it.
Secrets are stored encrypted and never shown again.

**After this video, the viewer can:**

- Connect a DEMO broker account with the right setup flow
- Test, sync, reconnect, edit and delete a connection

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Broker Accounts" header, "Connect Broker" | Start a connection | |
| Tiles "Total Accounts", "Connected", "Available Providers" | Counts | |
| Provider groups "Cloud Brokers", "Crypto API Brokers", "Forex / MT5 Brokers"; badges "Ready", "Coming Soon" | Choose a provider | An MT5 DEMO account |
| MT5 Agent: "Account Label", "Provider", "Trading Mode" (DEMO), "Save & Generate Agent Token", "Copy Agent Token" | Install the AlgoAgentX MT5 Agent on Windows or a VPS and paste the token | Token blurred |
| OAuth brokers (Upstox, cTrader): "Client ID / API Key", "Client Secret", "Redirect URI", "Save & Open OAuth" | Developer-app login | Not recorded |
| Crypto API: "API Key", "API Secret", "API Passphrase" (OKX). "Create API key with read/trade permission only. Do not enable withdrawal permission." | Exchange keys | Not recorded |
| TradeLocker: "Environment" (Demo), "Fetch Accounts", "Save TradeLocker Account" | Login flow | Not recorded |
| Account card: status badge ("Connected", "Pending Auth", "Sync Required", "Agent Offline", "Error", "Disconnected"), "Test", "Sync", "Reconnect", "Edit", "Delete" | Manage a connection | "Test" |
| "Delete broker account?" dialog | Removes the account and clears credentials. Blocked if used by active deployments | Show, then "Cancel" |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Access Restricted" / "Upgrade Required" | Not enabled for this account. Contact support |
| "This broker is coming soon. Connection flow is not implemented yet." | Choose another provider |
| Status "Agent Offline" | Start MetaTrader 5 and the MT5 Agent on the Windows PC or VPS |
| "For security, enter the ... Client Secret again before reconnecting." | Re-enter the secret |
| "This broker is used by active deployments." | Stop the deployments first |

## 3. Before recording

- [ ] Demo account is open **with broker access approved by an administrator**; one MT5 **DEMO** account and the MT5 Agent running on a test PC `CHECK IN LIVE APP`
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden: blur agent token, login ID, server name, account numbers, balances, every secret field
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: "Test Demo Order" (places a demo order; even demo orders are not shown in this video), "Delete" confirmation, any LIVE environment option

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:20 | Open `/brokers` | "Broker Accounts" | "This video is for accounts with broker access approved by our team. If you don't see this page, it isn't enabled for your account." | Title card "Brokers (approved accounts)" |
| 2 | 0:20-0:45 | Click "Connect Broker" | Provider groups | "Choose your broker type: cloud brokers, crypto exchanges, or MetaTrader 5 through our agent." | |
| 3 | 0:45-1:45 | Choose MT5, fill "Account Label", click "Save & Generate Agent Token" | Steps and the token panel "Copy this Agent Token now. It is shown only once." | "For MT5, install MetaTrader 5 and the AlgoAgentX MT5 Agent on a Windows PC or VPS, log in to your broker, enable Algo Trading, and paste this token into the agent. Copy it now; it's shown only once." | Blur token completely |
| 4 | 1:45-2:30 | On the PC, paste the token (screen recording of the agent, if allowed) | Agent connected | "Once the agent connects, the account card shows its status." | `CHECK IN LIVE APP` agent UI |
| 5 | 2:30-3:10 | On the account card click "Test", then "Sync" | Status "Connected", last connection result | "Use Test to check the connection, and Sync to refresh account data." | Blur balance and login |
| 6 | 3:10-3:40 | Point at "Reconnect", "Edit", "Delete"; open Delete, click "Cancel" | Dialog | "You can reconnect, edit or delete a connection. Credentials are encrypted and never shown again." | |
| 7 | 3:40-4:00 | Mention crypto keys | Crypto form text | "For crypto exchanges, create API keys with read and trade permission only. Never enable withdrawals." | Do not show real keys |
| Last | 4:00-4:15 | | | "Trading involves substantial risk of loss. Next: deploying a strategy in DEMO mode." | End card, risk line |

## 5. YouTube details

- Visibility: **Unlisted**
- Title: `AlgoAgentX Brokers (Approved Accounts): Connect an MT5 Demo Account`
- Chapters: `0:00 Access`, `0:20 Choose a broker`, `0:45 MT5 Agent`, `2:30 Test and sync`, `3:10 Manage`
- Thumbnail: none needed (unlisted)

## 6. Reuse

None. Restricted feature: no clips, no Reels, no ad screenshots.

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, and no "risk-free"
- [ ] Approval requirement said at the start
- [ ] Visibility is Unlisted
- [ ] No token, key, secret, login ID, server, account number or balance visible in any frame
- [ ] No order shown

Status is tracked only in `video_guide/README.md`.

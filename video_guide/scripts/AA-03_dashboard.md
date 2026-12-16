# [AA-03] Dashboard Tour

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-03` |
| Route | `/dashboard` |
| How to get there | Opens after sign-in. Sidebar: Overview > "Dashboard" |
| Audience | New user |
| Plan or approval needed | None. "Broker Accounts" and "Live Trading Status" panels show "Access Restricted" unless an administrator enabled them |
| Length | 3-4 minutes |
| Recording file | `AA-03_dashboard.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-02` / `AA-04` |
| Code checked | `app/(user)/dashboard/page.tsx`, `components/layout/Sidebar.tsx`, `components/layout/Topbar.tsx`, `components/layout/NotificationBell.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** One place for credits, plan, backtest results and recent activity, with quick links to
the next task.

**After this video, the viewer can:**

- Read the account overview cards and the backtest performance summary
- Find every main page from the sidebar and Quick Actions

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Welcome back, <name>" | Header | Demo name |
| "Refresh" | Reloads the summary | Click once |
| "Account overview": "Available Credits", "Subscription", "Completed Backtests", "Strategies Tested", "Strategies Available" | Main counts. Some cards link to their page | Read |
| "Backtest Performance" with "Standard" / "Funded" tabs | "Average Return", "Win Rate", "Profit Factor", "Max Drawdown", "Total Trades", "Failed Runs" (Funded adds "Challenge Pass Rate"). "Calculated from completed runs only." | Standard tab |
| "Best Backtest" | Your best completed run, links to its report | Read |
| "Backtest activity" | "Completed runs per week · last 12 weeks" chart | Hover a bar |
| "Run Backtest", "View History" | Shortcuts | |
| "Recent Activity" | Backtests, credits, subscription and strategy request updates | Read |
| "Strategy Workspace" | "Available to backtest", "Library strategies", "My strategies"; "View Strategies", "Request Strategy" | |
| "Broker Accounts", "Live Trading Status" | Restricted features. Without approval they show "Access Restricted" and "Contact Support" | Say they are restricted |
| "Quick Actions" | "Run Backtest", "Funded Backtest", "View Reports", "Backtest History", "Buy Credits / Pricing", "Connect Broker", "Deploy Strategy", "Support Ticket". Locked cards say "Requires administrator authorization" | Hover |
| Sidebar groups "Overview", "Trading", "Strategy & Research", "Account & Billing", "Support"; footer "Profile", "Settings" | Main navigation. Locked items show "Upgrade" | Point at them |
| Bell icon ("Open notifications") | Latest account updates | Mention |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Unable to load your dashboard" with "Retry" | Click "Retry" |
| "Showing the last loaded data. Refresh failed: ..." | Click "Retry" in the banner |
| "No completed backtests yet" | Run your first backtest (`AA-05`) |
| "Access Restricted" in broker or live panels | Normal for standard accounts |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: 4-6 completed standard backtests, at least one credit event
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden: blur "Available Credits"; demo display name only
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: "Connect Broker", "Deploy Strategy" (restricted)

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Show the dashboard. Do not click | "Welcome back, Demo Trader" | "The dashboard is your starting point: credits, results and what to do next, on one page." | Title card "Dashboard tour" |
| 2 | 0:15-0:45 | Hover each "Account overview" card | Five cards | "At the top: your available credits, your plan, how many backtests you've completed, how many strategies you've tested, and how many you can test." | Blur credits |
| 3 | 0:45-1:25 | Hover "Average Return", then "Max Drawdown" | "Backtest Performance" tiles | "Backtest Performance sums up your completed runs. It's calculated from completed runs only. Read the maximum drawdown next to the average return; one without the other doesn't tell you much." | Overlay "Hypothetical backtest". Circle Max Drawdown |
| 4 | 1:25-1:45 | Hover "Best Backtest", then a bar in "Backtest activity" | Best run and weekly chart | "Here's your best run, and a chart of how many tests you've run each week." | |
| 5 | 1:45-2:05 | Scroll to "Recent Activity" | Event list | "Recent Activity lists completed backtests, credit usage and plan changes." | |
| 6 | 2:05-2:25 | Scroll to "Strategy Workspace" | Counts and buttons | "Strategy Workspace shows how many strategies you can test. From here you can open the library or request a strategy." | |
| 7 | 2:25-2:45 | Show "Broker Accounts" and "Live Trading Status" | "Access Restricted" | "Broker accounts and live trading are restricted. They're only enabled for accounts an administrator has approved." | |
| 8 | 2:45-3:10 | Hover the "Quick Actions" cards | Eight cards, two locked | "Quick Actions take you to the most common tasks: run a backtest, view reports, buy credits or contact support." | |
| Last | 3:10-3:30 | Point at the sidebar groups and the bell | Sidebar | "Everything is also in the sidebar, grouped by task. Next: the strategy library." | End card |

## 5. YouTube details

- Title: `AlgoAgentX Dashboard Tour: Credits, Results and Shortcuts`
- Chapters: `0:00 Intro`, `0:15 Account overview`, `0:45 Backtest performance`, `1:45 Activity`, `2:05 Strategies`, `2:25 Restricted features`, `2:45 Quick actions`
- Thumbnail: headline `Your Dashboard`, picture `dashboard_overview`

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| Read drawdown with return | "Backtest Performance sums up your completed runs." | 25-35 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `dashboard_overview` | Overview cards and Backtest Performance | Name, credit number, broker and live panels |

### Reel from script

`reels/AA-03_reel_01.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] Backtests are called hypothetical, and drawdown is shown together with profit
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

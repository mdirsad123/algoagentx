# [AA-08] Reports

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-08` |
| Route | `/reports` |
| How to get there | Sidebar: Strategy & Research > "Reports". Dashboard Quick Actions "View Reports" |
| Audience | Experienced user |
| Plan or approval needed | None. PDF and Excel downloads may depend on the plan `CHECK IN LIVE APP` |
| Length | 2-3 minutes |
| Recording file | `AA-08_reports.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-07` / `AA-09` |
| Code checked | `app/(user)/reports/page.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Year-to-date research summary, recent backtest reports with downloads, account activity,
and a billing and credits summary.

**After this video, the viewer can:**

- Read the year-to-date backtest summary
- Download a report as PDF or Excel, or all recent runs as CSV
- Find credit and payment history

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Refresh", "Export All CSV" | Reload; download recent backtests as CSV | "Export All CSV" |
| Tabs "Overview", "Backtest Reports", "Activity", "Billing & Credits" | Sections | All four |
| "Backtest Research Mode" note | "These numbers are based on completed backtests and are for research purposes, not live account performance." | Read aloud |
| "Backtest Research Summary" tiles | "Total P&L YTD", "Average Win Rate", "Max Drawdown", "Total Backtests", "Total Trades", "Best Strategy", "Best Instrument" | Read |
| "Recent Backtest Reports" table | "View", "PDF", "Excel" per row; "Open History" | One PDF |
| "Recent Activity" | Account events | Read |
| "Billing & Credits" | "Current Credits", "Used This Month", "Added This Month", "Active Plan", "Recent Credit Events", "Recent Payments" | Blur numbers |

**Common problems**

| Message or problem | What to do |
|---|---|
| "No reports yet" / "Run your first backtest to generate performance reports and exports." | Click "Run Backtest" |
| "No billing activity yet" | Normal for a new account |
| Error with "Retry" | Click "Retry" |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: several completed runs this year; one credit top-up or usage event
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden: blur everything in "Billing & Credits"
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: nothing risky on this page. If the account has live trading, the Overview switches to "Live Trading Performance": do not record with such an account

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Open `/reports` | "Reports", Overview tab | "Reports pulls your research together: a yearly summary, downloads, and your credit history." | Title card "Reports" |
| 2 | 0:15-0:50 | Hover the "Backtest Research Mode" note, then the tiles | Note, tiles incl. "Max Drawdown" | "These numbers come from completed backtests this year. They are research results, not live account performance. Read the maximum drawdown next to the total profit." | Overlay "Hypothetical backtest" |
| 3 | 0:50-1:30 | Click "Backtest Reports", click "PDF" on one row | Table, download starts | "Here are your recent reports. You can open one, or download it as PDF or Excel." | |
| 4 | 1:30-1:45 | Click "Export All CSV" | Download | "Export All CSV gives you every recent run in one spreadsheet." | |
| 5 | 1:45-2:05 | Click "Activity" | Event list | "Activity lists your account events." | |
| 6 | 2:05-2:25 | Click "Billing & Credits" | Credit and payment tiles | "Billing and Credits shows your credits used and added this month, and your payments." | Blur all numbers |
| Last | 2:25-2:40 | Back to "Overview" | | "Next: how credits and plans work." | End card |

## 5. YouTube details

- Title: `AlgoAgentX Reports: Yearly Summary, PDF and Excel Exports`
- Chapters: `0:00 Intro`, `0:15 Research summary`, `0:50 Download reports`, `1:45 Activity`, `2:05 Billing`
- Thumbnail: headline `All Your Reports`, picture `reports_overview` (proposed asset)

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| Export every run to a spreadsheet | "Export All CSV gives you" | 15 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `reports_overview` (proposed) | Research summary tiles | Nothing private |

### Reel from script

None planned. Content overlaps with `AA-07`.

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] Backtests are called hypothetical, and drawdown is shown together with profit
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

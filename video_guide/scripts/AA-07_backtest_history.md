# [AA-07] Backtest History

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-07` |
| Route | `/backtest-history` (`?type=standard` default, `?type=funded`) |
| How to get there | Sidebar: Strategy & Research > "Backtest History". After a run: "Open Backtest History" |
| Audience | New and experienced users |
| Plan or approval needed | None. Export depends on the plan `CHECK IN LIVE APP` |
| Length | 3-4 minutes |
| Recording file | `AA-07_backtest_history.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-06` / `AA-08` |
| Code checked | `app/(user)/backtest-history/page.tsx`, `components/backtest-history/StandardBacktestHistoryWorkspace.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Every backtest you have run, with filters, summary statistics and links to each report.
Standard and Funded runs are kept separately.

**After this video, the viewer can:**

- Filter runs by date, strategy, instrument, timeframe, status, profit and drawdown
- Compare runs and open, rerun or export one

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| Tabs "Standard" / "Funded" | Switch run type | "Standard" |
| "New Backtest" (or "Run Funded Backtest") | Opens Backtest Studio | |
| Cards "Total Runs", "Profitable Runs", "Avg Return", "Avg Drawdown", "Total PnL" | Statistics for all filtered runs. "Avg Drawdown": "lower is better" | Read |
| "Quick Filters": "Today", "Last 7 Days", "Last 30 Days", "Advanced Filters", "Clear Filters" | Date presets and filters | "Last 30 Days" |
| Advanced: "Strategy", "Instrument", "Timeframe", "Status", "Date From", "Date To", "Min Profit", "Max Drawdown (%)" | Narrow the list | "Max Drawdown (%)" 20 |
| "Apply Filters", "Revert Changes", "Clear All" | Apply or reset | |
| "Backtest Archive" table | "Strategy", "Instrument", "Timeframe", "Net PnL", "Gross / Costs", "Return %", "Win Rate", "Drawdown", "Trades", "Created", "Status", "Actions" | |
| "Runtime" / "Filters" hints under a strategy name | Hover to see settings used | Hover |
| Row actions "View Report", "Rerun", "Export" | Open the report, start again with the same settings, export | "View Report" |
| "Previous" / "Next" | Pages | |

**Common problems**

| Message or problem | What to do |
|---|---|
| "No backtest runs found" / "Try widening filters or run a new backtest to build your analytics archive." | "Clear Filters" or run a backtest |
| Load error with "Retry" | Click "Retry" |
| "Total PnL" shows more than one value, "Per currency · never combined" | Runs in different currencies are not added together. This is correct |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: 5 or more completed standard runs on 2+ instruments, including losing runs
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: "Rerun" only opens the form; do not run again on camera

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Open Backtest History | Title, Standard tab | "Every test you run is saved here, so you can compare ideas instead of relying on memory." | Title card "Backtest History" |
| 2 | 0:15-0:45 | Hover the five cards | "Total Runs" ... "Total PnL" | "These cards summarise all runs that match your filters: how many were profitable, the average return, and the average drawdown. For drawdown, lower is better." | Overlay "Hypothetical backtest" |
| 3 | 0:45-1:20 | Click "Last 30 Days", then "Advanced Filters", set "Max Drawdown (%)" 20, "Apply Filters" | Filtered table | "Use quick filters for dates, or advanced filters. Here I only keep runs with a drawdown of 20 percent or less." | Zoom on the filter |
| 4 | 1:20-2:00 | Hover "Runtime" and "Filters" on one row, then point at "Drawdown" and "Return %" columns | Tooltips, table | "Each row shows the result and, when you hover, the settings it ran with. Compare return and drawdown side by side." | |
| 5 | 2:00-2:30 | Click "View Report" on one row | Report page | "View Report opens the full report we covered in the last video." | Cut back |
| 6 | 2:30-2:50 | Point at "Rerun" and "Export" | Row actions | "Rerun opens the Backtest Studio with the same settings, and Export downloads the run." | |
| 7 | 2:50-3:10 | Click "Funded" tab | Funded history | "Funded simulations have their own tab. We cover them in a separate video." | |
| Last | 3:10-3:25 | Click "Clear Filters" on Standard | Full list | "Next: the Reports page, for summaries and exports." | End card |

## 5. YouTube details

- Title: `Compare Your Backtests: AlgoAgentX Backtest History and Filters`
- Chapters: `0:00 Intro`, `0:15 Summary cards`, `0:45 Filters`, `1:20 Compare runs`, `2:00 Open, rerun, export`, `2:50 Funded tab`
- Thumbnail: headline `Compare Every Test`, picture `backtest_history`

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| Filter out deep drawdowns | "Use quick filters for dates" | 20-30 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `backtest_history` | Cards and 5 rows | Nothing private |

### Reel from script

`reels/AA-07_reel_01.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] Backtests are called hypothetical, and drawdown is shown together with profit
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

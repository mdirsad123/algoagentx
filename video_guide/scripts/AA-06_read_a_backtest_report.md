# [AA-06] Read a Backtest Report

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-06` |
| Route | `/backtest-report/[backtestId]` |
| How to get there | After a run: "View Full Detailed Report". Or Sidebar: "Backtest History" > "View Report" on a row |
| Audience | New user |
| Plan or approval needed | None to view. "Analyze with AI" is on paid plans only ("Available on paid plans"). Exports depend on the plan `CHECK IN LIVE APP` |
| Length | 5-6 minutes |
| Recording file | `AA-06_backtest_report.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-05` / `AA-07` |
| Code checked | `app/(user)/backtest-report/[backtestId]/page.tsx`, `components/backtest-report/ai-analysis/AIAnalysisButton.tsx`, `components/backtest-report/ai-analysis/AIUpgradeModal.tsx`, `components/backtest-report/DailyPnlMonthCalendar.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** The full report of one backtest: main metrics, costs, daily calendar, equity and drawdown
curves, every simulated trade with a chart, and exports.

**After this video, the viewer can:**

- Read the main metrics, with drawdown next to profit
- Check a single trade on its candle chart
- Export the report as CSV, Excel or PDF

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Back to History" | Returns to Backtest History | |
| "Rerun" | Opens Backtest Studio with the same strategy and instrument | Do not click in this video |
| "Trades CSV" | Downloads the raw trade list | Click once |
| "Export Excel" | Full audit workbook with trades and daily PnL | Optional |
| "Export PDF" | Opens "Choose PDF Export Type": "Download Executive PDF" or "Download Full Audit PDF" | Show the dialog, choose Executive |
| "Analyze with AI" / "View AI Analysis" | AI review of the run. Paid plans only; free accounts see "Unlock AI Backtest Analysis" | Show the button only |
| Cards "Net PnL", "Return %", "Win Rate", "Sharpe", "Drawdown", "Trades" | Main results | Read |
| "Trading Costs" | Spread, commission and slippage recorded for the run | Read |
| "PnL Calendar" | Daily net results: "Total Days", "Green Days", "Red Days", "Best Day", "Worst Day", "Total Daily PnL" | Read |
| "Run Summary" | Backtest ID, strategy version, instrument, dates | Crop out the ID |
| "Performance Breakdown" | "Initial Capital", "Final Capital", "Gross Profit", "Gross Loss", "Net PnL", "Profit Factor", "Expectancy", "Avg Win", "Avg Loss" | Read |
| "Trade Outcome" | "Total Trades", "Winning Trades", "Losing Trades", "Breakeven Trades", "TP Hits", "SL Hits", "Best Trade", "Worst Trade", "Avg R" | Read |
| "Runtime Settings Snapshot" > "View Runtime Details" | The exact settings this run used | Click, then "Close" |
| "Equity Curve" | Account value over the run, net of trading costs | Hover a point |
| "Drawdown Curve" | "Rolling peak-to-equity decline across the run." | Hover the deepest point |
| "Trade List" > "View" | Opens "Trade Transparency": summary, "Costs & Fills", "Risk Calculation", "Price Levels" | Open one losing trade |
| "Trade List" > "Chart" | Opens "Trade Chart Verification" with entry, SL, TP and exit on candles; "Snapshot" downloads a PNG | Open one trade |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Unable to load report." with "Retry" and "Back to History" | Click "Retry". If it repeats, open the run from history again |
| "No candle data found for this trade window." | Market data is missing for that trade. Open a support ticket |
| "Unable to load chart context for this trade. The request timed out. Please retry." | Close the chart and click "Chart" again |
| "Full Audit PDF is taking too long. Please use Excel export for complete trade data or try again." | Use "Export Excel" |
| "No trades are available to export." | The run had no trades. Run a longer range |
| "Runtime settings snapshot was not available for this older backtest." | Normal for old runs |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: run A from `AA-05` (both winners and losers, visible drawdown)
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden; the Backtest ID in "Run Summary" will be cropped
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: "Rerun" (opens a new run), "Analyze with AI" on a paid account (uses an analysis). Downloads go to a clean folder

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Show the top of the report. Do not click | "Backtest Report · <strategy>", the action buttons | "A backtest is only useful if you read the report properly. Let's go through one from top to bottom." | Title card "Read a Backtest Report" |
| 2 | 0:15-0:55 | Hover each card left to right, stop on "Drawdown" | "Net PnL", "Return %", "Win Rate", "Sharpe", "Drawdown", "Trades" | "These six numbers are the summary. Net profit and return are what most people look at. Drawdown is the biggest fall from a peak. Always read it together with the return: a high return with a deep drawdown may be hard to live with." | Overlay "Hypothetical backtest". Circle Drawdown |
| 3 | 0:55-1:20 | Scroll to "Trading Costs" | Spread, commission, slippage totals | "If you turned on trading costs, this card shows how much spread, commission and slippage took from the result." | Skip if costs were off |
| 4 | 1:20-1:50 | Scroll to "PnL Calendar", hover one red day | Day tiles, "Green Days", "Red Days", "Worst Day" | "The calendar shows each day's result. Green days, red days, the best day and the worst day. Losing days are normal; check how bad the worst one was." | |
| 5 | 1:50-2:25 | Scroll to "Performance Breakdown" and "Trade Outcome" | "Profit Factor", "Expectancy", "Avg Win", "Avg Loss", "TP Hits", "SL Hits" | "Profit factor is gross profit divided by gross loss. Expectancy is the average result per trade. Compare the average win with the average loss." | Zoom on Profit Factor |
| 6 | 2:25-2:45 | Click "View Runtime Details", then "Close" | "Runtime Settings Used" drawer | "Here you see the exact settings the test used, so you can repeat it later." | |
| 7 | 2:45-3:20 | Scroll to "Equity Curve" and "Drawdown Curve", hover the lowest drawdown point | Both charts | "The equity curve is the account value over time. The drawdown curve shows every fall from a peak. The deepest point is the maximum drawdown." | Pause 1 s on each |
| 8 | 3:20-4:00 | Scroll to "Trade List", click "View" on a losing trade | "Trade Transparency" with "Trade Summary", "Risk Calculation", "Price Levels" | "Every simulated trade is listed. View opens the details: size, risk, stop-loss, target and why it closed." | Close afterwards |
| 9 | 4:00-4:40 | Click "Chart" on the same trade | "Trade Chart Verification": candles with ENTRY, SL, TP and exit labels | "Chart shows the trade on real candles, so you can check that the entry and exit make sense." | Zoom on labels |
| 10 | 4:40-5:10 | Close the chart. Click "Export PDF", show both options, click "Download Executive PDF" | "Choose PDF Export Type" dialog | "You can export the trades as CSV, the full data as Excel, or a PDF report." | |
| 11 | 5:10-5:25 | Hover "Analyze with AI" | Button with hint | "On paid plans you can also ask AI to review the run." | Mention plan |
| Last | 5:25-5:45 | Scroll back to the top | Report header | "Recap: read drawdown with profit, check the worst day, and look at single trades on the chart. These results are hypothetical and do not guarantee future performance. Next: Backtest History." | End card, risk line |

## 5. YouTube details

- Title: `How to Read a Backtest Report: Drawdown, Profit Factor and Trades`
- Chapters: `0:00 Intro`, `0:15 Key metrics`, `1:20 PnL calendar`, `1:50 Breakdown`, `2:45 Equity and drawdown`, `3:20 Single trades`, `4:40 Export`, `5:25 Recap`
- Thumbnail: headline `Read Drawdown First`, picture `backtest_report_drawdown`

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| Read drawdown with return | "These six numbers are the summary." | 30-40 s | `Fill in after recording` |
| Check a trade on the chart | "Chart shows the trade on real candles" | 20-30 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `backtest_report_top` | Header and six cards | Nothing private |
| `backtest_report_equity` | Equity Curve card | |
| `backtest_report_drawdown` | Drawdown Curve card | |
| `backtest_report_trades` | Trade List rows 1-8 | |

### Reel from script

`reels/AA-06_reel_01.md`, `reels/AA-06_reel_02.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] Backtests are called hypothetical, and drawdown is shown together with profit
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

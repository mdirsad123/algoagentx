# [AA-05] Run a Backtest

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-05` |
| Route | `/backtest` (Standard tab, `/backtest?type=standard`) |
| How to get there | Sidebar: Strategy & Research > "Backtest". Also "Backtest Strategy" on a strategy card |
| Audience | New user |
| Plan or approval needed | None. Each run costs credits; the Free plan includes some. Daily run limits and maximum date range depend on the plan |
| Length | 5-6 minutes |
| Recording file | `AA-05_backtest.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-04` / `AA-06` |
| Code checked | `app/(user)/backtest/page.tsx`, `components/backtest-workspace/StandardBacktestWorkspace.tsx`, `components/backtest-workspace/TradingCostsSection.tsx`, `lib/backtest/datePresets.ts` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Backtest Studio runs a strategy on historical candles. You choose a strategy, market and
dates, check the data and the credit cost with a preview, then run the test in the background.

**After this video, the viewer can:**

- Fill the five steps of the Standard backtest form
- Use "Preview Data" to check data coverage and the credit cost before running
- Run the backtest and open the full report

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Standard" / "Funded / Prop" tabs | Standard tests with normal capital. Funded tests against prop-firm rules (video `AA-11`) | "Standard" |
| Credit strip ("... credits", "Subscription ... · Wallet ...", "Order: Subscription → Wallet", "Manage credits") | Shows your credits and which pool is used first | Read only. Blur in the edit |
| Step 1 "Strategy" > "Strategy" | Picks the strategy. Groups: "My Strategies", "My Assigned Strategies", "Platform Templates" and community strategies | A Platform template, for example "EMA Crossover" `CHECK IN LIVE APP` |
| "Strategy Settings" (button on step 1) | Opens the "Strategy Runtime Settings" drawer: tabs "Risk", "SL / TP", "Execution", "Trade Mgmt", "Strategy Params" | Leave on "Strategy Default" |
| Chips under the strategy (for example "SL ATR", "RR 2") | Summary of the strategy's stop-loss and reward-to-risk | Read only |
| Step 2 "Market and Dates" > "Instrument" | The market to test | XAUUSD `CHECK IN LIVE APP` |
| "Timeframe" | Candle size | 15m `CHECK IN LIVE APP` |
| Date presets "1M", "3M", "6M", "1Y", "YTD", "Max available" | Fill start and end dates, limited to the data stored | "1Y" |
| "Start Date" / "End Date" | Manual date range | Set by the preset |
| "Stored candles: ... → ..." | Shows the data range available | Read only |
| Step 3 "Risk and Execution" > "Initial Capital" | Starting capital for the simulation. Affects position size, equity curve and drawdown | 100000 |
| "Edit risk & execution" | Opens the same drawer on the "Risk" tab | Do not change in this video |
| Risk chips (for example "RISK BASED", "Risk 1.00%", "Max open 1", "No daily trade cap") | Current sizing and limits | Read only |
| Step 4 "Trading Costs" > "Apply trading costs" | Adds spread, commission and slippage to Forex/CFD results. Other instruments run without costs | Turn on, keep instrument defaults |
| Step 5 "Advanced Filters" (toggle) | Optional weekday, session or time-window filters | Off: "Off. The backtest uses every candle in the selected range." |
| "Run Summary" card | Shows strategy, market, range, capital, settings, trading costs and filters | Read only |
| "Preview Data" | Checks data coverage and shows the credit cost. Needed before every run | Click |
| "Run Backtest · N credits" | Starts the run in the background. Appears after a current preview | Click once |
| "Refresh preview" | Runs the preview again | Only if settings changed |
| "Open Backtest History", "View Full Detailed Report", "Run Another Configuration" | Buttons under "Backtest Result" after the run | "View Full Detailed Report" |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Select a strategy." / "Select an instrument." / "Select a timeframe." / "Select a valid date range." | Fill the field shown in the "... need attention" box |
| "End date must be after start date." | Fix the dates or use a preset |
| "Preview Data First. Preview validates candle availability, estimated cost, filters, and selected instrument before execution." | Click "Preview Data" before running |
| "Settings changed since the last preview. Re-preview before running." | Click "Re-preview" |
| "Data missing" or "Market data is missing for this instrument/timeframe/date range. Ask admin to import missing candles." | Choose a shorter range with the presets, or another instrument. Open a support ticket if needed |
| "No candles are stored for this instrument and timeframe yet." | Choose another instrument or timeframe |
| "Your backtest credits are insufficient." / button "Insufficient credits" | Use "View Plans", "Buy Credits" or "Review Balance", or shorten the date range |
| Button "Fix trading costs" | A cost field is invalid. Fix it, set all costs to 0, or turn costs off |
| Credit strip "Daily limit resets at 00:00 UTC" | The plan's daily backtest limit is reached. Wait, or upgrade |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: enough credits for one run; at least one Platform template;
      XAUUSD 15m data covers the last year `CHECK IN LIVE APP`
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden (credit strip and "Available"/"After run"
      will be blurred in the edit)
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: nothing on this page sends an order. Do not open "Funded / Prop" in this video.
      Click "Run Backtest" exactly once (each click spends credits)

## 4. Recording script

Every row needs an exact action and exact words. If the app looks different, stop and fix this table first.

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Open `/backtest`. Do not click | "Backtest Studio", Standard tab, empty form | "Before you put money on a strategy, you want to know how it behaved in the past. In this video we run a backtest in AlgoAgentX, step by step." | Title card "Run a Backtest" |
| 2 | 0:15-0:35 | Hover over the credit strip at the top | "... credits", "Subscription ... · Wallet ..." | "At the top you see your credits. A backtest costs credits, and you always see the exact cost before you run it." | Blur the numbers |
| 3 | 0:35-1:05 | Step 1: open "Strategy", pick the Platform template | Strategy list grouped by source, then chips like "SL ATR" and "RR 2" | "Step one: choose a strategy. I'll use a platform template. Under it you see its stop-loss method and reward-to-risk ratio." | Zoom on the chips |
| 4 | 1:05-1:25 | Click "Strategy Settings", show the tabs, click "Reset to Defaults" only if changed, then close with X | "Strategy Runtime Settings" drawer, "Runtime only" badge | "Strategy Settings lets you change risk, stop-loss and trade management for this run only. Today we keep the strategy defaults." | Pause 1 s |
| 5 | 1:25-2:00 | Step 2: "Instrument" XAUUSD, "Timeframe" 15m, click "1Y" | Dates fill in; "Stored candles: ... → ..." | "Step two: the market. I pick the instrument and the timeframe, then a date range. The presets only use dates we have data for." | Zoom on the presets |
| 6 | 2:00-2:30 | Step 3: type 100000 in "Initial Capital", hover the help icon | Help text for Initial Capital; risk chips | "Step three: starting capital. It sets the position size and the drawdown numbers. Keep it close to the account size you have in mind." | |
| 7 | 2:30-2:55 | Step 4: tick "Apply trading costs" if shown, keep defaults | "Spread", "Commission", "Slippage" fields with "Instrument default" | "Step four: trading costs. For forex and CFD instruments you can add spread, commission and slippage, so results are closer to real trading." | Skip this row if the instrument has no costs |
| 8 | 2:55-3:10 | Step 5: leave the toggle off | "Off. The backtest uses every candle in the selected range." | "Step five is optional filters, like trading only certain days or sessions. We leave it off." | |
| 9 | 3:10-3:45 | Click "Preview Data" | Run Summary: "Data available · xx% coverage", "Run cost N credits", button "Run Backtest · N credits" | "Now the important part: Preview Data. It checks that market data exists for these dates and shows the cost. Here the run costs N credits." | Zoom on Run cost. Read the real N |
| 10 | 3:45-4:20 | Click "Run Backtest · N credits" | Progress box "Background Backtest · x%", "Elapsed ..." | "The backtest runs in the background. You can even leave this page; the job keeps running on the server." | Speed up the wait 4x |
| 11 | 4:20-4:55 | Wait for "Backtest Result" | Cards "PnL", "Return %", "Win Rate", "Sharpe", "Drawdown", "Trades"; "Equity Curve Preview"; "Recent Trades" | "Here is a quick summary. Look at drawdown next to profit, not only at the return. These are hypothetical results on past data." | Overlay "Hypothetical backtest". Circle Drawdown |
| 12 | 4:55-5:15 | Point at the three buttons, click "View Full Detailed Report" | Report page opens | "For every trade and chart, open the full report. That's the next video." | |
| Last | 5:15-5:35 | Show the report header | "Backtest Report · <strategy>" | "Recap: choose a strategy, a market and dates, set capital, preview the cost, then run. Backtest results are hypothetical and do not guarantee future performance. Next: how to read the report." | End card, risk line |

## 5. YouTube details

- Title: `How to Run a Backtest in AlgoAgentX (Step by Step)`
- Chapters: `0:00 Intro`, `0:35 Choose a strategy`, `1:25 Market and dates`, `2:00 Capital and costs`, `3:10 Preview the cost`, `3:45 Run and results`, `5:15 Recap`
- Thumbnail: headline `Backtest in 5 Steps`, picture `backtest_setup`

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| See the cost before you run | "Now the important part: Preview Data." | 25-35 s | `Fill in after recording` |
| Date presets only use real data | "Step two: the market." | 20-30 s | `Fill in after recording` |
| Look at drawdown, not only return | "Here is a quick summary." | 20-30 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `backtest_setup` | Steps 1-3 filled | Credit strip |
| `backtest_credit_cost` | Run Summary after preview | "Available", "After run" |

### Reel from script

`reels/AA-05_reel_01.md`, `reels/AA-05_reel_02.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] Backtests are called hypothetical, and drawdown is shown together with profit
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

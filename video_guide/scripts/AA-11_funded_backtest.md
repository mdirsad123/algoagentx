# [AA-11] Funded Backtest and Report

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-11` |
| Route | `/backtest?type=funded`, `/funded-backtest-report/[runId]` |
| How to get there | Backtest Studio > tab "Funded / Prop". Dashboard Quick Actions "Funded Backtest" (via `/funded-backtest`) |
| Audience | Experienced user preparing for a prop-firm challenge |
| Plan or approval needed | None beyond credits. Same candle-based credit rule as a standard backtest |
| Length | 5-6 minutes |
| Recording file | `AA-11_funded_backtest.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-10` / `AA-12` |
| Code checked | `components/backtest-workspace/FundedBacktestWorkspace.tsx`, `app/(user)/funded-backtest-report/[runId]/page.tsx`, `app/(user)/backtest/page.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Simulates a strategy under funded-account rules: profit target, daily and maximum
drawdown, minimum trading days and phases. It shows whether the rules were breached in the past data. It is not an
official prop-firm result.

**After this video, the viewer can:**

- Set up a funded account profile with the firm's rules
- Run a funded simulation with risk management
- Read the funded result and report, including rule breaches

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Add Funded Account" | Opens "Funded Account Settings" | Demo profile |
| Profile "Account": "Profile Name", "Provider Name", "Account Size", "Currency", "Challenge Type", "Description" | Account details | "Demo 2-Step 100K", "Demo Firm", 100000, USD |
| "Firm Rules": "Rule Timezone", "Daily Reset Time", "Profit Target Measured On" | How the firm counts a day and the target | `CHECK IN LIVE APP` |
| "Challenge Phases" per phase: "Profit Target %", "Daily Drawdown %", "Daily Drawdown Mode", "Maximum Drawdown %", "Maximum Drawdown Mode", "Minimum Trading Days", "Qualifying Day Mode"; "Add Phase" | Phase rules | Phase 1: 8%, 5%, 10%, 4 days (example only) |
| "Save Account" | Saves the profile | |
| Step 1 "Funded Account": select, "Edit", "Duplicate", "Deactivate", "Phase To Simulate" | Choose rules | Demo profile, Phase 1 |
| Step 2 "Strategy & Market": "Strategy", "Instrument", "Timeframe", "Start Date", "End Date" | Same catalog as Standard | Same as `AA-05` |
| Step 3 "Account Risk Management": "Risk Mode", "Risk Per Trade %", "Loss-Boundary Safety Buffer % (optional)" | Risk per trade. "Effective trade risk may be automatically reduced when remaining daily or maximum drawdown capacity is smaller than requested risk." | Fixed, 0.5% |
| Step 4 "Trading Costs" | As in Standard | Instrument defaults |
| Step 5 "Runtime Settings & Advanced Filters" | Strategy settings and filters | Defaults |
| "Rules Preview & Run": "Preview Funded Backtest", "Run Cost", "Balance after", "Run Funded Backtest" | Preview, then run | |
| Result: "Funded Result", "Current Phase", "Funded Trades", "Balance", "Trading Days", "Qualifying Days", "Phase Result", "View Funded Report", "New Simulation" | Outcome | |
| Report "Funded Backtest Report": "Funded Result", "Phase Result", "Daily Performance", "Account & Rules", "Challenge Timeline", "Failure Analysis" / "Unmet Requirements", "Funded Balance / Equity Curve", "Risk Management", "Daily Records", "Funded Trades", "Funded Rule Timeline" | Full audit | Read |

**Common problems**

| Message or problem | What to do |
|---|---|
| "No funded accounts yet. Create an account profile to start testing strategies against funded rules." | Click "Add Funded Account" |
| "Profile name is required." / "Account size must be greater than zero." | Fill the field |
| "Profile needs correction: a required challenge phase has a 0% profit target." | Edit the profile and set the target |
| "Preview complete, but available credits are insufficient for this funded backtest." | Shorten the range or add credits |
| Result "A funded-account rule was breached." | The strategy broke a rule in this period. Read "Failure Analysis" |
| Result says the range ended before requirements were met | Use a longer date range |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: one demo funded profile with made-up firm name ("Demo Firm"); credits for one run; same instrument and dates as `AA-05`
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden: blur the credit strip
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: "Deactivate". Do not name a real prop firm or copy a real firm's rules as if official
- [ ] Wording: say "simulation" and "rules breached / not breached in this past period". Never "pass your challenge"

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:20 | Open `/backtest`, click "Funded / Prop" | "Test a strategy against funded-account rules, drawdown limits and challenge phases." | "Prop-firm accounts have strict rules: a daily loss limit, a maximum drawdown and a profit target. A funded backtest checks how a strategy would have behaved under those rules." | Title card "Funded backtest" |
| 2 | 0:20-1:10 | Click "Add Funded Account", fill "Account" and one phase, "Save Account" | "Funded Account Settings" | "First, describe the account: size, currency, challenge type, and for each phase the profit target, daily drawdown, maximum drawdown and minimum trading days. Use your firm's own rule sheet." | Speed up typing |
| 3 | 1:10-1:30 | Select the profile and "Phase To Simulate" | Phase table "Target", "Daily DD", "Max DD", "Min Days" | "Select the account and the phase you want to simulate." | Zoom on the table |
| 4 | 1:30-1:55 | Step 2: strategy, instrument, timeframe, dates | Filled | "Then choose the strategy, market and dates, exactly like a standard backtest." | |
| 5 | 1:55-2:35 | Step 3: "Risk Mode" fixed, "Risk Per Trade %" 0.5 | Risk card and the note about reduced risk | "Set the risk per trade. The simulation can lower the risk when you get close to a drawdown limit, the way a careful trader would." | |
| 6 | 2:35-3:05 | Click "Preview Funded Backtest" | "Run cost", "Balance after" | "Preview checks the rules, the market data and the credit cost." | Blur balance |
| 7 | 3:05-3:40 | Click "Run Funded Backtest", wait | "Funded Simulation Running", then "Funded Result" | "The simulation runs in the background." | Speed up 4x |
| 8 | 3:40-4:20 | Read the result card and "Phase Result" | Status, trading days, qualifying days | "The result shows whether a rule was breached, and how the target and minimum days went. This is a simulation on past data, not a prop-firm confirmation." | Overlay "Hypothetical backtest" |
| 9 | 4:20-5:10 | Click "View Funded Report", scroll "Daily Performance", "Funded Balance / Equity Curve", "Failure Analysis" or "Unmet Requirements" | Report | "The report shows every day against the limits, the balance curve, and if a rule broke, exactly when and why." | Pause on the breach |
| Last | 5:10-5:30 | Back to the top | | "Use this to find out where a strategy breaks the rules before you pay for a challenge. Results are hypothetical and do not guarantee a pass. Next: alerts and notifications." | End card, risk line |

## 5. YouTube details

- Title: `Test a Strategy Against Prop-Firm Rules (Funded Backtest)`
- Chapters: `0:00 Intro`, `0:20 Account rules`, `1:30 Strategy and market`, `1:55 Risk`, `2:35 Preview and run`, `3:40 Result`, `4:20 Funded report`
- Thumbnail: headline `Check the Rules First`, picture `funded_rules_preview` (proposed asset)

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| See where a strategy breaks the rules | "The report shows every day against the limits" | 30-40 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `funded_rules_preview` (proposed) | Step 1 phase table and Rules Preview | Credit balance |

### Reel from script

`reels/AA-11_reel_01.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] Backtests are called hypothetical, and drawdown is shown together with profit
- [ ] No real prop firm named
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

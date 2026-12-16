# C0 Capture Checklist: 10 Screenshots for Ads

Code checked: `AlgoAgentXApp` page and component files on 2026-12-15. Every label in quotes below is copied from the
code. Anything the code cannot confirm is marked `CHECK IN LIVE APP`.

Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4. Claims: master plan section 5.

## Setup (once, before all 10)

- [ ] Log in with the **demo account** only. Its display name must not be a real person's name (the dashboard header
      shows "Welcome back, <name>"). Set the name to something like `Demo Trader` in `/profile` first.
- [ ] Browser: Chrome, window 1920x1080, zoom 100%, bookmarks bar hidden, extensions hidden.
- [ ] Capture at 2x: DevTools > device toolbar > Responsive 1920x1080, DPR 2, then "Capture screenshot".
      The file is 3840x2160. Crop afterwards; do not resize.
- [ ] Close the notifications bell and the account menu. Close any toast before capturing.
- [ ] Prepare demo data first (see "Demo data" below). Asset 6-10 all come from **one** backtest.
- [ ] After each capture, fill `captured_on` in `assets.json`, then do the privacy check and set `privacy_checked_by`.

### Demo data

Run 4-6 standard backtests on the demo account so the history and dashboard have real numbers:

| Run | Strategy | Instrument | Timeframe | Range |
|---|---|---|---|---|
| A (the one used for the report shots) | a Platform template, for example "EMA Crossover" `CHECK IN LIVE APP` | XAUUSD `CHECK IN LIVE APP` | 15m `CHECK IN LIVE APP` | date preset "1Y" |
| B-F | same or other templates | any listed instrument | any | "3M" or "6M" |

Pick run A so that it has both winning and losing trades and a visible drawdown. Do not choose the "best" run only:
rule 6 says drawdown is always shown with profit.

### Privacy: hide in every shot

| Item | Where it appears | What to do |
|---|---|---|
| Account name | Topbar account menu, dashboard header "Welcome back, ..." | Use the demo name or crop it out |
| Email | Topbar account menu, `/profile` | Crop out |
| Credit balance | Backtest Studio credit strip ("... credits", "Subscription ... · Wallet ..."), Run Summary "Available" and "After run", dashboard "Available Credits" | Crop out or blur |
| Backtest ID | Report "Run Summary" card, success line "Result stored successfully with ID: ..." | Crop out |
| Plan name and limits | Credit strip text "<PLAN> · Today x/y" | Crop out |
| Broker data | Dashboard "Broker Accounts" and "Live Trading Status" panels | Keep outside every crop (restricted features) |

---

## 1. `landing_hero`

| | |
|---|---|
| Route | `/` (log out first, or use a private window) |
| How to reach | Open the site root |
| Fill in | Nothing |
| Show | Eyebrow "Strategy research & backtesting", headline "Test Your Trading Strategies Before Risking Capital.", the paragraph, buttons "Start Backtesting Free" and "See a Sample Report", checks "Free plan available", "No broker required", "Transparent credit pricing" |
| Hide | Nothing private on this page |
| Crop | Navigation bar to the bottom of the three checks, left column. The right-hand market visual is decorative; leave it out if it shows any numbers |
| Watch out | Do not scroll to the "See exactly how a strategy behaved" sample report. Its numbers are illustrative and banned in ads |

## 2. `dashboard_overview`

| | |
|---|---|
| Route | `/dashboard` |
| How to reach | Sidebar: Overview > "Dashboard" |
| Fill in | Click "Refresh" once so the data is current. Keep the "Backtest Performance" tab on "Standard" |
| Show | "Account overview" cards: "Available Credits", "Subscription", "Completed Backtests", "Strategies Tested", "Strategies Available"; then "Backtest Performance" with "Average Return", "Win Rate", "Profit Factor", "Max Drawdown", "Total Trades" |
| Hide | Header "Welcome back, <name>" (crop or demo name). Blur the number in "Available Credits" |
| Crop | Below the page header to the bottom of the Backtest Performance tiles |
| Overlay at edit | "Hypothetical backtest" |
| Watch out | "Broker Accounts" and "Live Trading Status" must stay out of the crop |

## 3. `strategies_list`

| | |
|---|---|
| Route | `/strategies` |
| How to reach | Sidebar: Strategy & Research > "Strategies", then the tab "Templates" (the page opens on "Create Strategy") |
| Fill in | Nothing |
| Show | Heading "Template Strategies", the "<n> available" badge and 2-3 cards. Each card shows "Template Strategy", "View Details", "Backtest Strategy", "Request Similar" and metrics "Win Rate", "Sharpe Ratio", "Total Trades", "Profit Factor" |
| Hide | Nothing private. But each card has a badge "Live Approved" or "Live Locked": crop it out, live trading is not advertised |
| Crop | First row of template cards |
| Overlay at edit | "Hypothetical backtest" (the cards show backtest metrics) |

## 4. `backtest_setup`

| | |
|---|---|
| Route | `/backtest` (Standard tab, the default) |
| How to reach | Sidebar: Strategy & Research > "Backtest" |
| Fill in | Step 1 "Strategy": run A's template. Step 2 "Market and Dates": "Instrument" XAUUSD, "Timeframe" 15m, click date preset "1Y". Step 3 "Risk and Execution": "Initial Capital" 100000 |
| Show | Page title "Backtest Studio", tabs "Standard" and "Funded / Prop", step cards 1-3 with the chips (for example "SL ATR", "RR 2", "RISK BASED", "Risk 1.00%", "Max open 1") `CHECK IN LIVE APP` for the exact chips |
| Hide | The credit strip above the steps ("... credits", "Subscription ... · Wallet ...", "Order: ...") |
| Crop | Title row and steps 1-3 |

## 5. `backtest_credit_cost`

| | |
|---|---|
| Route | `/backtest`, same form as asset 4 |
| How to reach | Fill the form, then click "Preview Data" in the right-hand "Run Summary" card |
| Show | "Run Summary" rows "Strategy", "Market", "Range", "Capital"; the green "Data available · xx.x% coverage" box; the "Credits" block with "Run cost  N credits"; the button "Run Backtest · N credits"; the note "Credits pay for running the backtest. Trading costs are simulated inside the results." |
| Hide | Blur the values of "Available" and "After run" |
| Crop | The Run Summary card only |
| Do not | Click "Run Backtest" during this shot if you do not want to spend credits. Run A should already exist |

## 6. `backtest_report_top`

| | |
|---|---|
| Route | `/backtest-report/<run A id>` |
| How to reach | Sidebar: "Backtest History" > run A row > "View Report" |
| Show | Title "Backtest Report · <strategy name>", buttons "Back to History", "Rerun", "Trades CSV", "Export Excel", "Export PDF", the AI button ("Analyze with AI" or "View AI Analysis"), and the six cards "Net PnL", "Return %", "Win Rate", "Sharpe", "Drawdown", "Trades" |
| Hide | Nothing private in this area. Backtest ID is lower down in "Run Summary"; keep it out |
| Crop | Title row and the six cards |
| Overlay at edit | "Hypothetical backtest" |

## 7. `backtest_report_equity`

| | |
|---|---|
| Route | Same report |
| How to reach | Scroll down to the "Equity Curve" card |
| Show | Title "Equity Curve" and the line "Net of trading costs · all range · ... points captured." |
| Crop | The Equity Curve card |
| Overlay at edit | "Hypothetical backtest" |

## 8. `backtest_report_drawdown`

| | |
|---|---|
| Route | Same report |
| How to reach | The card next to or below the equity curve |
| Show | "Drawdown Curve" and "Rolling peak-to-equity decline across the run." |
| Crop | The Drawdown Curve card |
| Overlay at edit | "Hypothetical backtest" |

## 9. `backtest_report_trades`

| | |
|---|---|
| Route | Same report |
| How to reach | Scroll to "Trade List" |
| Show | "Trade List", "<n> trades captured. Use View for risk details or Chart for visual verification.", outcome tiles ("Other Exits", "Avg R", "Best Trade", "Worst Trade"), columns "Entry Time (IST)", "Exit Time (IST)", "Side", "Size", "Entry", "Exit", "Net PnL", "Final Capital", "Exit Reason", "Actions" |
| Crop | Up to row 8, with at least one losing row in view |
| Overlay at edit | "Hypothetical backtest" |

## 10. `backtest_history`

| | |
|---|---|
| Route | `/backtest-history?type=standard` |
| How to reach | Sidebar: Strategy & Research > "Backtest History" (Standard tab is the default) |
| Show | Title "Backtest History", tabs "Standard" and "Funded", cards "Total Runs", "Profitable Runs", "Avg Return", "Avg Drawdown", "Total PnL", and the "Backtest Archive" table with columns "Strategy", "Instrument", "Timeframe", "Net PnL", "Gross / Costs", "Return %", "Win Rate", "Drawdown", "Trades", "Created", "Status", "Actions" |
| Crop | Summary cards and the first 5 rows |
| Overlay at edit | "Hypothetical backtest" |

---

## Done when

- [ ] All 10 PNG files are in `ad_assets/screenshots/` with the file names in `assets.json`
- [ ] Each one has `captured_on` and `privacy_checked_by` filled and `status` set to `approved`
- [ ] No frame shows an email, a balance, a backtest ID, broker data or the landing page sample report
- [ ] Every result shot has a drawdown number or chart in it, or is paired with one in the ad

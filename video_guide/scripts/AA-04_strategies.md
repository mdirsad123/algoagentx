# [AA-04] Strategies: Templates, Your Own and Details

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-04` |
| Route | `/strategies`, `/strategies/[strategyId]` |
| How to get there | Sidebar: Strategy & Research > "Strategies" |
| Audience | New user |
| Plan or approval needed | Templates: none. Own strategies: limited per plan ("<n> of <limit> active custom strategies used on your <plan> plan") |
| Length | 4-5 minutes |
| Recording file | `AA-04_strategies.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-03` / `AA-05` |
| Code checked | `app/(user)/strategies/page.tsx`, `app/(user)/strategies/[strategyId]/page.tsx`, `components/strategies/authoring/CreateStrategyPanel.tsx`, `IndicatorBuilder.tsx`, `MyCreatedStrategies.tsx`, `CommunityStrategies.tsx`, `UserStrategyStatus.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Find a strategy to test. Use a platform template, a community strategy, or build your
own with the Indicator Builder, Python code or a .py upload. Requests to the team are covered in `AA-10`.

**After this video, the viewer can:**

- Browse templates and open a strategy's details
- Start a backtest from a strategy
- Know the three ways to build their own strategy and that it must pass verification

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Trading Strategies" header with "Create Strategy" and "Request Strategy" | Page actions | |
| Tiles "Templates", "My Active Requests", "My Strategies" | Counts | Read |
| Tabs "Create Strategy", "Templates", "Request Strategy", "My Strategies" | The page opens on "Create Strategy" | Click "Templates" first |
| "Template Strategies" cards | Name, description, "Win Rate", "Sharpe Ratio", "Total Trades", "Profit Factor", badges | One template |
| Card buttons "View Details", "Backtest Strategy", "Request Similar" | Open details, open Backtest Studio with this strategy, or start a request | "View Details" |
| Community list | "Published by other traders and verified for backtesting. Source code stays with the author." | Scroll past |
| Detail page | Rules ("Entry Rules", "Exit Rules", "Risk Rules" ...), "Runtime Settings", "Backtest Strategy", "Request Refinement", "Request Similar", "Back to Strategies" | Read |
| "Build your own strategy": methods "Indicator Builder", "Python Code", "Upload .py File" | Three ways to create | "Indicator Builder" |
| "Strategy details": "Strategy name *", "Market", "Timeframe", "Strategy type", "Description" | Strategy info | "Demo EMA Trend" |
| Indicator Builder sections "1 · Indicators", "2 · Entry conditions", "3 · Exits", "4 · Risk management", "Strategy logic preview", "Generated Python" | Build rules without code | Show only |
| "Save to my account", "Save & verify" | Saves a private draft, then verifies it in a sandbox | Show "Save to my account" only if you will delete it |
| Status badges "Draft · not verified", "Verification queued", "Verifying…", "Verification failed", "Backtest ready" | Lifecycle of your strategy | Explain |
| "My Created Strategies" | Your own strategies; "Verify", "View result", publish, archive | Show the list |

**Common problems**

| Message or problem | What to do |
|---|---|
| "No Template Strategies Yet" | The team has not published templates yet. Use your own strategy or a request |
| "Add a strategy name (2+ characters)." | Enter a name |
| "Python source has failing contract pre-checks." | Fix the code before verifying |
| Status "Verification failed" | Open "View result" to see why, fix and "Verify again" |
| "... Archive a strategy or upgrade to create more." | Plan limit reached. Archive one or upgrade |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: templates published; one own strategy already in "Backtest ready" state `CHECK IN LIVE APP`
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: "Publish" on any own strategy (makes it public). Badges "Live Approved" / "Live Locked" are not explained in this video

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Open `/strategies`. Do not click | "Trading Strategies", four tabs | "A backtest starts with a strategy. Here you can use a ready template, a community strategy, or build your own." | Title card "Strategies" |
| 2 | 0:15-0:45 | Click the "Templates" tab | "Template Strategies" cards | "Templates are strategies published by the AlgoAgentX team. Each card shows the main numbers from its backtests." | Overlay "Hypothetical backtest" |
| 3 | 0:45-1:25 | Click "View Details" on one card | Detail page: rules and "Runtime Settings" | "View Details shows the exact rules: entry, exit, risk, and the default settings used in a backtest. Read these before you test it." | Scroll slowly |
| 4 | 1:25-1:40 | Click "Backtest Strategy" | Backtest Studio with the strategy selected | "Backtest Strategy opens the Backtest Studio with this strategy already selected. We'll do that in the next video." | Cut back to `/strategies` |
| 5 | 1:40-2:00 | On "Templates", scroll to the community list | Community strategies | "Community strategies are built by other traders and verified for backtesting. Their code stays private." | |
| 6 | 2:00-2:40 | Click "Create Strategy" tab, then "Indicator Builder" | "Build your own strategy", method cards, "Strategy details" | "To build your own, pick a method. Indicator Builder needs no code. You can also write Python or upload a .py file." | |
| 7 | 2:40-3:20 | Scroll through "1 · Indicators" to "Strategy logic preview" | Builder sections, preview text | "Add indicators, set long and short entry conditions, choose the stop-loss and target, and the risk per trade. The preview shows the logic in plain words and the generated code." | Speed up 2x |
| 8 | 3:20-3:50 | Point at "Save & verify" | Button and verification text | "Before you can backtest it, the strategy is verified in a secure sandbox. When it passes, it shows Backtest ready." | Do not click |
| 9 | 3:50-4:10 | Click "My Strategies" tab | "My Created Strategies", the demo strategy with "Backtest ready" | "Your own strategies stay private unless you publish them. The number you can keep active depends on your plan." | |
| Last | 4:10-4:25 | Stay on the list | | "Next: we run a backtest step by step." | End card |

## 5. YouTube details

- Title: `AlgoAgentX Strategies: Templates, Community and Build Your Own`
- Chapters: `0:00 Intro`, `0:15 Templates`, `0:45 Strategy details`, `1:40 Community`, `2:00 Build your own`, `3:20 Verification`, `3:50 My strategies`
- Thumbnail: headline `Pick or Build a Strategy`, picture `strategies_list`

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| Build a strategy without code | "To build your own, pick a method." | 30-45 s | `Fill in after recording` |
| Read the rules before testing | "View Details shows the exact rules" | 20-30 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `strategies_list` | First row of template cards | "Live Approved" / "Live Locked" badges |

### Reel from script

`reels/AA-04_reel_01.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] Backtests are called hypothetical, and drawdown is shown together with profit (detail page shows "Drawdown")
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

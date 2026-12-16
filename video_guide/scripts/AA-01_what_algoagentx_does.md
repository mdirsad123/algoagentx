# [AA-01] What AlgoAgentX Does

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-01` |
| Route | `/` |
| How to get there | Open the site root while logged out (or in a private window) |
| Audience | New visitor |
| Plan or approval needed | None |
| Length | 2-3 minutes |
| Recording file | `AA-01_overview.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | none / `AA-02` |
| Code checked | `app/page.tsx`, `components/landing/LandingPage.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** The public landing page. It explains that AlgoAgentX is a strategy research and
backtesting platform, shows the features, supported markets, pricing and FAQ, and links to sign-up.

**After this video, the viewer can:**

- Say in one sentence what AlgoAgentX does
- Know the four steps: select a strategy, configure, run, analyze
- Know where to sign up and that a free plan exists

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| Top menu "Features", "Markets", "Backtesting", "Pricing", "FAQ" | Scroll to each section | Click "Features" |
| "Sign In" / "Get Started" | Go to `/login` and `/register` (they redirect to `/auth/login` and `/auth/signup`) | Do not click in this video |
| "Start Backtesting Free" | Opens sign-up | Hover only |
| "See a Sample Report" | Scrolls to the sample report section | Do not dwell: its numbers are illustrative |
| Feature cards "Strategy Library", "Backtesting Engine", "Performance Analytics", "Detailed Reports", "Historical Market Data", "Credits & Subscriptions" | Feature list | Read |
| "How it works": "Select a strategy", "Configure the backtest", "Run the test", "Analyze the results" | The four steps | Read |
| "Supported markets" | Instruments and timeframes currently enabled | Scroll past |
| "Restricted access": "Broker Integration", "Live Trading" | Only for accounts authorized by an administrator | Mention as restricted |
| "Pricing" with "Monthly" / "Yearly" | Plans from the live configuration | Do not read prices aloud |
| "FAQ" | Common questions | Open "How do credits work?" |
| "Risk disclosure" | Legal text at the bottom | Show at the end |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Pricing is temporarily unavailable." | Plans could not load. Refresh later; do not record the pricing section then |
| Statistics row missing | It only appears when at least two statistics are available. Not an error |

## 3. Before recording

- [ ] Logged out, private window, demo data not needed
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden (none on this page)
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: do not read prices aloud (they change). Do not present the "See exactly how a strategy behaved" sample numbers as results. If "Registered traders" appears in the statistics row, do not read the number aloud `CHECK IN LIVE APP`

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Show the hero. Do not click | "Test Your Trading Strategies Before Risking Capital." | "Most traders test a new idea with real money. AlgoAgentX lets you test it on historical market data first." | Title card "What is AlgoAgentX?" |
| 2 | 0:15-0:35 | Hover the three checks under the buttons | "Free plan available", "No broker required", "Transparent credit pricing" | "There is a free plan, you don't need a broker account to backtest, and you always see the credit cost before a test runs." | Zoom on the checks |
| 3 | 0:35-1:05 | Click "Features" in the top menu | Six feature cards | "You get a strategy library, a backtesting engine, performance analytics like win rate, profit factor, Sharpe and maximum drawdown, and detailed reports for every run." | Pause on Performance Analytics |
| 4 | 1:05-1:35 | Scroll to "From idea to evidence in four steps." | The four step cards | "It works in four steps. Select a strategy. Configure the backtest: instrument, timeframe, dates, capital and risk. Run it. Then analyze the report before you decide anything." | |
| 5 | 1:35-1:50 | Scroll past the sample report without stopping, to "Supported markets" | Instrument and timeframe list | "The report section shows the layout with sample data. Below it you see which markets and timeframes are available." | Overlay on the sample report: "Illustrative sample data" |
| 6 | 1:50-2:10 | Scroll to "Advanced features for authorized accounts." | "Broker Integration", "Live Trading", "Restricted access" | "Broker integration and live trading also exist, but only for accounts an administrator has approved. They are not part of the standard plans." | |
| 7 | 2:10-2:25 | Scroll to "Pricing", then "FAQ", open "How do credits work?" | FAQ answer | "Each backtest uses credits based on its size. Plans include credits, and you can top up. The current plans are always on this page." | Do not show prices close up |
| Last | 2:25-2:45 | Scroll to "Risk disclosure" | Risk disclosure text | "AlgoAgentX is a research tool, not investment advice. Backtest results are hypothetical and trading involves substantial risk of loss. Next: how to create your account." | End card, risk line |

## 5. YouTube details

- Title: `What Is AlgoAgentX? Strategy Backtesting Explained in 3 Minutes`
- Chapters: `0:00 Intro`, `0:35 Features`, `1:05 How it works`, `1:50 Restricted features`, `2:10 Credits`, `2:25 Risk`
- Thumbnail: headline `Test Before You Risk`, picture `landing_hero`

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| Four steps from idea to evidence | "It works in four steps." | 25-30 s | `Fill in after recording` |
| Free plan, no broker needed | "There is a free plan" | 15-20 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `landing_hero` | Hero section | Nothing private |

### Reel from script

`reels/AA-01_reel_01.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] Backtests are called hypothetical, and drawdown is shown together with profit
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame
- [ ] The phrase "proven strategies" from the hero paragraph is not spoken in the voice-over

Status is tracked only in `video_guide/README.md`.

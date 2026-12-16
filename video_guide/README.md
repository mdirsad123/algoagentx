# AlgoAgentX Video Guide: Content and Status

This folder holds the content written for AlgoAgentX videos: ad screenshots, page guides with recording scripts, and
Reel scripts. Plan: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Claims and scene templates:
`AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5. Recordings and finished videos live in
`ai-youtube-automation`, not here.

**This file is the only status list.** Update it when a step is done; do not track status anywhere else.

## Folders

```text
video_guide/
  README.md                       this file: content list with status
  TEMPLATE.md                     copy of PAGE_VIDEO_SHOOTING_REFERENCE_TEMPLATE.md
  ad_assets/
    assets.json                   10 C0 screenshots (+ proposed ones for later batches)
    CAPTURE_CHECKLIST.md          how to capture each C0 screenshot
    screenshots/                  approved PNG files only
  scripts/                        one file per video: page guide + recording script
    hinglish/                     separate Hinglish voice scripts (batch 1)
  reels/                          one file per Reel
  internal/                       admin notes; never published
```

## Phase status

| Phase | Work | Status |
|---|---|---|
| C0 | Screenshots for ads: `assets.json` and capture checklist written | Written 2026-12-15. **You:** capture the 10 PNGs and privacy-check them |
| C1 | Scripts for batch 1 (`AA-01` to `AA-06`) | Written 2026-12-15. **You:** review the style, resolve `CHECK IN LIVE APP` items |
| C2 | Record batch 1 | **You.** Record `AA-05` first and run it through the full tutorial workflow before the rest |
| C3 | Reel scripts for batch 1 | Written 2026-12-15 (7 Reels) |
| C4 | Batches 2, 3, 4 | Scripts written 2026-12-15, ahead of the plan's one-batch-at-a-time order, because you asked for every file at once. Re-check each page's code before recording its batch: the app may have changed |

## Content list

Columns follow the plan. `script`: written / approved. `recorded`, `edited`, `approved`: date. Published URL: YouTube link.

### Videos

| ID | Title | Batch | Script | Hinglish | Recorded | Edited | Approved | Published URL |
|---|---|:---:|---|---|---|---|---|---|
| `AA-01` | [What AlgoAgentX does](scripts/AA-01_what_algoagentx_does.md) | 1 | written | written | | | | |
| `AA-02` | [Sign up and log in](scripts/AA-02_sign_up_and_log_in.md) | 1 | written | written | | | | |
| `AA-03` | [Dashboard](scripts/AA-03_dashboard.md) | 1 | written | written | | | | |
| `AA-04` | [Strategies](scripts/AA-04_strategies.md) | 1 | written | written | | | | |
| `AA-05` | [Run a backtest](scripts/AA-05_run_a_backtest.md) | 1 | written | written | | | | |
| `AA-06` | [Read a backtest report](scripts/AA-06_read_a_backtest_report.md) | 1 | written | written | | | | |
| `AA-07` | [Backtest history](scripts/AA-07_backtest_history.md) | 2 | written | after approval | | | | |
| `AA-08` | [Reports](scripts/AA-08_reports.md) | 2 | written | after approval | | | | |
| `AA-09` | [Credits and subscription](scripts/AA-09_credits_and_subscription.md) | 2 | written | after approval | | | | |
| `AA-10` | [Request a strategy](scripts/AA-10_request_a_strategy.md) | 2 | written | after approval | | | | |
| `AA-11` | [Funded backtest and report](scripts/AA-11_funded_backtest.md) | 2 | written | after approval | | | | |
| `AA-12` | [Alerts and notifications](scripts/AA-12_alerts_and_notifications.md) | 3 | written | after approval | | | | unlisted (alerts need a broker) |
| `AA-13` | [Support tickets](scripts/AA-13_support_tickets.md) | 3 | written | after approval | | | | |
| `AA-14` | [Profile and settings](scripts/AA-14_profile_and_settings.md) | 3 | written | after approval | | | | |
| `AA-15` | [Brokers (restricted)](scripts/AA-15_brokers_restricted.md) | 4 | written | after approval | | | | unlisted only |
| `AA-16` | [Live trading (restricted)](scripts/AA-16_live_trading_restricted.md) | 4 | written | after approval | | | | unlisted only |

Hinglish for batches 2-4 is written after the English script is approved, so a change is made once, not twice.

### Reels

| ID | Message | Script | Assets ready | Rendered | Approved | Published URL |
|---|---|---|---|---|---|---|
| [`AA-01_reel_01`](reels/AA-01_reel_01.md) | Test on past data before risking money | written | C0 | | | |
| [`AA-03_reel_01`](reels/AA-03_reel_01.md) | Results in one place, drawdown next to return | written | C0 | | | |
| [`AA-04_reel_01`](reels/AA-04_reel_01.md) | Start from a template, read the rules | written | C0 | | | |
| [`AA-05_reel_01`](reels/AA-05_reel_01.md) | Credit cost shown before you run | written | C0 | | | |
| [`AA-05_reel_02`](reels/AA-05_reel_02.md) | Your risk settings, then test | written | C0 | | | |
| [`AA-06_reel_01`](reels/AA-06_reel_01.md) | Read drawdown with return | written | C0 | | | |
| [`AA-06_reel_02`](reels/AA-06_reel_02.md) | Check every simulated trade | written | C0 | | | |
| [`AA-07_reel_01`](reels/AA-07_reel_01.md) | Compare tests, filter deep drawdowns | written | C0 | | | |
| [`AA-09_reel_01`](reels/AA-09_reel_01.md) | Cost shown first, free plan | written | C0 | | | |
| [`AA-10_reel_01`](reels/AA-10_reel_01.md) | Describe rules, team builds it | written | needs `strategy_request_form` | | | |
| [`AA-11_reel_01`](reels/AA-11_reel_01.md) | See where funded rules would break | written | needs `funded_rules_preview` | | | |
| [`AA-13_reel_01`](reels/AA-13_reel_01.md) | Instant answers or a ticket | written | needs `support_assistant` | | | |

No Reels for `AA-02`, `AA-08`, `AA-12`, `AA-14` (reference or personal-data pages) or `AA-15`, `AA-16` (restricted).

### Ad screenshots

See `ad_assets/assets.json` (the `status` field per asset) and `ad_assets/CAPTURE_CHECKLIST.md`.

## Found in the code while writing (for you to decide; no application code was changed)

| Item | Where | Effect on videos |
|---|---|---|
| Line "Final usage order: subscription included credits â†’ wallet credits → ..." shows broken arrow characters | `app/(user)/pricing/page.tsx` line ~654 | Keep out of frame in `AA-09` until fixed |
| `/broker`, `/myprofile`, `/live-approval` still exist but are not in the sidebar. `/broker` and `/live-approval` are feature-gated | `app/(user)/broker`, `myprofile`, `live-approval` | Not covered by any video. Decide whether to remove them |
| Strategy cards and detail page show "Live Approved" / "Live Locked" and "Paper Ready" / "Demo Ready" badges to every user | `app/(user)/strategies/page.tsx`, `strategies/[strategyId]/page.tsx` | Cropped from ad screenshots; not explained in `AA-04` |
| Landing hero says "backtest proven and custom strategies"; sign-up panel says "start trading smarter" and "AI-Powered Trading Intelligence" | `components/landing/LandingPage.tsx`, `app/auth/signup/page.tsx` | Visible on screen but never spoken. Not used in ads |
| Alerts need a connected broker account for live prices, and brokers are restricted | `app/(user)/alerts/page.tsx` | `AA-12` alerts part is unlisted until brokers are generally available |
| No Sortino ratio on the backtest report page, although the landing page lists it | `app/(user)/backtest-report/[backtestId]/page.tsx` | Reels do not mention Sortino |
| Checkout says "Card payment is coming soon" for card orders | `app/(user)/billing/checkout/page.tsx` | `AA-09` does not complete a payment |

## Working order

1. **C0:** follow `ad_assets/CAPTURE_CHECKLIST.md`, then set each asset to `approved` in `assets.json`.
2. **C1 review:** read `scripts/AA-05_run_a_backtest.md` first. If the style is right, review the other five.
3. Resolve every `CHECK IN LIVE APP` in the script you are about to record (`grep -rn "CHECK IN LIVE APP" scripts`).
4. **C2:** record `AA-05`, run it through the full tutorial workflow, then record the rest of batch 1.
5. Fill "Time in recording" in each script's clip table after recording.
6. **C3:** render the batch 1 Reels once their assets are approved.
7. **C4:** before each next batch, check which videos people watched and change the order if needed; re-read the
   page code, fix the script, then record.

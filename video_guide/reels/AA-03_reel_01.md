# [AA-03_reel_01] Reel: Dashboard

> Source script: `scripts/AA-03_dashboard.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-03_reel_01` |
| Source video | `AA-03` |
| Length | 15-20 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |

One message: `Your results in one place, with drawdown next to return.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | One page for all results | "Where do you see all your backtest results?" | Illustration: stacked cards with small charts | none |
| 2 | `screenshot` | Return and drawdown together | "The dashboard shows your average return next to your maximum drawdown." | `dashboard_overview` | metrics |
| 3 | `feature` | Win rate, profit factor, drawdown | "Win rate, profit factor and drawdown, from completed runs." | Illustration: three gauges | metrics |
| 4 | `cta` | Try it free | "Start free at AlgoAgentX." | Logo, web address, risk line | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

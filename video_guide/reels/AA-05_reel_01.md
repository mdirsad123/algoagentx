# [AA-05_reel_01] Reel: Run a backtest

> Source script: `scripts/AA-05_run_a_backtest.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-05_reel_01` |
| Source video | `AA-05` |
| Length | 15-20 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |

One message: `You always see the credit cost before a backtest runs.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | No surprise costs | "How much will this test cost?" | Illustration: coin with a magnifying glass | none |
| 2 | `screenshot` | Cost shown before you run | "Preview the data and the exact credit cost before you run." | `backtest_credit_cost` | credits |
| 3 | `feature` | Data checked first | "The preview also checks that market data covers your dates." | Illustration: calendar with check marks | credits |
| 4 | `cta` | Run your first test | "Start free at AlgoAgentX." | Logo, web address, risk line | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

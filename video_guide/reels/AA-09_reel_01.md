# [AA-09_reel_01] Reel: Credits and subscription

> Source script: `scripts/AA-09_credits_and_subscription.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-09_reel_01` |
| Source video | `AA-09` |
| Length | 15 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |
| Note | Batch 2 |

One message: `Credits are shown before each test, and there is a free plan.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | Know the cost first | "No surprise charges for a backtest." | Illustration: price tag with a check mark | none |
| 2 | `screenshot` | Cost before every run | "The credit cost is shown before you run a test." | `backtest_credit_cost` | credits |
| 3 | `feature` | Free plan available | "Start on the free plan and upgrade only when you need more." | Illustration: gift box opening | free_plan |
| 4 | `cta` | Start free | "Create your free account at AlgoAgentX." | Logo, web address, risk line | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

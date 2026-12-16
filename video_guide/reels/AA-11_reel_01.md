# [AA-11_reel_01] Reel: Funded backtest

> Source script: `scripts/AA-11_funded_backtest.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-11_reel_01` |
| Source video | `AA-11` |
| Length | 20-25 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |
| Note | Batch 2 |
| Note | Needs asset funded_rules_preview approved first |
| Note | Do not name a prop firm |

One message: `See where a strategy would have broken funded-account rules.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | Check the rules first | "Would your strategy break a daily loss limit?" | Illustration: shield with a dashed limit line | none |
| 2 | `screenshot` | Test against account rules | "Set the profit target, daily drawdown and maximum drawdown, then simulate on past data." | `funded_rules_preview` | test_before_risk |
| 3 | `feature` | See every rule breach | "The report shows each day against the limits, and where a rule broke." | Illustration: calendar with one red day | metrics |
| 4 | `cta` | Run a funded simulation | "Try it at AlgoAgentX." | Logo, web address, risk line. Add: 'Simulation only. Not a prop-firm result.' | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

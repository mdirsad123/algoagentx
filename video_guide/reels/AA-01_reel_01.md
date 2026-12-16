# [AA-01_reel_01] Reel: What AlgoAgentX does

> Source script: `scripts/AA-01_what_algoagentx_does.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-01_reel_01` |
| Source video | `AA-01` |
| Length | 15-20 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |

One message: `Test a strategy on past data before you risk money.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | Test before you risk | "Would you trade a strategy you've never tested?" | Illustration: a trader at a fork, one path a chart, the other a question mark | test_before_risk |
| 2 | `screenshot` | Backtest on historical data | "AlgoAgentX runs your strategy on historical market data." | `landing_hero` | test_before_risk |
| 3 | `feature` | Free plan. No broker needed. | "Start on the free plan. You don't even need a broker account." | Illustration: open lock and a calendar of candles | free_plan, no_broker |
| 4 | `cta` | Start backtesting free | "Test your next idea at AlgoAgentX." | Logo, web address, risk line | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

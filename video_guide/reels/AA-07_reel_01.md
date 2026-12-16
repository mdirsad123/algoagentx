# [AA-07_reel_01] Reel: Backtest history

> Source script: `scripts/AA-07_backtest_history.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-07_reel_01` |
| Source video | `AA-07` |
| Length | 15-20 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |
| Note | Batch 2 |

One message: `Compare all your tests and filter out deep drawdowns.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | Stop testing from memory | "Which version of your strategy was better?" | Illustration: several chart cards side by side | none |
| 2 | `screenshot` | Every run saved | "Every backtest is saved with its return and drawdown." | `backtest_history` | backtest_trade_log |
| 3 | `feature` | Filter by drawdown | "Filter runs by date, instrument or maximum drawdown." | Illustration: funnel over chart cards | metrics |
| 4 | `cta` | Compare your ideas | "Start free at AlgoAgentX." | Logo, web address, risk line | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

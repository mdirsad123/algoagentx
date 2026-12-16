# [AA-06_reel_02] Reel: Read a backtest report

> Source script: `scripts/AA-06_read_a_backtest_report.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-06_reel_02` |
| Source video | `AA-06` |
| Length | 20-25 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |

One message: `Check every simulated trade, not only the total.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | Check the trades, not the total | "Do you know why your strategy wins?" | Illustration: list of trades with one highlighted | none |
| 2 | `screenshot` | Every simulated trade | "Every simulated trade is listed, winners and losers." | `backtest_report_trades` | backtest_trade_log |
| 3 | `screenshot` | Equity curve over time | "Follow the account value over the whole test." | `backtest_report_equity` | backtest_trade_log |
| 4 | `feature` | Profit factor, Sharpe, expectancy | "Plus win rate, profit factor, Sharpe and expectancy for every run." | Illustration: four metric tiles | metrics |
| 5 | `cta` | Get the full report | "Start free at AlgoAgentX." | Logo, web address, risk line | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

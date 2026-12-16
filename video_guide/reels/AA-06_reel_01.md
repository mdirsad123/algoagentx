# [AA-06_reel_01] Reel: Read a backtest report

> Source script: `scripts/AA-06_read_a_backtest_report.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-06_reel_01` |
| Source video | `AA-06` |
| Length | 15-20 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |

One message: `Read drawdown together with return.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | Return isn't the whole story | "High return. But how deep did it fall?" | Illustration: mountain with a deep valley | none |
| 2 | `screenshot` | Drawdown next to profit | "The report shows drawdown right next to net profit and return." | `backtest_report_top` | metrics |
| 3 | `screenshot` | See every fall | "The drawdown curve shows every drop from a peak." | `backtest_report_drawdown` | backtest_trade_log |
| 4 | `cta` | Read your own report | "Test your strategy at AlgoAgentX." | Logo, web address, risk line | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

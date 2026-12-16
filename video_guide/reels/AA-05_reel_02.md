# [AA-05_reel_02] Reel: Run a backtest

> Source script: `scripts/AA-05_run_a_backtest.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-05_reel_02` |
| Source video | `AA-05` |
| Length | 25-30 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |

One message: `Set capital, risk, stop-loss and reward-to-risk, then test.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | Your rules, your risk | "Test with your own risk settings." | Illustration: sliders and a shield | none |
| 2 | `problem` | Guessing costs real money | "Trying a new idea with real money is an expensive way to learn." | Illustration: falling coin stack | none |
| 3 | `steps` | Strategy. Market. Risk. Run. | "Pick a strategy. Choose market and dates. Set capital and risk. Preview, then run." | `backtest_setup` | backtest_settings |
| 4 | `screenshot` | Every trade recorded | "Every simulated trade is recorded in the report." | `backtest_report_trades` | backtest_trade_log |
| 5 | `cta` | Backtest free | "Start free at AlgoAgentX." | Logo, web address, risk line | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

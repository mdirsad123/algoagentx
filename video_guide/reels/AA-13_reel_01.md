# [AA-13_reel_01] Reel: Support

> Source script: `scripts/AA-13_support_tickets.md`. Rules: `AlgoAgentX_Video_Guide_Master_Plan_v3.md` section 4 and phase C3;
> scene templates and claims: `AlgoAgentX_AI_YouTube_Automation_Master_Plan_v2.md` sections 4-5.

| Field | Value |
|---|---|
| Reel ID | `AA-13_reel_01` |
| Source video | `AA-13` |
| Length | 15 s |
| Size | 1080x1920 (9:16). Keep text away from the top and bottom safe margins |
| Status | draft: tracked in `video_guide/README.md` |
| Note | Batch 3 |
| Note | Needs asset support_assistant approved first |

One message: `Instant answers with sources, or a ticket to the team.`

| Scene | Template | Headline on screen | Voice | Picture | Claim ID |
|---:|---|---|---|---|---|
| 1 | `hook` | Stuck? Ask. | "Got a question about your backtest?" | Illustration: speech bubble with a question mark | none |
| 2 | `screenshot` | Answers with sources | "The AI Assistant answers from our help articles and shows its sources." | `support_assistant` | none |
| 3 | `feature` | Or ask our team | "Need a person? Open a ticket in one click." | Illustration: ticket and a headset | none |
| 4 | `cta` | Get started free | "Start free at AlgoAgentX." | Logo, web address, risk line | none |

**Risk line (on the `cta` scene and in the caption):**

> Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.

## Check before rendering

- [ ] Every screenshot asset ID has `status: approved` in `ad_assets/assets.json`
- [ ] Every screenshot that shows results has the overlay "Hypothetical backtest"
- [ ] Each claim ID exists in master plan section 5; no banned claim (profit, payout, funded pass, "risk-free", live trading, broker connection, landing-page sample numbers, prices)
- [ ] Headlines are 7 words or fewer and fit the 9:16 safe area
- [ ] Illustrations contain no text, logos, numbers or product screens

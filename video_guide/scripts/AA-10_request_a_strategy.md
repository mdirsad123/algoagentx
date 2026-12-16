# [AA-10] Request a Strategy from the Team

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-10` |
| Route | `/strategies` ("Request Strategy" tab), `/strategies/requests/[requestId]`, `/strategies/requests/[requestId]/edit`, `/strategies/[strategyId]/refine` |
| How to get there | Sidebar: "Strategies" > "Request Strategy". Dashboard "Request Strategy" |
| Audience | Experienced user |
| Plan or approval needed | Requests per month depend on the plan ("Strategy Requests / Month" on the pricing page) `CHECK IN LIVE APP` |
| Length | 4-5 minutes |
| Recording file | `AA-10_request_strategy.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-09` / `AA-11` |
| Code checked | `app/(user)/strategies/page.tsx`, `app/(user)/strategies/requests/[requestId]/page.tsx`, `.../edit/page.tsx`, `app/(user)/strategies/[strategyId]/refine/page.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Describe your trading rules and send them to the AlgoAgentX team, who build the strategy.
You follow the request, answer questions, and later ask for improvements (a V2 refinement).

**After this video, the viewer can:**

- Fill and submit a strategy request with chart screenshots
- Track its status and reply to a clarification
- Request a refinement of a ready strategy

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| "Request a Professional Strategy Build" | The form. Badges: "Mandatory: Title, Entry, Exit, Risk"; "Outcome: Private deployment with publish option" | |
| "Strategy Title *" | Required, 3+ characters | "Demo Breakout Retest" |
| "Strategy Type", "Market", "Timeframe" | Optional | "Breakout", "Forex", "15m" |
| "Entry Rules *", "Exit Rules *", "Risk Rules *" | Required, 3+ characters | Demo text, see row 3 |
| "Confirmation Rules", "Invalidation Rules", "Trade Management Rules", "Additional Notes" | Optional depth | |
| "Chart Screenshots *" | At least 2, max 6 images, PNG/JPEG/WEBP, 5 MB each | 2 demo chart images |
| "Submit Strategy Request" | Sends the request | Click |
| "My Strategies" tab sections | "Pending / Review Requests", "In Development", "Ready Strategies", "Closed Requests", "My Private Strategies", "Published from My Requests" | |
| Status badges | "Pending Review", "Under Review", "Under Development", "Needs Clarification" ... | |
| "View Request", "Update Request", "Open Strategy", "Request Refinement" | Request actions | |
| Edit page "Update Strategy Request": "Admin Clarification", "Additional Clarification Reply" | Answer the team's questions | |
| Refine page "Request Strategy Refinement": "What should be improved? *", "Rule changes for V2", "Submit Refinement Request" | Ask for a V2 without changing the original | Show only |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Mandatory fields must be at least 3 characters long." | Fill the four required fields |
| "Upload at least 2 chart screenshots before submitting." | Add two chart images |
| "This request can no longer be edited. Please create a refinement request." | The request is closed or built. Use "Request Refinement" |
| "Please describe what should be improved." | Fill the required field on the refine page |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: two demo chart images (no broker name or account number in them); one older request in "Needs Clarification" with an admin note; one "Ready" strategy from a request `CHECK IN LIVE APP`
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: submitting creates a real request for the team. Tell the team before recording, or cancel it after

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Open `/strategies`, click "Request Strategy" | The request form | "If you have trading rules but don't want to code them, you can ask our team to build the strategy for you." | Title card "Request a strategy" |
| 2 | 0:15-0:40 | Type "Demo Breakout Retest", "Breakout", "Forex", "15m" | "Strategy Identity" filled | "Give it a clear title, and if you know them, the type, market and timeframe." | |
| 3 | 0:40-1:30 | Type in "Entry Rules *": "Enter long when a 15m candle closes above the previous day high and the next candle retests it." "Exit Rules *": "Stop below the retest low. Target 2R." "Risk Rules *": "Risk 1% per trade. Max 2 trades per day." | Rules filled | "The required parts are entry, exit and risk rules. Be exact: what has to happen, where the stop goes, where you take profit, and how much you risk." | Speed up typing 3x |
| 4 | 1:30-1:50 | Scroll past the optional fields | "Advanced Logic & Notes" | "The optional fields help the team: confirmation, what cancels a setup, and how you manage a trade." | |
| 5 | 1:50-2:15 | Upload two demo chart images | Thumbnails with "Remove" | "Add at least two chart screenshots that show an entry and an exit." | |
| 6 | 2:15-2:35 | Click "Submit Strategy Request" | "Strategy request submitted successfully. Track progress in My Strategies." | "Submit, and you can track it in My Strategies." | |
| 7 | 2:35-3:10 | Click "My Strategies" tab, show "Pending / Review Requests" | Request with status badge | "Each request shows its status: pending review, under development, or ready." | |
| 8 | 3:10-3:45 | Open the older request, click "Update Request" | "Admin Clarification", "Additional Clarification Reply" | "If the team needs more detail, the status becomes Needs Clarification. Update the request and reply here." | Do not submit |
| 9 | 3:45-4:20 | Open a ready strategy, click "Request Refinement" | "Request Strategy Refinement" | "When a strategy is ready, you can ask for a version two. The original stays unchanged." | Do not submit |
| Last | 4:20-4:35 | Back to `/strategies` | | "When it's ready, backtest it like any other strategy. Next: funded account backtests." | End card |

## 5. YouTube details

- Title: `Get a Strategy Built for You: AlgoAgentX Strategy Requests`
- Chapters: `0:00 Intro`, `0:15 Fill the form`, `1:50 Screenshots`, `2:35 Track status`, `3:10 Clarifications`, `3:45 Request a V2`
- Thumbnail: headline `We Build Your Strategy`, picture `strategy_request_form` (proposed asset)

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| Write rules the team can build | "The required parts are entry, exit and risk rules." | 30-45 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `strategy_request_form` (proposed) | Filled form, identity and core rules | Nothing private |

### Reel from script

`reels/AA-10_reel_01.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] No promise about how fast a strategy is built
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame (chart images too)

Status is tracked only in `video_guide/README.md`.

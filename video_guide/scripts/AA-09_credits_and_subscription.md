# [AA-09] Credits and Subscription

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-09` |
| Route | `/credits`, `/pricing`, `/billing/checkout` |
| How to get there | Sidebar: Account & Billing > "Credits" and "Subscription" (`/pricing`). Backtest Studio "Manage credits" |
| Audience | New user |
| Plan or approval needed | None to view. Paid plans and top-ups need payment |
| Length | 3-4 minutes |
| Recording file | `AA-09_credits_subscription.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-08` / `AA-10` |
| Code checked | `app/(user)/credits/page.tsx`, `app/(user)/pricing/page.tsx`, `app/(user)/billing/checkout/page.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Credits pay for backtests. A subscription adds included credits every period; wallet
credits are top-ups. Included credits are used first, then wallet credits.

**After this video, the viewer can:**

- Read their credit balance and the order credits are used in
- Compare plans and choose one
- Top up wallet credits and review the order before paying

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| Credits "Current Balance": "Total available credits", "Wallet credits", "Subscription credits", "Last updated", "Refresh" | Balance | Blur numbers |
| "Quick Actions" > "Select Top-up Pack", "Custom Amount (USD)", "Top Up" | Choose a pack and continue to checkout | Select a pack, do not pay |
| "Top Up Credits" pack cards, "Popular" badge | Admin-managed packs | Show |
| "Transaction History" | Recent credit transactions | Blur |
| Pricing "USD Pricing & Subscriptions" | Plan list. "Choose a plan with recurring included credits. If included credits are exhausted, wallet credits are used." | Read |
| "Monthly" / "Yearly" | Billing period | "Monthly" |
| "Current Subscription": "Plan", "Status", "Included Credits", "Next Refill / Reset" | Your plan | Demo FREE plan |
| Plan card buttons "Start Free Trial", "Buy Monthly" / "Buy Yearly", "Current Plan", "Continue with Credits" | Choose a plan | Hover only |
| "Feature Comparison" | "Included Credits", "Daily Backtests", "Concurrent Backtests", "Active Custom Strategies", "Strategy Requests / Month", "Max Date Range", "Export Results" ... | Read rows |
| "Credit-Only Option" > "Buy Now" | Pay per use | Hover |
| Checkout "Billing Checkout": "Purchase Summary", "Coupon", "Payment Method", "Order Summary", "Final payable amount" | Review before paying. "Preview only. No subscription activation or credits addition happens here." | Show, do not pay |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Your backtest credits are insufficient." (Backtest Studio) | Top up or upgrade here |
| "Pricing plans could not be loaded." | Click "Refresh" |
| "No active subscription found. You can start with FREE plan or buy a paid plan." | Choose the free plan or a paid plan |
| "Coupon is not valid" | Check the code |
| "Checkout cancelled" / "Payment failed" | No charge was completed. Try again or open a billing support ticket |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: demo account on FREE plan with some credits; one past credit transaction
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden: blur balances and transaction amounts
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: do not complete any payment. Do not click "Proceed"/"Pay" in checkout `CHECK IN LIVE APP` for the final button label. Do not read prices aloud; they change
- [ ] Known display issue: the pricing page line "Final usage order: subscription included credits â†’ wallet credits ..." shows broken arrow characters. Keep it out of frame until it is fixed

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Open `/credits` | "Current Balance" | "Every backtest uses credits. Let's see where your credits come from and how to add more." | Title card "Credits and plans" |
| 2 | 0:15-0:45 | Hover "Wallet credits" and "Subscription credits" | Balance split | "You have two kinds: subscription credits, which come with your plan and are used first, and wallet credits, which you top up and use after that." | Blur numbers |
| 3 | 0:45-1:15 | Click a pack under "Select Top-up Pack", point at "Top Up" | Pack selected | "To top up, pick a pack or enter a custom amount and continue to checkout." | Do not show prices close up |
| 4 | 1:15-1:35 | Scroll to "Transaction History" | List | "Transaction History shows every credit added or used." | Blur |
| 5 | 1:35-2:15 | Open "Subscription" in the sidebar (`/pricing`), switch "Monthly"/"Yearly" | Plans, "Current Subscription" | "Plans add included credits every period and raise your limits. Here you see your current plan and when it refills." | |
| 6 | 2:15-2:45 | Scroll to "Feature Comparison" | Table rows | "Compare plans here: included credits, daily backtests, how many custom strategies you can keep, and the maximum date range per test." | Zoom on rows |
| 7 | 2:45-3:15 | Click a paid plan's "Buy Monthly" | "Billing Checkout": summary, coupon, payment method | "Checkout shows the order before you pay: what you get, any coupon, and the payment method. Nothing is charged until you confirm." | Stop here. Do not pay |
| Last | 3:15-3:30 | Go back | | "The cost of each backtest is always shown before it runs, so you're never surprised. Next: asking our team to build a strategy." | End card |

## 5. YouTube details

- Title: `AlgoAgentX Credits and Plans Explained`
- Chapters: `0:00 Intro`, `0:15 Two kinds of credits`, `0:45 Top up`, `1:35 Plans`, `2:15 Compare features`, `2:45 Checkout`
- Thumbnail: headline `How Credits Work`, picture `backtest_credit_cost`

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| Two kinds of credits | "You have two kinds" | 20-25 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `credits_balance` (proposed) | Top Up Credits pack cards | Balance and history |

### Reel from script

`reels/AA-09_reel_01.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of profit, payout or passing a funded challenge, and no "risk-free"
- [ ] No prices spoken or shown close up unless checked on the live site the same day
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

# [AA-13] Support: AI Assistant and Tickets

> Rules and the video list: `AlgoAgentX_Video_Guide_Master_Plan_v3.md`. Check the real page before recording.

## 1. Details

| Field | Value |
|---|---|
| Video ID | `AA-13` |
| Route | `/support-tickets` (`?ticket=<id>` opens one ticket; old links `/support-tickets/[ticketId]` redirect there) |
| How to get there | Sidebar: Support > "Support Tickets". Dashboard Quick Actions "Support Ticket" |
| Audience | All users |
| Plan or approval needed | Tickets: none. AI Assistant: may not be included in every plan ("The AI Assistant isn't included in your current plan. Our support team can still help through a ticket.") |
| Length | 3-4 minutes |
| Recording file | `AA-13_support.mp4` |
| Format | 1920x1080, 30 fps |
| Previous / next video | `AA-12` / `AA-14` |
| Code checked | `app/(user)/support-tickets/page.tsx`, `app/(user)/support-tickets/[ticketId]/page.tsx`, `components/support/SupportAssistant.tsx` on 2026-12-15 |

## 2. Page guide

**What this page is for:** Get an instant answer from the AI Assistant, or contact the support team with a ticket
and follow the conversation.

**After this video, the viewer can:**

- Ask the AI Assistant and open its sources
- Create a ticket with a category, priority and attachment
- Reply to and close a ticket

**Fields and buttons**

| Name on screen | What it does | Safe example |
|---|---|---|
| Modes "AI Assistant", "My Tickets", "Create Ticket" | The three parts of Support | |
| Assistant: suggestion topics "Strategy", "Backtesting", "Brokers", "Credits", "Live trading" | Ready questions | "How do credits work?" |
| Message box "Ask about strategies, backtests, brokers, credits…", send button | Ask a question | |
| "Sources" / "Related articles", "Helpful?" | Answer sources and feedback | Click a source |
| "Create support ticket" (from a conversation), "New conversation" | Escalate or start again | Show only |
| Create Ticket: categories "Technical", "Billing", "Strategy", "Backtest", "Broker", "Live trading", "Other" | Topic | "Backtest" |
| "Short subject", message box, priority ("Low priority" ... "Urgent priority"), attachments | Ticket content | Demo text |
| "Submit ticket" | Sends the ticket | Click |
| My Tickets list, "Create a ticket" | Your tickets | |
| Ticket view: "Write a reply to support team...", "Send reply", "Close Ticket" | Conversation | Reply once |

**Common problems**

| Message or problem | What to do |
|---|---|
| "Please add a subject and message." | Fill both |
| "The AI Assistant is temporarily unavailable. Please create a support ticket instead." | Use "Create Ticket" |
| "Add a reply message or attachment." | Type a reply |
| "This ticket is closed. Sending a new reply will reopen it from backend if allowed." | Reply to reopen, or create a new ticket |

## 3. Before recording

- [ ] Demo account is open, with demo data ready: one existing ticket with a support reply; AI Assistant enabled on the demo plan `CHECK IN LIVE APP`
- [ ] Emails, phone numbers, keys, account numbers and balances are hidden; attachment is a harmless demo image
- [ ] Browser zoom is at the standard size; other tabs and notifications are closed
- [ ] Microphone test is done
- [ ] I know what not to click: submitting creates a real ticket. Tell the support team first, and close it after recording

## 4. Recording script

| # | Time | Do this | Viewer sees | Say this | Edit note |
|---:|---|---|---|---|---|
| 1 | 0:00-0:15 | Open Support | "Support", three modes | "Need help? Ask the AI Assistant for an instant answer, or open a ticket for our team." | Title card "Support" |
| 2 | 0:15-0:55 | Click "Credits" topic, then "How do credits work?" | Answer with "Sources" | "The assistant answers from our help articles and shows its sources, so you can read more." | |
| 3 | 0:55-1:10 | Click a source, then "Helpful?" | Article, feedback | "Tell us if the answer helped." | |
| 4 | 1:10-2:00 | Click "Create Ticket", choose "Backtest", type subject "Demo: preview shows data missing", message, set priority, attach an image, "Submit ticket" | "Support ticket submitted" | "For anything the assistant can't solve, create a ticket. Choose a category, write a short subject, and give details: instrument, timeframe, dates and what you saw. A screenshot helps." | Speed up typing |
| 5 | 2:00-2:40 | Click "My Tickets", open the existing ticket | Conversation | "My Tickets shows every ticket and our replies." | |
| 6 | 2:40-3:05 | Type a reply, "Send reply", point at "Close Ticket" | "Reply sent" | "Reply here, and close the ticket when your problem is solved." | |
| Last | 3:05-3:20 | | | "Next: your profile and settings." | End card |

## 5. YouTube details

- Title: `How to Get Help in AlgoAgentX: AI Assistant and Support Tickets`
- Chapters: `0:00 Intro`, `0:15 AI Assistant`, `1:10 Create a ticket`, `2:00 Replies`
- Thumbnail: headline `Get Help Fast`, picture `support_assistant` (proposed asset)

## 6. Reuse

### Clips from this recording

| Idea | First words | Length | Time in recording |
|---|---|---:|---|
| Instant answers with sources | "The assistant answers from our help articles" | 20-30 s | `Fill in after recording` |

### Screenshots for ads

| Asset ID | What to capture | Hide |
|---|---|---|
| `support_assistant` (proposed) | One answered question with Sources | Nothing private |

### Reel from script

`reels/AA-13_reel_01.md`

## 7. Check before publishing

- [ ] Every label and route matches the live app, and no `CHECK IN LIVE APP` notes remain
- [ ] No promise of response times
- [ ] Plan limits or required approval are mentioned
- [ ] No private data is visible in any frame

Status is tracked only in `video_guide/README.md`.

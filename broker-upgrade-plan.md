# Broker Page Upgrade Plan

**Project:** `stock_market/algoagentx`
**Date:** 14 Dec 2026
**Status:** Plan only. No code has been changed.
**Main rule:** The broker page never fetches from a broker by itself. Data is fetched only when you click **Sync**, and once a day at 3:30 AM IST.
**Focus:** TradeLocker and MT5

---

## 1. Goal

Split today's single long page into two simple screens:

| Screen | URL | Purpose |
|---|---|---|
| Broker list | `/brokers` | Small cards: name, status, balance, provider, and a **View** button |
| Account overview | `/brokers/[accountId]` | Stat cards, then calendar, then all statistics for one account |

Design reference: the GFT dashboard for the order of the sections, TradeZella for the account selector, filter button and weekly totals. We keep the AlgoAgentX dark purple theme.

## 2. What is wrong today

- `app/(user)/brokers/page.tsx` is 847 lines. The list, five connect forms, delete flow and cTrader test order are all in one file.
- Every account shows every detail (last connection, metrics, funded rules), so 13 accounts make a very long page.
- "Connect Broker" opens inside the page and pushes the accounts down.
- Closed trades are not saved at account level. The app only works out today's P&L, so there is nothing to build a calendar or win rate from yet.

## 3. What we can reuse

| Need | Already in the project |
|---|---|
| Account list, balance, equity | `GET /broker-accounts` (`financial` field) |
| Funded limits | `funded_daily` in the same response |
| TradeLocker closed trades | `get_closed_trades_history()` in `services/brokers/tradelocker.py` |
| MT5 closed deals | `get_deals_pnl()` in `services/brokers/mt5_agent.py` (agent command `FETCH_DEALS_PNL`) |
| Open positions | `GET /broker-accounts/{id}/positions` |
| Calendar | `components/backtest-report/DailyPnlMonthCalendar.tsx` |
| Charts and popups | `recharts`, `components/ui/dialog.tsx`, `dropdown-menu.tsx`, `popover.tsx` |

So the real new work is: **save closed trades, calculate statistics, build two clean screens.**

---

## 4. Screen 1: Broker list

```
Brokers                                              [ + Add Broker ]

┌────────────────────────┐ ┌────────────────────────┐ ┌────────────────────────┐
│ GFT_PHASE1_X940 5K     │ │ GFT_PHASE1_X332 5K     │ │ MT5 Demo               │
│ ● Connected            │ │ ● Connected            │ │ ● Connected            │
│                        │ │                        │ │                        │
│ $4,923.68              │ │ $ ...                  │ │ $ ...                  │
│ TradeLocker   [ View ] │ │ TradeLocker   [ View ] │ │ MT5           [ View ] │
└────────────────────────┘ └────────────────────────┘ └────────────────────────┘

▸ Needs attention (2)
```

**Rules**

- The card shows only name, status, balance and provider. Nothing else.
- 3 cards per row on desktop, 2 on tablet, 1 on mobile.
- The main grid shows connected accounts only. Disconnected, error and agent-offline accounts sit in the collapsed **Needs attention** row with a **Reconnect** button, so they never disappear completely.
- If the balance is old, show a small "Updated 3h ago". If there is no balance, show "—", never 0.
- **Add Broker** opens a popup: choose provider, then fill the form. The existing forms are moved into it, not rewritten.
- Remove the three count boxes (Total / Connected / Available Providers).
- Keep the plan-limit notice as one thin line. At the limit (you are at 13 of 10), Add Broker shows the limit message instead of opening a form.

**Where the old buttons go:** Test, Sync Instruments, Reconnect, Edit and Delete move to a **Manage** menu on the account overview. cTrader "select account" and "test order" move there too, for cTrader accounts only.

---

## 5. Screen 2: Account overview

```
← Brokers   [ GFT_PHASE1_X940 5K ▾ ]  ● Connected     [ Filter ] [ Sync ] [ Manage ▾ ]
TradeLocker · Last synced today, 3:31 AM

A. TOP CARDS
[ Balance ]  [ Net P&L ]  [ Win rate ]  [ Profit factor ]
[ Equity  ]  [ Today P&L ] [ Avg win / avg loss ] [ Max drawdown ]

B. FUNDED LIMITS (funded accounts only)
Daily loss left  ████████░░      Max loss left  ███████░░░

C. CALENDAR
‹ December 2026 ›                                   Month: +$83.60
Mon    Tue    Wed    Thu    Fri    Sat    Sun   |  Week total
       ..     ..     +33.07 -3.42               |  +29.65
+27.68 -32.50 -53.09 +30.32                     |  -27.59
+81.54                                          |  +81.54

D. CHARTS
[ Cumulative P&L ]                 [ Daily P&L bars ]

E. ALL STATISTICS
[ P&L ]  [ Activity ]  [ Streaks ]  [ Costs ]
[ Best / worst ]  [ Weekday ]  [ Symbol ]  [ Long / short ]

F. TRADES
[ Closed trades ]  [ Open positions ]
```

### Top bar

- **Account selector:** changes account without going back to the list.
- **Sync button:** the only button on this page that fetches trades, balance and open positions. The last sync time is always shown next to the provider name. See section 6.3.
- **Filter button:** one small popover with three filters:
  - Date: All time (default), This month, Last 7 / 30 / 90 days, Custom
  - Symbol
  - Side: All / Long / Short
- Filters go in the URL, so browser reload and back keep them. Filtering, reloading and changing account read only our database.
- Filters change closed-trade statistics only. Balance, equity, today P&L and funded limits are not filtered; they show the latest saved values.

### Sections

| Section | Content |
|---|---|
| A. Top cards | 8 cards as drawn above |
| B. Funded limits | Two progress bars from the existing `funded_daily` data. The other details open under "More details" |
| C. Calendar | Green/red days with P&L and trade count, plus a weekly total column. Clicking a day shows that day's trades |
| D. Charts | Cumulative P&L line and daily P&L bars |
| E. P&L | Average day, average trade, average winning/losing trade, average winning/losing day |
| E. Activity | Total, winning, losing and breakeven trades, trading days, trades per day, average hold time |
| E. Streaks | Longest win/loss streak in trades and in days |
| E. Costs | Commission, swap, total fees |
| E. Best / worst | Best and worst trade, day, week and month |
| E. Breakdowns | By weekday, by symbol, long vs short |
| F. Trades | Table, 25 per page. Open positions are the ones saved at the last sync, labelled "As of last sync" |

### States to handle

| State | What the user sees |
|---|---|
| Never synced | Saved balance, plus "Click Sync to load your trade history" |
| Sync running | Old statistics stay visible. The button shows "Syncing..." and is disabled |
| No trades | "No closed trades yet" |
| Sync failed | Last saved statistics stay visible with a warning. You can click Sync again |
| MT5 agent offline | Saved statistics plus "Agent offline, last synced at ..." |
| Other brokers (Upstox, cTrader, crypto) | Balance and Manage menu, plus "Detailed statistics are not available for this broker yet" |

---

## 6. Backend plan

```
Sync button  ─┐
              ├→  background sync  →  saved tables  →  analytics API  →  page
Daily 3:30 AM ┘   (only step that
                   calls the broker)
```

The page reads only our database. Opening it 100 times makes zero broker requests.

### 6.1 Two new tables

**`broker_closed_trades`** (one row per broker close)

`id`, `broker_account_id` (delete cascade), `external_account_id`, `external_trade_id`, `position_id`, `symbol`, `side`, `quantity`, `open_price`, `close_price`, `opened_at`, `closed_at`, `gross_pnl`, `commission`, `swap`, `net_pnl`

- Unique on `broker_account_id + external_account_id + external_trade_id`, so syncing again never creates duplicates.
- `external_account_id` is the TradeLocker account ID or MT5 login. If a broker entry is edited to point to another account, the two histories do not mix.
- Symbol, side, quantity and prices may be empty.

**`broker_trade_sync_state`** (one row per account)

`status`, `last_synced_at`, `last_trigger` (manual or daily), `history_from`, `open_positions`, `last_error`

### 6.2 API

| Endpoint | Purpose |
|---|---|
| `GET /broker-accounts/{id}/analytics` | All cards, calendar days, charts, statistics and sync status in one response. Accepts `from`, `to`, `symbol`, `side` |
| `GET /broker-accounts/{id}/trades` | Trade table with the same filters, plus pages |
| `POST /broker-accounts/{id}/trades/sync` | Called only by the Sync button. Starts a background sync and returns immediately |

All three use the existing `get_broker_account_or_404` ownership check, so one user can never read another user's account.

### 6.3 Sync rules

**Broker data is fetched in only two cases:**

| When | What happens |
|---|---|
| You click **Sync** | Syncs that one account |
| Every day at **3:30 AM IST** | Syncs all connected TradeLocker and MT5 accounts, one after another |

**Never fetched automatically:** opening the list, clicking View, changing account, changing filters, reloading, or leaving the page open. While a sync is running, the page checks its progress in our database, not at the broker.

**What one sync fetches:** new closed trades, balance/equity and open positions. Nothing else: no instruments, no candles. After the first full sync it asks only for trades since the last sync, plus a 2-day overlap. That is roughly 5 small requests for a normal account.

**Limits that protect live trading**

1. Only one broker sync runs at a time on the whole server. Others wait in the queue.
2. After a sync, the button is disabled for 5 minutes for that account.
3. There is no "Sync all" button. The daily job covers that.
4. The daily job waits 10 seconds between accounts.
5. Orders always go first. The current TradeLocker client already pauses background reads while an order is being placed.
6. If TradeLocker reports a rate limit, stop that sync and keep the old data. The daily job moves on and does not keep retrying.
7. Save only a complete, valid read. A half-finished read never replaces good data.
8. The sync only reads. It never places, changes or closes an order.
9. Setting `BROKER_DAILY_SYNC_ENABLED=false` turns off the daily job without affecting anything else.

**Daily job setup**

- Add one entry to the scheduler that already runs (`market_data_history_scheduler`, India time by default). It only sends the task; the main `celery_worker` does the work.
- **Do not start a scheduler for the main Celery app.** None is running today, and starting one would also switch on old AI screener jobs every 30 minutes.
- Do not use the `live_history` queue, which prepares candles for live strategies.
- Keep the time in settings (`BROKER_DAILY_SYNC_TIME=03:30`) so it can be changed easily.
- If the server is down at 3:30 AM, that day's run is skipped. You can click Sync.

**Why 3:30 AM needs care:** in winter, 3:30 AM IST is exactly 17:00 in New York, when the X940 funded day resets and the live system records the new starting balance. So the daily job must sync a funded account only after its new rule day is recorded. If it is not ready, move that account to the end of the queue. If it is still not ready after 15 minutes, skip it for that day.

**Existing live trading reads stay as they are.** The live workers already refresh balances for accounts they are using. This plan does not add to, remove or change that.

**TradeLocker**
- One request returns about 20 trades and all accounts share one rate limit. The current client already makes background reads wait while an order is being placed. Keep using that client and its rate limiter.
- Its current limit is 5,000 closes per account. Above that, show an "incomplete history" warning.

**MT5**
- MT5 sends separate deals for entry and exit. Group them by `position_id` and include the commission of both.
- The agent runs commands one by one in the same loop as orders. Fetch history in 90-day parts, up to 12 months, so a big request does not delay an order.
- MT5 normally reports deal times in broker server time, not UTC. Ask for deals up to "now + 1 day" so the newest ones are not missed, and use the broker server date for the calendar.
- This needs no update to the Windows agent.

---

## 7. How each number is calculated

Calculate in the backend only, with `Decimal`, so every screen shows the same value.

| Number | Formula |
|---|---|
| Trade | One position. Partial closes of the same position are added together. It counts on the day of its final close |
| Net P&L | Profit + commission + swap (fees are negative) |
| Win / loss / breakeven | Net P&L above / below / equal to 0 |
| Win rate | Winning trades ÷ all trades |
| Profit factor | Total of winning trades ÷ total of losing trades. Show "—" if there are no losses |
| Avg win / avg loss | Average winning trade ÷ average losing trade |
| Max drawdown | Biggest fall from a peak of cumulative closed P&L. Open-trade drawdown is not included |
| Average day | Net P&L ÷ days that had a closed trade |
| Today P&L | Net P&L of saved trades closed today, as of the last sync. Do not call the existing live calculation here, because it reads from the broker |
| Calendar day | TradeLocker: account timezone setting, UTC by default. MT5: broker server date |
| Week | Monday to Sunday |

The calendar day and the **funded rule day** are different. The X940 rule day resets at 17:00 New York time, so it is labelled 13 Dec while the GFT calendar says 14 Dec. Always label the funded box "Rule day".

### Test against GFT

X940 has a GFT dashboard to compare with. Expected values from the 14 Dec screenshots:

| Check | Expected |
|---|---|
| Total trades / wins / losses | 40 / 17 / 23 |
| Win rate | 42.5% |
| Net P&L | -76.32 (5,000.00 → 4,923.68) |
| Commission | 7.71 |
| November / December | -159.92 / +83.60 |
| 14 December | +81.54, 8 trades |

Some numbers will differ from GFT, and that is expected:

- **Profit factor:** GFT shows 0.84, calculated before fees. Ours is after fees, so it will be slightly lower. Show "Before fees: 0.84" in the tooltip.
- **Average day:** GFT shows -15.26 because it divides by 5 (the profitable days). There were 11 trading days, so the correct value is -6.94.
- **Week totals:** GFT's "Week 1" is the 1st to the 7th of the month. Ours is Monday to Sunday.

---

## 8. Files

**Frontend (`AlgoAgentXApp`)**

```
app/(user)/brokers/page.tsx                  → only the list, about 150 lines
app/(user)/brokers/[accountId]/page.tsx      → new overview page
components/brokers/
  BrokerCard.tsx
  AddBrokerDialog.tsx                        → provider choice + existing forms
  forms/ (TradeLocker, Mt5, Upstox, Ctrader, Crypto)
  ManageBrokerMenu.tsx                       → test, sync, edit, reconnect, delete
  AccountTopBar.tsx                          → selector, filter, sync button
  AccountStatCards.tsx
  FundedLimits.tsx
  AccountCharts.tsx
  AccountStatistics.tsx
  AccountTrades.tsx
lib/api/broker-analytics.ts
```

`DailyPnlMonthCalendar` gets two optional additions: open on the latest month, and a weekly total column. The backtest reports that already use it must look the same as before.

The old `/broker` page is a second, outdated broker page. Redirect it to `/brokers`.

**Backend (`AlgoAgentXAPI`)**

```
alembic/versions/<new>_broker_closed_trades.py   → after 20270108_live_order_status_values
app/db/models/broker_trades.py
app/services/broker_analytics/sync.py            → TradeLocker and MT5 to one format
app/services/broker_analytics/metrics.py         → formulas only, easy to test
app/api/v1/broker_analytics.py
app/tasks.py                                     → one sync task (button) and one daily task
app/services/market_data/daily_tasks.py          → one new 3:30 AM schedule entry
tests/test_broker_analytics.py
```

---

## 9. Steps

### Step 0: Check broker data (small)
- [ ] Read one page of closed trades from a TradeLocker demo account and note the field names. Our code currently uses only ID, position, times and P&L, so symbol, side, quantity and prices must be confirmed.
- [ ] Read MT5 deals from a demo account and compare the times with the MT5 terminal.

**If TradeLocker does not send symbol or side:** fill them from `live_positions` for bot trades and show "—" for manual trades.

### Step 1: Clean broker list
- [ ] New cards, Add Broker popup, Needs attention row
- [ ] Basic overview page with balance, funded limits and Manage menu
- [ ] Redirect `/broker`

**Done when:** every old action still works, including Upstox and cTrader login returning to `/brokers`. No database change, so this can go live on its own.

### Step 2: TradeLocker data
- [ ] Tables, sync task, formulas, three API endpoints
- [ ] Sync limits from section 6.3
- [ ] Daily 3:30 AM job. Turn it on only after manual sync has worked well for a few days

**Done when:** X940 matches the table in section 7, syncing twice adds no duplicates, another user gets a 404, opening the page makes zero broker requests, and an order placed during a sync is not delayed.

### Step 3: Full overview page
- [ ] Top cards, calendar, charts, statistics, trades table, filters, account selector

**Done when:** all states in section 5 work, and the page is easy to use on mobile.

### Step 4: MT5 data
- [ ] MT5 sync into the same tables, using the same Sync button and daily job. The screens need no change.

**Done when:** totals match the MT5 terminal history report for the same dates.

Deploy each step using `algoagentx/docs/deploy_commands.md`. Take a database backup before Step 2 (`docs/step_to_backup_db.md`).

---

## 10. Not in version 1

Keep these for later so the first version stays simple:

- All accounts combined in one view (needs currency conversion)
- London / New York / Asia session cards (MT5 needs a correct server time offset first)
- R-multiple (needs the original stop loss, which manual trades may not have)
- Custom widgets, journal notes, a single score like Zella Score
- Detailed statistics for cTrader, Upstox and crypto

## 11. Risks

| Risk | How we handle it |
|---|---|
| Sync slows down live trading | No automatic fetching, one sync at a time, orders go first, small MT5 parts |
| Daily job clashes with the funded day reset | Sync a funded account only after its new rule day is recorded |
| Numbers look old | Always show the last sync time |
| Wrong statistics from partial history | Save complete reads only, show history start date and warnings |
| Connect forms break while being moved | Move them without logic changes, test each provider |
| Broker passwords sent without encryption | The site currently opens on `http://` ("Not secure"). Set up HTTPS before adding more accounts |

## 12. Choices made in this plan

Tell me if you want any of these changed before work starts:

1. Disconnected accounts go in a collapsed row instead of being fully hidden.
2. **View** opens a full page, not a popup, because there is too much content for a popup.
3. Win rate and profit factor are calculated after fees.
4. The default date filter is All time.
5. The daily sync runs at 3:30 AM India time, for all connected TradeLocker and MT5 accounts.

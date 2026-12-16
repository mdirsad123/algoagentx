import { test } from "node:test";
import assert from "node:assert/strict";
import { EMPTY_FILTERS, activeFilterCount, readFilters, resolveFilters, writeFilters } from "@/components/brokers/overview-filters";
import { summarizeFundedProgress } from "@/components/brokers/FundedProgress";
import { addTag } from "@/components/brokers/JournalDialog";
import { cardBalance, formatAmount, statusOf } from "@/components/brokers/broker-utils";

test("filters round-trip through the URL and default to All time", () => {
  assert.deepEqual(readFilters(new URLSearchParams("")), EMPTY_FILTERS);
  const state = readFilters(new URLSearchParams("range=custom&from=2026-12-01&to=2026-12-14&symbol=EURUSD&side=long&tag=Breakout"));
  assert.deepEqual(state, { range: "custom", from: "2026-12-01", to: "2026-12-14", symbol: "EURUSD", side: "LONG", tag: "Breakout" });
  assert.equal(writeFilters(state), "?range=custom&from=2026-12-01&to=2026-12-14&symbol=EURUSD&side=LONG&tag=Breakout");
  assert.equal(writeFilters(readFilters(new URLSearchParams("from=bad&range=nope"))), "");
  assert.equal(activeFilterCount(state), 4);
});

test("relative ranges resolve to dates; All time sends no dates", () => {
  const now = new Date(2026, 11, 15);
  assert.deepEqual(resolveFilters(EMPTY_FILTERS, now), { from: null, to: null, symbol: null, side: null, tag: null });
  assert.deepEqual(resolveFilters({ ...EMPTY_FILTERS, range: "month" }, now).from, "2026-12-01");
  assert.deepEqual(resolveFilters({ ...EMPTY_FILTERS, range: "7d", side: "SHORT", tag: "London" }, now), { from: "2026-12-09", to: "2026-12-15", symbol: null, side: "SHORT", tag: "London" });
});

test("card balance is never shown as 0 when unknown", () => {
  const base = { id: "1", broker_name: "TRADELOCKER", broker_code: "TRADELOCKER", account_label: "X940", mode: "DEMO", status: "CONNECTED" } as any;
  assert.equal(cardBalance(base).value, null);
  assert.equal(formatAmount(cardBalance(base).value, "USD"), "—");
  const withBalance = { ...base, financial: { balance: "4923.68", currency: "USD", snapshot_age_seconds: 3 * 3600 } };
  const b = cardBalance(withBalance);
  assert.equal(formatAmount(b.value, b.currency), "$4,923.68");
  assert.equal(b.stale, true);
  assert.equal(cardBalance({ ...base, broker_code: "UPSTOX" }).value, null);
});

test("MT5 account with an offline agent goes to Needs attention", () => {
  const mt5 = { id: "2", broker_name: "MT5", broker_code: "MT5", account_label: "MT5 Demo", mode: "DEMO", status: "CONNECTED" } as any;
  assert.equal(statusOf(mt5, { status: "DISCONNECTED" } as any), "AGENT_OFFLINE");
  assert.equal(statusOf(mt5, { status: "CONNECTED" } as any), "CONNECTED");
});

test("journal tags: trimmed, unique ignoring case, at most 30 characters and 10 tags", () => {
  let tags = addTag([], "  Breakout  ");
  tags = addTag(tags, "breakout");
  tags = addTag(tags, "london   open");
  tags = addTag(tags, "x".repeat(50));
  assert.deepEqual(tags, ["Breakout", "london open", "x".repeat(30)]);
  let many: string[] = [];
  for (let i = 0; i < 12; i += 1) many = addTag(many, `t${i}`);
  assert.equal(many.length, 10);
});

test("funded progress matches the live page formulas (X940 example)", () => {
  const base = {
    status: "ACTIVE", phase_number: 1, phase_name: "Phase 1", phase_started_at: null, initial_account_size: "5000", account_currency: "USD",
    target_required: true, profit_target_pct: "0.08", target_metric: "EQUITY", target_value: "5400", target_progress_pct: null,
    verified_balance: "4833.26", verified_equity: "4833.26", verified_at: null, trading_days: 12, qualifying_days: 1,
    qualifying_day_mode: "MIN_PROFIT_DAY", minimum_qualifying_day_profit_pct: "0.005", minimum_trading_days: 3, days_needed: 2,
    target_reached_at: null, pass_ready_at: null, passed_at: null, breached_at: null, breach_reason: null,
  };
  const s = summarizeFundedProgress(base);
  assert.equal(s.progressPct, 0);
  assert.equal(Number(s.profitRequired?.toFixed(2)), 566.74);
  assert.equal(s.targetPct, 8);
  assert.equal(s.countedDays, 1);
  assert.equal(s.daysNeeded, 2);
  assert.equal(s.dayLabel, "Qualifying days");
  const half = summarizeFundedProgress({ ...base, verified_equity: "5200", qualifying_days: 3, days_needed: 0 });
  assert.equal(half.progressPct, 50);
  assert.equal(half.daysNeeded, 0);
  const balance = summarizeFundedProgress({ ...base, target_metric: "BALANCE", verified_balance: "5400" });
  assert.equal(balance.reached, true);
});

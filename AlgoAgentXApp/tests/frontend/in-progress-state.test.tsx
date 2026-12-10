import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";
import { autoDerivesInProgress, fieldTone, FundedInProgressStatePanel, sourceLabel } from "@/components/live/FundedInProgressStatePanel";
import type { FundedInProgressState } from "@/types/live-trading";

const verified: FundedInProgressState = {
  supported: true, status: "VERIFIED", synced_at: "2026-12-10T10:00:00Z", missing: [],
  values: { today_start_balance: "4811.82", today_start_equity: "4811.82", completed_trading_days: 7, completed_qualifying_days: 1, today_traded: false },
  fields: {
    today_start_balance: { value: "4811.82", status: "VERIFIED", source: "TRADELOCKER_BROKER_HISTORY", required: true, detail: "Broker balance minus net realized P&L" },
    today_start_equity: { value: "4811.82", status: "VERIFIED", source: "TRADELOCKER_BROKER_HISTORY_FLAT_AT_RESET", required: true },
    existing_high_water_balance: { value: "5012.10", status: "NOT_REQUIRED", source: "TRADELOCKER_BROKER_HISTORY", required: false },
    existing_high_water_equity: { value: null, status: "NOT_REQUIRED", source: "TRADELOCKER_BROKER_HISTORY", required: false },
    completed_trading_days: { value: 7, status: "VERIFIED", source: "TRADELOCKER_BROKER_HISTORY", required: true },
    completed_qualifying_days: { value: 1, status: "VERIFIED", source: "TRADELOCKER_BROKER_HISTORY", required: true },
  },
  rule: { timezone: "UTC", daily_reset_time: "03:30", rule_date: "2026-12-10", daily_drawdown_mode: "STATIC_INITIAL_BALANCE", max_drawdown_mode: "STATIC_INITIAL_BALANCE", daily_floor_basis: "x" },
  broker: { reconciliation: { closed_trades: 31, initial_account_size: "5000.00", net_realized_total: "-188.18", expected_balance: "4811.82", broker_balance: "4811.82", reconciled: true } },
};

test("only TradeLocker in-progress state is auto-derived", () => {
  assert.equal(autoDerivesInProgress("TRADELOCKER"), true);
  assert.equal(autoDerivesInProgress("tradelocker"), true);
  assert.equal(autoDerivesInProgress("CTRADER"), false);
  assert.equal(autoDerivesInProgress(null), false);
});

test("field tone and source labels", () => {
  assert.equal(fieldTone(verified.fields.today_start_balance), "ok");
  assert.equal(fieldTone({ value: null, status: "UNAVAILABLE", source: "", required: true }), "missing");
  assert.equal(fieldTone({ value: null, status: "UNAVAILABLE", source: "", required: false }), "muted");
  assert.equal(sourceLabel("TRADELOCKER_BROKER_HISTORY_FLAT_AT_RESET"), "TradeLocker history · flat at reset");
  assert.equal(sourceLabel("TRADELOCKER_BROKER_HISTORY"), "TradeLocker closed-trade history");
});

test("verified state renders read-only values with source and last sync, no inputs", () => {
  const html = renderToStaticMarkup(<FundedInProgressStatePanel state={verified} loading={false} error={null} onDerive={() => {}} canDerive />);
  assert.ok(html.includes("VERIFIED"));
  assert.ok(html.includes("4811.82"));
  assert.ok(html.includes("Last sync: 2026-12-10 10:00:00 UTC"));
  assert.ok(html.includes("TradeLocker history · flat at reset"));
  assert.ok(html.includes("Not required"));
  assert.ok(!html.includes("<input"));
  assert.ok(!html.includes("Deployment stays blocked"));
});

test("incomplete state lists exactly which data is missing", () => {
  const incomplete: FundedInProgressState = {
    ...verified, status: "INCOMPLETE", values: {},
    fields: { ...verified.fields, today_start_equity: { value: null, status: "UNAVAILABLE", source: "TRADELOCKER_BROKER_HISTORY", required: true, detail: "1 position(s) were open across the daily reset" } },
    missing: [{ field: "today_start_equity", reason: "1 position(s) were open across the daily reset" }],
  };
  const html = renderToStaticMarkup(<FundedInProgressStatePanel state={incomplete} loading={false} error={null} onDerive={() => {}} canDerive />);
  assert.ok(html.includes("Deployment stays blocked"));
  assert.ok(html.includes("today_start_equity"));
  assert.ok(html.includes('data-tone="missing"'));
});

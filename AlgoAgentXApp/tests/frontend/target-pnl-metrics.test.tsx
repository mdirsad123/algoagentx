import { test } from "node:test";
import assert from "node:assert/strict";
import { accountTargetMetrics, fmtPct, fmtSignedPct, targetMetrics } from "@/lib/live/target-metrics";
import { dayBoundaryText, pnlSourceText, todayPnlAvailable } from "@/lib/live/today-pnl";

test("below initial: 0% progress, negative return, profit required to target", () => {
  const m = targetMetrics(5000, 5400, 4811.82);
  assert.equal(m.progressPct, 0);
  assert.equal(fmtPct(m.progressPct), "0.0%");
  assert.equal(fmtSignedPct(m.accountReturnPct), "-3.76%");
  assert.equal(m.profitRequired!.toFixed(2), "588.18");
  assert.equal(m.reached, false);
});

test("positive progress uses (measured - initial) / (target - initial), capped at 100%", () => {
  assert.equal(targetMetrics(5000, 5400, 5200).progressPct, 50);
  assert.equal(fmtSignedPct(targetMetrics(5000, 5400, 5200).accountReturnPct), "+4.00%");
  const over = targetMetrics(5000, 5400, 5500);
  assert.equal(over.progressPct, 100);
  assert.equal(over.profitRequired, 0);
  assert.equal(over.reached, true);
});

test("account metrics use the saved target metric (EQUITY vs BALANCE)", () => {
  const base = { initial_account_size: "5000.00", verified: { balance: "5100.00", equity: "4900.00" } };
  const eq = accountTargetMetrics({ ...base, target: { required: true, evaluable: true, metric: "EQUITY", value: "5400.00" } });
  assert.equal(eq.progressPct, 0);
  assert.equal(eq.profitRequired, 500);
  const bal = accountTargetMetrics({ ...base, target: { required: true, evaluable: true, metric: "BALANCE", value: "5400.00" } });
  assert.equal(bal.progressPct, 25);
  const undefinedTarget = accountTargetMetrics({ ...base, target: { required: true, evaluable: false, metric: null, value: null } });
  assert.equal(undefinedTarget.progressPct, null);
});

test("missing broker Today PnL is unavailable, never zero", () => {
  assert.equal(todayPnlAvailable({ today_pnl: null, broker_pnl_source: "TRADELOCKER_UNAVAILABLE" }), false);
  assert.equal(todayPnlAvailable({ today_pnl: "0.00", broker_pnl_source: "TRADELOCKER_CLOSED_TRADES" }), true);
  assert.equal(todayPnlAvailable(null), false);
  assert.match(pnlSourceText("TRADELOCKER_CLOSED_TRADES"), /closed trades today/);
  assert.match(dayBoundaryText({ pnl_day_boundary: "UTC:UTC_FALLBACK_BROKER_TIMEZONE_UNKNOWN", pnl_day_start: "2026-12-10T00:00:00+00:00" }), /UTC day from 2026-12-10 00:00 UTC/);
});

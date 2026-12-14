import { test } from "node:test";
import assert from "node:assert/strict";
import { engineStatusOf, qualifyingDaysLabel, requiredDaysOf, tradingDaysLabel } from "@/lib/live/funded-qualification";

const funded = (qualification: any, extra: any = {}): any => ({ account_policy_type: "FUNDED", phase: { minimum_trading_days: 3 },
  account: { qualification }, entry_eligibility: { allowed: true, reasons: [] }, ...extra });
const verified = { status: "VERIFIED", history_verified: true, required_days: 3, mode: "MIN_PROFIT_DAY", trading_days: 4, qualifying_days: 1 };
const unverified = { status: "UNVERIFIED", history_verified: false, required_days: 3, mode: "MIN_PROFIT_DAY", trading_days: null, qualifying_days: null };

test("the required-day target always comes from the profile", () => {
  assert.equal(qualifyingDaysLabel(funded(verified)), "1 / 3 required");
  assert.equal(qualifyingDaysLabel(funded(unverified)), "3 required");
  assert.equal(qualifyingDaysLabel(funded({ ...unverified, required_days: 5 })), "5 required");
  assert.equal(requiredDaysOf(funded({ ...verified, required_days: 0 })), 0);
  assert.equal(qualifyingDaysLabel(funded(null)), "3 required"); // falls back to the frozen phase
});

test("trading days are UNVERIFIED only while history is unavailable", () => {
  assert.equal(tradingDaysLabel(funded(verified)), "4");
  assert.equal(tradingDaysLabel(funded({ ...verified, trading_days: 0 })), "0");
  assert.equal(tradingDaysLabel(funded(unverified)), "UNVERIFIED");
});

test("missing qualification shows RUNNING — NEEDS ATTENTION without stopping the engine", () => {
  assert.equal(engineStatusOf("RUNNING", funded(unverified)).label, "RUNNING — NEEDS ATTENTION");
  assert.deepEqual(engineStatusOf("RUNNING", funded(verified)), { label: "RUNNING", attention: [] });
  assert.equal(engineStatusOf("PAUSED", funded(unverified)).label, "PAUSED");
  assert.deepEqual(engineStatusOf("RUNNING", null), { label: "RUNNING", attention: [] });
});

test("blocked entries are shown separately from the engine state", () => {
  const out = engineStatusOf("RUNNING", funded(verified, { entry_eligibility: { allowed: false, reasons: ["Daily baseline pending."] } }));
  assert.equal(out.label, "RUNNING — NEEDS ATTENTION");
  assert.match(out.attention[0], /New entries are blocked: Daily baseline pending/);
});

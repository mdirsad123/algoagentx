import { test } from "node:test";
import assert from "node:assert/strict";
import { brokerFinancialsOf, fundedCreateAllowed, isReadinessCurrent, readinessKeyOf, READINESS_MAX_AGE_MS } from "@/lib/live/deployment-readiness";

const form = { broker_account_id: "acct-1", mode: "DEMO", account_policy_type: "FUNDED", strategy_id: "s", instrument: "XAUUSD",
  funded_profile_id: "p", funded_phase_number: 1, funded_attach_mode: "NEW_OR_RESET_ACCOUNT", funded_initialization_json: {},
  funded_risk_mode: "FIXED", funded_fixed_risk_pct: 0.005, funded_safety_buffer_pct: 0.05, funded_configured_max_risk_pct: 0.02 };
const now = Date.parse("2026-12-10T10:00:00Z");
const ready = (ok: boolean, at = "2026-12-10T09:59:00Z", key = readinessKeyOf(form)) => ({ key, result: { ready: ok, checked_at: at } });

test("TradeLocker equity comes from the verified snapshot, never last_test or balance", () => {
  const broker: any = { metadata_json: { last_test: { balance: "4811.82", equity: null, currency: "USD" } },
    financial: { balance: "4811.82", equity: "4811.82", currency: "USD", snapshot_at: "2026-12-10T09:59:50Z", snapshot_stale: false } };
  assert.deepEqual(brokerFinancialsOf(broker), { balance: "4811.82", equity: "4811.82", currency: "USD", synced_at: "2026-12-10T09:59:50Z", stale: false });
  const legacy: any = { metadata_json: { last_test: { balance: "4811.82", equity: "None", currency: "USD" } } };
  assert.equal(brokerFinancialsOf(legacy).equity, null);
  assert.equal(brokerFinancialsOf(legacy).stale, true);
});

test("funded create requires a current server READY verdict for this exact form", () => {
  const key = readinessKeyOf(form);
  assert.equal(fundedCreateAllowed("FUNDED", null, key, now), false);
  assert.equal(fundedCreateAllowed("FUNDED", ready(false), key, now), false);
  assert.equal(fundedCreateAllowed("FUNDED", ready(true), key, now), true);
  const changed = readinessKeyOf({ ...form, funded_profile_id: "other" });
  assert.equal(fundedCreateAllowed("FUNDED", ready(true), changed, now), false);
  const old = new Date(now - READINESS_MAX_AGE_MS - 1000).toISOString();
  assert.equal(isReadinessCurrent(ready(true, old), key, now), false);
});

test("standard deployments keep their existing (non-readiness) gate", () => {
  assert.equal(fundedCreateAllowed("STANDARD", null, readinessKeyOf(form), now), true);
});

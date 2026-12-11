import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "fs";
import path from "path";
import {
  activeProfiles, draftIssues, draftToSpec, fmtPctFraction, followerAccountChoices, followerRiskLabel, newDraft,
  preflightSignature, preflightSpec, riskIssues, selectionIssues,
} from "@/lib/live/follower-drafts";

const ROOT = path.resolve(__dirname, "..", "..");
const read = (rel: string) => fs.readFileSync(path.join(ROOT, rel), "utf8");
const SETTINGS = "app/(user)/live-trading/[deploymentId]/settings/page.tsx";

const profile = { id: "p1", name: "2 Step", challenge_type: "TWO_STEP", is_active: true, phases: [{ phase_number: 1 }, { phase_number: 2 }] } as any;
const instant = { id: "p2", name: "Instant", challenge_type: "INSTANT", is_active: true, phases: [] } as any;

test("settings page keeps editable config and drops read-only cards", () => {
  const src = read(SETTINGS);
  for (const removed of ["Clone Deployment", "Beginner Safe Mode is ON", "Auto Order Preview", "Instrument Readiness",
    "Broker Account Capital", "FundedAssignmentPanel", "Funded Account Guard", "previewLiveOrder"]) {
    assert.ok(!src.includes(removed), `still contains ${removed}`);
  }
  for (const kept of ["LiveCompatibilityCard", "Deployment Settings", "Funded Risk Settings", "saveFundedRiskPlan",
    "advanceFundedPhase", "Copy Trading", "FundedFollowersPanel", "copy_broker_account_ids", "LiveTradeTelegramControl",
    "allow_short", "auto_trade_enabled", "auto_runner_enabled"]) {
    assert.ok(src.includes(kept), `missing ${kept}`);
  }
});

test("follower panel uses the server check/apply workflow, not direct deployment creation", () => {
  const src = read("components/live/FundedFollowersPanel.tsx");
  assert.ok(src.includes("checkFundedFollower") && src.includes("applyFundedFollowers"));
  assert.ok(!src.includes("createDeployment"));
  assert.ok(src.includes("Add Follower") && src.includes("Save Followers"));
});

test("draft percent inputs become server fractions with the follower's own risk (FIXED)", () => {
  const d = { ...newDraft(), risk_mode: "FIXED" as const, broker_account_id: "b1", funded_profile_id: "p1", funded_phase_number: 2, fixed_risk: "0.35", safety_buffer: "10", max_risk: "1" };
  assert.deepEqual(draftToSpec(d), {
    broker_account_id: "b1", funded_profile_id: "p1", funded_phase_number: 2, funded_attach_mode: "NEW_OR_RESET_ACCOUNT",
    funded_risk_mode: "FIXED", funded_fixed_risk_pct: 0.0035, funded_safety_buffer_pct: 0.1, funded_configured_max_risk_pct: 0.01,
  });
  assert.equal(draftToSpec({ ...d, max_risk: "" }).funded_configured_max_risk_pct, null);
});

test("DYNAMIC is the default; fixed risk is sent and required only for FIXED; buffer/max apply in both", () => {
  const d = { ...newDraft(), broker_account_id: "b1", funded_profile_id: "p2", safety_buffer: "10", max_risk: "1" };
  assert.equal(newDraft().risk_mode, "DYNAMIC");
  const spec = draftToSpec(d);
  assert.equal(spec.funded_risk_mode, "DYNAMIC");
  assert.equal(spec.funded_fixed_risk_pct, null);
  assert.equal(spec.funded_safety_buffer_pct, 0.1);
  assert.equal(spec.funded_configured_max_risk_pct, 0.01);
  // An empty/invalid fixed % never blocks a DYNAMIC follower ...
  assert.equal(draftIssues({ ...d, fixed_risk: "" }, instant).length, 0);
  // ... but is required for FIXED.
  assert.ok(draftIssues({ ...d, risk_mode: "FIXED", fixed_risk: "" }, instant).some((i) => i.startsWith("Fixed risk")));
  // Max risk / buffer bounds hold in both modes.
  for (const mode of ["DYNAMIC", "FIXED"] as const) {
    assert.ok(riskIssues({ ...d, risk_mode: mode, max_risk: "11" }).some((i) => i.startsWith("Max risk")), mode);
    assert.ok(riskIssues({ ...d, risk_mode: mode, safety_buffer: "100" }).some((i) => i.startsWith("Safety buffer")), mode);
  }
});

test("preflight depends on selection only: risk keystrokes never change its signature or request", () => {
  const d = { ...newDraft(), broker_account_id: "b1", funded_profile_id: "p1", funded_phase_number: 1 };
  const sig = preflightSignature(d);
  for (const patch of [{ fixed_risk: "0.7" }, { safety_buffer: "12" }, { max_risk: "2" }, { fixed_risk: "abc" }]) {
    assert.equal(preflightSignature({ ...d, ...patch }), sig);
    assert.deepEqual(preflightSpec({ ...d, ...patch }), preflightSpec(d));
  }
  assert.notEqual(preflightSignature({ ...d, broker_account_id: "b2" }), sig);
  assert.notEqual(preflightSignature({ ...d, funded_attach_mode: "EXISTING_IN_PROGRESS" }), sig);
  assert.notEqual(preflightSignature({ ...d, risk_mode: "FIXED" }), sig);
  // A half-typed risk input can never produce an invalid preflight body.
  const body = JSON.parse(JSON.stringify(preflightSpec({ ...d, safety_buffer: "x", risk_mode: "FIXED", fixed_risk: "" })));
  assert.equal(body.funded_safety_buffer_pct, 0.05);
  assert.equal(body.funded_fixed_risk_pct, null);
  assert.equal(selectionIssues({ ...d, fixed_risk: "" }, profile).length, 0);
});

test("follower panel: lightweight preflight, risk-mode dropdown, fixed input only for FIXED", () => {
  const src = read("components/live/FundedFollowersPanel.tsx");
  assert.ok(src.includes("preflightSignature(draft)") && src.includes("preflightSpec(draft)"));
  assert.ok(!src.includes("JSON.stringify(draftToSpec(draft))"), "preflight must not key on risk inputs");
  assert.ok(src.includes('<option value="DYNAMIC">') && src.includes('<option value="FIXED">'));
  assert.ok(/d\.risk_mode === "FIXED" && \(\s*<label[^>]*>\s*<span[^>]*>Fixed risk %/.test(src), "fixed input must be conditional");
  assert.ok(src.includes("followerRiskLabel(o.risk_mode"));
});

test("existing follower risk display shows DYNAMIC/FIXED correctly", () => {
  assert.equal(followerRiskLabel("DYNAMIC", null), "DYNAMIC (profile tiers)");
  assert.equal(followerRiskLabel("FIXED", "0.005"), "FIXED 0.5%");
  assert.equal(followerRiskLabel(null, null), "—");
});

test("draft issues: required fields, phase, risk bounds, duplicates, already mapped", () => {
  const blank = newDraft();
  assert.ok(draftIssues(blank, null).includes("Select a broker account"));
  assert.ok(draftIssues(blank, null).includes("Select a funded profile"));
  const d = { ...newDraft(), broker_account_id: "b1", funded_profile_id: "p1", funded_phase_number: null };
  assert.ok(draftIssues(d, profile).includes("Select a phase"));
  assert.equal(draftIssues({ ...d, funded_profile_id: "p2" }, instant).length, 0);
  assert.ok(draftIssues({ ...d, risk_mode: "FIXED", funded_phase_number: 1, fixed_risk: "0" }, profile).some((i) => i.startsWith("Fixed risk")));
  assert.ok(draftIssues({ ...d, risk_mode: "FIXED", funded_phase_number: 1, fixed_risk: "11" }, profile).some((i) => i.startsWith("Fixed risk")));
  assert.ok(draftIssues({ ...d, funded_phase_number: 1, safety_buffer: "100" }, profile).some((i) => i.startsWith("Safety buffer")));
  const other = { ...d, key: "other" };
  assert.ok(draftIssues({ ...d, funded_phase_number: 1 }, profile, [d, other]).includes("Broker account selected twice"));
  assert.ok(draftIssues({ ...d, funded_phase_number: 1 }, profile, [], ["b1"]).includes("This broker account is already a follower"));
  assert.equal(draftIssues({ ...d, funded_phase_number: 1 }, profile).length, 0);
});

test("account and profile choices: connected non-source accounts, active profiles", () => {
  const accounts = [
    { id: "src", status: "CONNECTED" }, { id: "a", status: "CONNECTED" }, { id: "b", status: "DISCONNECTED" },
  ] as any;
  assert.deepEqual(followerAccountChoices(accounts, "src").map((a) => a.id), ["a"]);
  assert.deepEqual(activeProfiles([profile, { ...instant, is_active: false }]).map((p) => p.id), ["p1"]);
  assert.equal(fmtPctFraction("0.005"), "0.5%");
  assert.equal(fmtPctFraction(null), "—");
});

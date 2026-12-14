import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "fs";
import path from "path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { FundedFollowerActivity } from "@/components/live/FundedFollowerActivity";
import {
  activeProfiles, draftFromFollower, draftIssues, draftToSpec, fmtPctFraction, followerAccountChoices, followerRiskLabel, followersChanged, newDraft,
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

test("followers are saved together as account configuration, never as deployments", () => {
  const src = read("components/live/FundedFollowersPanel.tsx");
  assert.ok(src.includes("checkFundedFollower") && src.includes("saveFundedFollowers(deploymentId, enabled ? drafts.map(draftToSpec) : [])"));
  for (const gone of ["createDeployment", "applyFundedFollowers", "Attach existing deployment", "deployment_id"]) assert.ok(!src.includes(gone), gone);
  const api = read("lib/api/live-trading.ts");
  assert.ok(!api.includes("followers/apply") && !api.includes("target_deployment_ids"));
  assert.ok(src.includes("Add Follower") && src.includes("Save Followers"));
});

test("draft percent inputs become server fractions with the follower's own risk (FIXED)", () => {
  const d = { ...newDraft(), risk_mode: "FIXED" as const, broker_account_id: "b1", funded_profile_id: "p1", funded_phase_number: 2, fixed_risk: "0.35", safety_buffer: "10", max_risk: "1" };
  assert.deepEqual(draftToSpec(d), {
    broker_account_id: "b1", funded_profile_id: "p1", funded_phase_number: 2,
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
});

test("saved followers are one line until View is clicked; problems stay visible", () => {
  const src = read("components/live/FundedFollowersPanel.tsx");
  assert.ok(src.includes("const open = !follower || !!opened[d.key]") && src.includes('{open ? "Hide" : "View"}'));
  const details = src.slice(src.indexOf("{open && (<>"), src.indexOf("</>)}"));
  for (const inside of ["Account status", "Risk mode", "Safety buffer %", "Balance"]) assert.ok(details.includes(inside), inside);
  for (const outside of ["<ReadyBadge state", "Remove follower", "blockers.length > 0"]) assert.ok(!details.includes(outside), outside);
});

test("a saved follower is editable and round-trips to exactly what is stored", () => {
  const saved = { id: "f1", broker_account_id: "b1", enabled: true, funded_profile_id: "p1", phase_number: 2, risk_mode: "FIXED",
    fixed_risk_pct: "0.0035000000", safety_buffer_pct: "0.1000000000", configured_max_risk_pct: null, eligible: true, reasons: [] } as any;
  const draft = draftFromFollower(saved);
  assert.deepEqual(draftToSpec(draft), { broker_account_id: "b1", funded_profile_id: "p1", funded_phase_number: 2, funded_risk_mode: "FIXED",
    funded_fixed_risk_pct: 0.0035, funded_safety_buffer_pct: 0.1, funded_configured_max_risk_pct: null });
  assert.equal(followersChanged([draft], [saved]), false);
  assert.equal(followersChanged([{ ...draft, fixed_risk: "0.5" }], [saved]), true);
  assert.equal(followersChanged([], [saved]), true);
  assert.equal(followersChanged([draft, newDraft()], [saved]), true);
});

test("deployment page shows each follower's account, risk, lot, ids, P&L and failure reason", () => {
  const render = (props: any) => renderToStaticMarkup(createElement(FundedFollowerActivity, props));
  assert.equal(render({ followers: [], dispatches: [] }), "");
  const follower = { id: "f1", broker_account_id: "b1", enabled: true, broker_label: "X940", provider: "TRADELOCKER", mode: "DEMO", funded_profile_id: "p1",
    profile_name: "2 Step 25k", phase_number: 1, risk_mode: "FIXED", fixed_risk_pct: "0.004", eligible: true, reasons: [], account_status: "ACTIVE", currency: "USD", open_pnl: "125.5" };
  const html = render({ followers: [follower], dispatches: [
    { id: "d1", signal_id: "s", source_deployment_id: "p", broker_account_id: "b1", broker_label: "X940", provider: "TRADELOCKER", mode: "DEMO", signal_type: "BUY", symbol: "EURUSD",
      status: "SUBMITTED", attempts: 1, risk_mode: "FIXED", risk_pct: "0.004", risk_amount: "100", quantity: "0.20", order_status: "FILLED", broker_order_id: "ORD9", broker_position_id: "POS7", position_status: "OPEN", pnl: "12.5" },
    { id: "d2", signal_id: "s", source_deployment_id: "p", broker_account_id: "b2", broker_label: "X941", signal_type: "BUY", status: "REJECTED", attempts: 1, reason: "Not enough margin" },
  ] });
  for (const text of ["X940", "TRADELOCKER · DEMO", "FIXED 0.4%", "0.4% · 100.00 USD", "0.2<", "ORD9", "POS7", "OPEN", "12.50 USD", "125.50 USD", "X941", "REJECTED", "Not enough margin"]) {
    assert.ok(html.includes(text), `missing ${text}`);
  }
  assert.ok(read("app/(user)/live-trading/[deploymentId]/page.tsx").includes("<FundedFollowerActivity"));
});

test("existing follower risk display shows DYNAMIC/FIXED correctly", () => {
  assert.equal(followerRiskLabel("DYNAMIC", null), "DYNAMIC (profile tiers)");
  assert.equal(followerRiskLabel("FIXED", "0.005"), "FIXED 0.5%");
  assert.equal(followerRiskLabel(null, null), "—");
});

test("draft issues: required fields, phase, risk bounds, duplicates", () => {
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
  assert.equal(draftIssues({ ...d, funded_phase_number: 1 }, profile).length, 0);
});

test("account and profile choices: connected non-source accounts, active profiles", () => {
  const accounts = [
    { id: "src", status: "CONNECTED" }, { id: "a", status: "CONNECTED" }, { id: "b", status: "DISCONNECTED" },
  ] as any;
  assert.deepEqual(followerAccountChoices(accounts, "src").map((a) => a.id), ["a"]);
  // An account another follower row already has is not offered again; the row's own account stays selectable.
  const row = { ...newDraft(), broker_account_id: "a" };
  const blank = newDraft();
  assert.deepEqual(followerAccountChoices(accounts, "src", [row, blank], blank.key).map((a) => a.id), []);
  assert.deepEqual(followerAccountChoices(accounts, "src", [row, blank], row.key).map((a) => a.id), ["a"]);
  assert.ok(read("components/live/FundedFollowersPanel.tsx").includes("followerAccountChoices(accounts, sourceBrokerAccountId, drafts, d.key)"));
  assert.deepEqual(activeProfiles([profile, { ...instant, is_active: false }]).map((p) => p.id), ["p1"]);
  assert.equal(fmtPctFraction("0.005"), "0.5%");
  assert.equal(fmtPctFraction(null), "—");
});

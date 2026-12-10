import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";
import { FundedReadinessPanel } from "@/components/live/FundedReadinessPanel";
import { isAssignmentConflict, readinessGuardStats, readinessKeyOf, readinessStateOf, summarizeReason } from "@/lib/live/deployment-readiness";

const key = readinessKeyOf({ broker_account_id: "a", account_policy_type: "FUNDED", funded_profile_id: "p" });
const now = Date.parse("2026-12-10T10:00:00Z");
const rec = (ready: boolean, reason: string | null = null) => ({ key, result: { ready, reason, checked_at: "2026-12-10T09:59:00Z" } });
const CONFLICT = "Conflicting funded assignment: this broker account is already assigned to profile c3e620cf version 1 phase 1 (status ACTIVE); every funded deployment on one account must use the same profile, version and phase. To use a different profile, release the assignment once the account is flat and unused.";

test("readiness state is READY only for a current server READY verdict", () => {
  assert.equal(readinessStateOf(true, rec(true), key, now), "CHECKING");
  assert.equal(readinessStateOf(false, null, key, now), "NOT_CHECKED");
  assert.equal(readinessStateOf(false, rec(true), "other-key", now), "OUTDATED");
  assert.equal(readinessStateOf(false, rec(true), key, now), "READY");
  assert.equal(readinessStateOf(false, rec(false, "x"), key, now), "BLOCKED");
});

test("long server reasons are summarized to one short line; conflicts are detected", () => {
  const short = summarizeReason(CONFLICT);
  assert.ok(short.length <= 110, short);
  assert.ok(short.startsWith("Conflicting funded assignment"));
  assert.equal(summarizeReason(""), "The server did not confirm readiness.");
  assert.equal(isAssignmentConflict(CONFLICT), true);
  assert.equal(isAssignmentConflict("Funded profile is inactive"), false);
});

test("guard stats show only server-supplied shared-budget numbers", () => {
  assert.deepEqual(readinessGuardStats(null as any), []);
  const stats = readinessGuardStats({ ready: true, checked_at: "", guard: { remaining_daily_capacity: "168.25", remaining_max_capacity: null, effective_risk_amount: "23.06", effective_risk_pct: "0.0046", limiting_rule: "DAILY" } } as any);
  assert.deepEqual(stats.map((s) => s.label), ["Daily room", "Effective risk", "Limiting rule"]);
  assert.match(stats[1].value, /23\.06 \(0\.46%\)/);
});

const base = { profileLabel: "2 STEP GOAT MODEL v1 · Phase 1", accountLabel: "X940 (DEMO)", stats: [{ label: "Daily DD", value: "4.00% · STATIC" }],
  guardStats: [{ label: "Daily room", value: "168.25" }], canRecheck: true, onRecheck: () => {} };

test("blocked panel shows a one-line summary, full reason only inside details, and release only for conflicts", () => {
  const html = renderToStaticMarkup(<FundedReadinessPanel {...base} state="BLOCKED" reason={CONFLICT} onRelease={() => {}} />);
  assert.match(html, /Blocked/);
  assert.match(html, /<details/);
  assert.match(html, /Release current assignment/);
  const hint = html.match(/data-testid="readiness-hint">([^<]*)</)?.[1] || "";
  assert.ok(hint.length <= 110 && !hint.includes("release the assignment once"), hint);
  assert.doesNotMatch(html, /Daily room/);   // guard numbers only for READY
  const other = renderToStaticMarkup(<FundedReadinessPanel {...base} state="BLOCKED" reason="Funded profile is inactive" />);
  assert.doesNotMatch(other, /Release current assignment/);
});

test("ready panel shows compact stats and guard numbers without warnings", () => {
  const html = renderToStaticMarkup(<FundedReadinessPanel {...base} state="READY" checkedAt="2026-12-10T09:59:00Z" />);
  assert.match(html, /Ready/);
  assert.match(html, /Daily room/);
  assert.match(html, /shared profile and risk budget/);
  assert.doesNotMatch(html, /readiness-hint|<details/);
});

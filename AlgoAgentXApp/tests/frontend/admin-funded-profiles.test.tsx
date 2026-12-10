/**
 * Admin -> Funded Profiles: navigation, Backtests shortcut, admin API client, read-only oversight and the
 * Funded Account Settings dialog layout (node:test, source-level, no network).
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const ROOT = path.resolve(__dirname, "..", "..");
const read = (rel: string) => fs.readFileSync(path.join(ROOT, rel), "utf8");

test("admin sidebar lists Funded Profiles between Brokers and Live Trading", () => {
  const sidebar = read("components/layout/Sidebar.tsx");
  const admin = sidebar.slice(sidebar.indexOf("const adminMenuSections"));
  const brokers = admin.indexOf('"/admin/brokers"');
  const funded = admin.indexOf('"/admin/funded-profiles"');
  const live = admin.indexOf('"/admin/live-trading"');
  assert.ok(brokers > 0 && brokers < funded && funded < live, "order Brokers -> Funded Profiles -> Live Trading");
  assert.ok(admin.includes('label: "Funded Profiles"'));
  const user = sidebar.slice(sidebar.indexOf("const userMenuSections"), sidebar.indexOf("const adminMenuSections"));
  assert.ok(!user.includes("/admin/funded-profiles"), "not in user navigation");
});

test("admin page has Global Templates and User Profiles tabs backed by the admin API", () => {
  const page = read("app/(admin)/admin/funded-profiles/page.tsx");
  assert.ok(page.includes('"Global Templates"') && page.includes('"User Profiles"'));
  assert.ok(page.includes("adminFundedProfilesApi.listTemplates") && page.includes("adminFundedProfilesApi.listProfiles"));
  assert.ok(page.includes("templateOnly") && page.includes("saveProfile={saveTemplate}"));
  // Oversight is read-only: the detail view offers no edit/deactivate of a user's private profile.
  const detail = page.slice(page.indexOf("function ProfileDetailDialog"), page.indexOf("function TemplatesTab"));
  for (const forbidden of ["updateTemplate", "deactivateTemplate", "updateProfile", "deactivateProfile", "activateProfile", "assignFunded", "applyProfileVersion"]) {
    assert.ok(!detail.includes(forbidden), forbidden);
  }
  assert.ok(detail.includes("Read-only oversight"));
});

test("admin API client targets /admin/funded-profiles and forces templates", () => {
  const api = read("lib/api/funded-backtests.ts");
  assert.ok(api.includes('const ADMIN_FUNDED = "/api/v1/admin/funded-profiles"'));
  for (const route of ["/templates`", "/templates/${id}`", "/templates/${id}/activate`", "/templates/${id}/deactivate`", "/templates/${id}/versions`", "/profiles`", "/profiles/${id}`"]) {
    assert.ok(api.includes(route), route);
  }
  assert.ok(api.includes("is_template: true, expected_version: expectedVersion"));
});

test("Backtests Funded tab links to Manage Funded Profiles", () => {
  const page = read("app/(admin)/admin/backtests/page.tsx");
  assert.match(page, /tab === "funded" && \(\s*<Button[^]*?href="\/admin\/funded-profiles"[^]*?Manage Funded Profiles/);
});

test("Funded Account Settings dialog is wide, height-capped, with fixed header/footer and scrolling body", () => {
  const src = read("components/backtest-workspace/FundedBacktestWorkspace.tsx");
  const dialog = src.slice(src.indexOf("export function ProfileDialog"), src.indexOf("export default function FundedBacktestWorkspace"));
  assert.ok(dialog.includes("max-w-[880px]") && dialog.includes("max-h-[85vh]") && dialog.includes("flex-col"));
  assert.ok(dialog.includes('className="min-h-0 flex-1 space-y-7 overflow-y-auto'), "only the body scrolls");
  assert.ok(dialog.includes("shrink-0") && dialog.includes("border-t"), "fixed footer");
  assert.ok(dialog.includes("grid gap-4 sm:grid-cols-2"), "two columns from sm, single column on mobile");
  assert.ok(dialog.includes('data-testid="funded-challenge-phases"'), "full-width phases section");
  for (const field of ["Profile Name", "Provider Name", "Account Size", "Currency", "Challenge Type", "Rule Timezone", "Daily Reset Time", "Profit Target Measured On", "Description", "Saved Dynamic Risk Ladder", "Save Account", "Cancel"]) {
    assert.ok(dialog.includes(field), field);
  }
});

test("user live-trading picker separates global templates from private profiles", () => {
  const page = read("app/(user)/live-trading/new/page.tsx");
  assert.ok(page.includes('"Global templates"') && page.includes('"My private profiles"'));
  assert.ok(page.includes("Duplicate as my profile") && page.includes("!selectedFundedProfile.is_template"));
});

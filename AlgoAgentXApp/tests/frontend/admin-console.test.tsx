/**
 * Admin console simplification: retired nav entries, redirects for old URLs, and the Live Trading
 * safety-settings dialog's unsaved-change detection (node:test, no network).
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import { EDITABLE_SETTING_KEYS, hasUnsavedSettings } from "@/components/admin/live/LiveSafetySettingsPanel";
import type { PlatformTradingSettings } from "@/types/live-trading";
import { WIDE_DIALOG_CLASS } from "@/components/admin/AdminWideDialog";
import { creditRuleStats, creditRuleToForm, emptyCreditRuleForm, normalizeCreditRule, validateCreditRule } from "@/components/admin/credits/CreditRulesManager";
import type { AdminCreditRule } from "@/lib/api/admin";

const ROOT = path.resolve(__dirname, "..", "..");
const read = (rel: string) => fs.readFileSync(path.join(ROOT, rel), "utf8");
const adminNavBlock = (sidebar: string) => {
  const start = sidebar.indexOf("const adminMenuSections");
  return sidebar.slice(start, sidebar.indexOf("\n];", start));
};

const BASE = {
  paper_trading_enabled: true,
  demo_trading_enabled: false,
  live_trading_enabled: false,
  global_kill_switch: false,
  upstox_order_execution_enabled: false,
  broker_auto_sync_enabled: false,
  min_broker_sync_interval_seconds: 5,
  default_broker_sync_interval_seconds: 10,
  max_broker_sync_interval_seconds: 300,
  max_global_demo_orders_per_day: null,
  max_user_demo_orders_per_day: 20,
} as unknown as PlatformTradingSettings;

test("unsaved changes are detected for every editable setting and nothing else", () => {
  assert.equal(hasUnsavedSettings(BASE, { ...BASE }), false);
  assert.equal(hasUnsavedSettings(null, BASE), false);
  for (const key of EDITABLE_SETTING_KEYS) {
    const current = BASE[key];
    const changed = typeof current === "boolean" ? !current : current === null ? 7 : Number(current) + 1;
    assert.equal(hasUnsavedSettings(BASE, { ...BASE, [key]: changed } as PlatformTradingSettings), true, key);
  }
  // The kill switch changes only through its audited flow, never via "Save Settings".
  assert.equal(hasUnsavedSettings(BASE, { ...BASE, global_kill_switch: true }), false);
});

test("admin sidebar drops Backtest Studio, Backtest History and Live Settings only", () => {
  const sidebar = read("components/layout/Sidebar.tsx");
  const admin = adminNavBlock(sidebar);
  for (const label of ["Backtest Studio", "Backtest History", "Live Settings"]) assert.ok(!admin.includes(`"${label}"`), label);
  for (const href of ["/admin/backtests", "/admin/live-trading", "/admin/brokers", "/admin/ai-settings"]) assert.ok(admin.includes(`"${href}"`), href);
  const user = sidebar.slice(sidebar.indexOf("const userMenuSections"), sidebar.indexOf("const adminMenuSections"));
  assert.ok(user.includes('"/backtest-history"') && user.includes('"/backtest"'), "user navigation unchanged");
});

test("old admin URLs redirect instead of breaking", () => {
  assert.match(read("app/(admin)/admin/live-settings/page.tsx"), /redirect\("\/admin\/live-trading\?settings=open"\)/);
  const live = read("app/(admin)/admin/live-trading/page.tsx");
  assert.ok(live.includes("LiveSafetySettingsDialog") && live.includes('get("settings") === "open"'));
  assert.ok(!live.includes('href="/admin/live-settings"'));
  const mw = read("middleware.ts");
  assert.ok(mw.includes("pathname === '/backtest-history'") && mw.includes("url.pathname = '/admin/backtests'"));
  assert.ok(mw.includes("pathname === '/admin/live-settings'") && mw.includes("url.search = '?settings=open'"));
  assert.ok(fs.existsSync(path.join(ROOT, "app/(user)/backtest-history/page.tsx")), "user history page kept");
});

test("admin sidebar is grouped by business workflow in the agreed order", () => {
  const sidebar = read("components/layout/Sidebar.tsx");
  const block = adminNavBlock(sidebar);
  const sections = block.split(/title: "/).slice(1).map((chunk) => ({
    title: chunk.slice(0, chunk.indexOf('"')),
    labels: Array.from(chunk.matchAll(/label: "([^"]+)"/g)).map((m) => m[1]),
  }));
  assert.deepEqual(sections, [
    { title: "Overview", labels: ["Dashboard"] },
    { title: "Users & Business", labels: ["Users", "Subscriptions", "Pricing", "Coupons", "Orders", "Payments", "Credits"] },
    { title: "Trading & Market", labels: ["Market Data", "Market Master", "Strategies", "Community Strategies", "Backtests", "Brokers", "Funded Profiles", "Live Trading"] },
    { title: "AI & Knowledge", labels: ["AI Settings", "AI Control Center", "Knowledge Base", "AI Quality"] },
    { title: "Support & Operations", labels: ["Support Tickets", "Support Analytics", "Platform Operations"] },
  ]);
  const hrefs = Array.from(block.matchAll(/href: "([^"]+)"/g)).map((m) => m[1]);
  assert.equal(new Set(hrefs).size, hrefs.length, "no duplicate entries");
  for (const gone of ["Credit Rules", "Profile", "Settings"]) assert.ok(!block.includes(`label: "${gone}"`), gone);
  assert.ok(sidebar.includes('href: "/admin/profile"') && sidebar.includes('href: "/admin/settings"'), "Profile/Settings kept in the pinned footer");
  assert.match(sidebar, /<nav aria-label="Primary" className="[^"]*flex-1 overflow-y-auto/, "nav scrolls; footer stays anchored");
});

test("old Credit Rules URL redirects to Credits with the rules dialog", () => {
  assert.match(read("app/(admin)/admin/credit-rules/page.tsx"), /redirect\("\/admin\/credits\?rules=open"\)/);
  const mw = read("middleware.ts");
  assert.ok(mw.includes("pathname === '/admin/credit-rules'") && mw.includes("url.search = '?rules=open'"));
  const credits = read("app/(admin)/admin/credits/page.tsx");
  assert.ok(credits.includes("CreditRulesManager") && credits.includes('get("rules") === "open"') && credits.includes("Manage Credit Rules"));
});

test("credit rule normalisation and validation are unchanged", () => {
  const normalized = normalizeCreditRule({ ...emptyCreditRuleForm, name: "  Gold  ", market: "forex" as any, instrument_symbol: " xauusd ", timeframe: "m5", max_credits: "" as any });
  assert.equal(normalized.name, "Gold");
  assert.equal(normalized.market, "FOREX");
  assert.equal(normalized.instrument_symbol, "XAUUSD");
  assert.equal(normalized.timeframe, "M5");
  assert.equal(normalized.max_credits, null);
  assert.equal(normalizeCreditRule({ ...emptyCreditRuleForm, name: "x", market: "" as any, instrument_symbol: "", timeframe: "" }).instrument_symbol, null);
  assert.equal(validateCreditRule({ ...emptyCreditRuleForm, name: "" }), "Rule name is required");
  assert.equal(validateCreditRule({ ...emptyCreditRuleForm, name: "r", min_credits: 5, max_credits: 2 }), "Max credits must be greater than or equal to min credits");
  assert.equal(validateCreditRule({ ...emptyCreditRuleForm, name: "r", advanced_filter_multiplier: 0 }), "Advanced filter multiplier must be greater than 0");
  assert.equal(validateCreditRule({ ...emptyCreditRuleForm, name: "r" }), null);
  const rule = { id: "1", name: "R", operation_type: "BACKTEST", market: null, instrument_symbol: "XAUUSD", timeframe: null, base_credits: 2, per_1000_candles_credits: 1, min_credits: 1, max_credits: null, advanced_filter_multiplier: 1.5, is_active: false, priority: 10 } as unknown as AdminCreditRule;
  assert.deepEqual(normalizeCreditRule(creditRuleToForm(rule)).instrument_symbol, "XAUUSD");
  assert.deepEqual(creditRuleStats([rule, { ...rule, id: "2", is_active: true, instrument_symbol: null, market: "ALL" } as AdminCreditRule]), { total: 2, active: 1, backtest: 2, custom: 1 });
});

test("wide admin dialog overrides the base dialog width, height and layout", () => {
  for (const cls of ["!max-w-[1000px]", "!max-h-[90vh]", "!flex", "!p-0", "!overflow-hidden", "!w-[calc(100vw-1rem)]"]) assert.ok(WIDE_DIALOG_CLASS.includes(cls), cls);
  assert.ok(read("components/admin/live/LiveSafetySettingsDialog.tsx").includes("AdminWideDialog"));
});

test("user sidebar is grouped like the admin console, keeping feature gates", () => {
  const sidebar = read("components/layout/Sidebar.tsx");
  const block = sidebar.slice(sidebar.indexOf("const userMenuSections"), sidebar.indexOf("type NavItem"));
  const sections = block.split(/title: "/).slice(1).map((chunk) => ({
    title: chunk.slice(0, chunk.indexOf('"')),
    labels: Array.from(chunk.matchAll(/label: "([^"]+)"/g)).map((m) => m[1]),
  }));
  assert.deepEqual(sections, [
    { title: "Overview", labels: ["Dashboard"] },
    { title: "Trading", labels: ["Brokers", "Live Trading", "Alerts"] },
    { title: "Strategy & Research", labels: ["Strategies", "Backtest", "Backtest History", "Reports"] },
    { title: "Account & Billing", labels: ["Credits", "Subscription"] },
    { title: "Support", labels: ["Support Tickets", "User Guide"] },
  ]);
  const hrefs = Array.from(block.matchAll(/href: "([^"]+)"/g)).map((m) => m[1]);
  assert.equal(new Set(hrefs).size, hrefs.length, "no duplicate entries");
  for (const href of hrefs) {
    const page = path.join(ROOT, "app/(user)", href, "page.tsx");
    assert.ok(fs.existsSync(page), `route exists: ${href}`);
  }
  for (const gate of ['feature: "brokers"', 'feature: "live_trading"', 'feature: "alerts"']) assert.ok(block.includes(gate), gate);
  assert.ok(sidebar.includes('href: "/profile"') && sidebar.includes('href: "/settings"'), "Profile/Settings in the pinned footer");
});

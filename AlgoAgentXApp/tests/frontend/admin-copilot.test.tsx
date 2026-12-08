/**
 * AS-3 Admin Copilot UI tests (node:test + react-dom/server; no network, no AI calls).
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { renderToStaticMarkup } from "react-dom/server";

import { CopilotPanel } from "@/components/admin/support/CopilotPanel";
import {
  blockedReason,
  classificationChanges,
  describeCopilotError,
  mergeIntoComposer,
  summaryToText,
  usageLine,
} from "@/components/admin/support/copilot-logic";
import type { CopilotResponse, CopilotStatus } from "@/lib/api/admin-copilot";
import type { SupportTicket } from "@/lib/api/support";

const ROOT = path.resolve(__dirname, "..", "..");

const status = (overrides: Partial<CopilotStatus> = {}): CopilotStatus => ({
  enabled: true,
  deployment_enabled: true,
  configured: true,
  problems: [],
  permissions: { use_copilot: true, configure: false, view_usage: false, manage_knowledge: false, publish_knowledge: false, view_analytics: false, view_performance: false, review_ai_quality: false },
  operations: {
    ticket_summary: { enabled: true, label: "Ticket summary" },
    issue_analysis: { enabled: true, label: "Issue analysis" },
    reply_generation: { enabled: true, label: "Reply draft" },
    next_steps: { enabled: true, label: "Next steps" },
    ticket_classification: { enabled: true, label: "Classification" },
    sentiment_analysis: { enabled: true, label: "Sentiment & urgency" },
    translation: { enabled: true, label: "Translation" },
  },
  primary_provider: "anthropic",
  primary_label: "Anthropic Claude",
  primary_model: "claude-test",
  fallback_provider: null,
  languages: ["English", "Hindi"],
  limits: { daily_per_admin: 100, used_today_by_me: 3, remaining_today_for_me: 97, daily_global: 500, used_today_global: 10, daily_per_ticket: 30 },
  advisory: "advisory",
  ...overrides,
});

const ticket: SupportTicket = {
  id: "11111111-1111-1111-1111-111111111111",
  user_id: "u1",
  subject: "Cannot sign in",
  category: "technical",
  priority: "medium",
  status: "open",
  message: "I cannot sign in",
  created_at: "2026-12-06T10:00:00Z",
  updated_at: "2026-12-06T10:00:00Z",
  messages: [{ id: "m1", ticket_id: "t", sender_role: "user", message: "I cannot sign in", created_at: "2026-12-06T10:00:00Z" }],
};

const usage = {
  provider: "anthropic", provider_label: "Anthropic Claude", model: "claude-test", fallback_used: false, primary_provider: "anthropic", primary_error: null,
  input_tokens: 100, output_tokens: 50, total_tokens: 150, usage_reported: true, latency_ms: 1200, estimated_cost_usd: 0.0012, cost_status: "estimated" as const,
};

const response = <T,>(operation: CopilotResponse["operation"], result: T, extra: Partial<CopilotResponse> = {}): CopilotResponse<T> => ({
  operation,
  ticket_id: ticket.id,
  result,
  sources: [{ label: "S1", id: "faq-login", title: "Signing in", url: "/help/login", cited: true }],
  context: { messages_total: 1, messages_included: 1, internal_notes_included: 0, attachments_with_text: 0, redactions: [], documentation_found: true },
  warnings: [],
  usage,
  prompt_version: "v1",
  generated_at: "2026-12-06T10:05:00Z",
  advisory: "advisory",
  sent_to_customer: false,
  ticket_changed: false,
  ...extra,
});

const noop = () => undefined;
const render = (props: Partial<Parameters<typeof CopilotPanel>[0]> = {}) =>
  renderToStaticMarkup(
    <CopilotPanel ticket={ticket} status={status()} replyDraft="" onInsertReply={noop} onInsertNote={noop} onApplyClassification={noop} {...props} />,
  );

// ------------------------------------------------------------------ rendering & states

test("panel renders all seven Copilot actions without running AI", () => {
  const html = render();
  for (const label of ["Summary", "Analyze", "Reply", "Next steps", "Classify", "Sentiment", "Translate"]) assert.ok(html.includes(label), label);
  assert.ok(html.includes("AI runs only when you click"));
  assert.ok(html.includes("97 of 100 requests left today"));
});

test("disabled, unconfigured, forbidden and quota states block the run button", () => {
  const cases: Array<[Partial<CopilotStatus>, string]> = [
    [{ enabled: false }, "turned off"],
    [{ configured: false, problems: ["ANTHROPIC_API_KEY is not configured on the server."] }, "ANTHROPIC_API_KEY"],
    [{ permissions: { use_copilot: false, configure: false, view_usage: false, manage_knowledge: false, publish_knowledge: false, view_analytics: false, view_performance: false, review_ai_quality: false } }, "do not have access"],
    [{ limits: { ...status().limits, remaining_today_for_me: 0 } }, "daily Copilot allowance"],
  ];
  for (const [override, text] of cases) {
    const html = render({ status: status(override) });
    assert.ok(html.includes('data-testid="copilot-blocked"'), text);
    assert.ok(html.includes(text), text);
    assert.ok(!html.includes("Run summary"), text);
  }
});

test("loading state shows progress and disables the button", () => {
  const html = render({ initialState: { action: "summary", running: { summary: true } } });
  assert.ok(html.includes("Working…"));
  assert.ok(/<button[^>]*disabled=""[^>]*>[\s\S]*?Working…/.test(html));
  assert.ok(html.includes("Reading the ticket and approved documentation"));
});

test("error states render with retry only when retryable", () => {
  const timeout = describeCopilotError({ response: { status: 504, data: { detail: { code: "AI_PROVIDER_TIMEOUT", message: "The AI provider timed out." } } } });
  let html = render({ initialState: { action: "summary", errors: { summary: timeout } } });
  assert.ok(html.includes('data-testid="copilot-error"') && html.includes("Provider timed out") && html.includes("Retry"));
  const quota = describeCopilotError({ response: { status: 429, data: { detail: { code: "AI_ADMIN_DAILY_LIMIT", message: "You have reached your daily AI Copilot limit." } } } });
  html = render({ initialState: { action: "summary", errors: { summary: quota } } });
  assert.ok(html.includes("Your daily limit is reached") && !html.includes(">Retry<") && !/Retry<\/button>/.test(html));
});

test("success state shows structured analysis with facts vs hypotheses, sources and usage", () => {
  const html = render({
    initialState: {
      action: "analyze",
      results: {
        analyze: response("issue_analysis", {
          problem: "Login fails", facts: [{ statement: "Password changed", source: "customer" }],
          hypotheses: [{ cause: "Cached session", confidence: "medium", evidence: ["after change"], how_to_verify: "private window" }],
          missing_information: ["Exact error"], admin_checks: [], troubleshooting_steps: ["Reset"], recommended_solution: "Reset password", next_action: "Ask", citations: ["S1"],
        }, { warnings: ["No approved documentation matched this ticket."] }),
      },
    },
  });
  assert.ok(html.includes("Confirmed facts") && html.includes("Possible causes (hypotheses)"));
  assert.ok(html.includes("medium") && html.includes("Missing information"));
  assert.ok(html.includes('href="/help/login"') && html.includes("Signing in"));
  assert.ok(html.includes("Anthropic Claude · claude-test · 150 tokens"));
  assert.ok(html.includes('data-testid="copilot-warnings"'));
  assert.ok(html.includes("Generate again"));
});

test("reply draft is shown in an editable textarea and is never sent by the panel", () => {
  const html = render({
    initialState: {
      action: "reply-draft",
      results: { "reply-draft": response("reply_generation", { reply: "Hi Alice,\n\nPlease reset your password.", language: "English", citations: [], asks_for_information: false, notes_for_agent: "check plan" }) },
    },
  });
  assert.ok(/<textarea[^>]*data-testid="copilot-draft"[^>]*>Hi Alice,\n\nPlease reset your password.<\/textarea>/.test(html));
  assert.ok(!/<textarea[^>]*data-testid="copilot-draft"[^>]*readonly/i.test(html));
  assert.ok(html.includes("Insert into reply") && html.includes("Copy") && html.includes("Generate again"));
  assert.ok(html.includes("Note for you (not part of the reply)"));
  assert.ok(html.includes("Not sent."));
  assert.ok(!/<button[^>]*>(?:(?!<\/button>)[\s\S])*Send reply/.test(html), "the panel has no send button");
});

test("classification shows suggestions with reasons and requires an explicit apply", () => {
  const html = render({
    initialState: {
      action: "classify",
      results: { classify: response("ticket_classification", {
        category: { value: "billing", reason: "mentions invoice" }, priority: { value: "high", reason: "payment blocked" },
        classification: { value: "billing", reason: "r" }, escalation: { required: true, reason: "payment" }, recommended_team: { value: "billing_team", reason: "r" },
      }) },
    },
  });
  assert.ok(html.includes("Technical") && html.includes("→ Billing") && html.includes("mentions invoice"));
  assert.ok(html.includes("Review &amp; apply…") && html.includes("recommended"));
});

test("sentiment is labelled as advisory", () => {
  const html = render({
    initialState: { action: "sentiment", results: { sentiment: response("sentiment_analysis", { sentiment: "frustrated", urgency: "high", signals: [{ type: "repeated_issue", evidence: "third time", confidence: "high" }], summary: "s" }) } },
  });
  assert.ok(html.includes("frustrated") && html.includes("third time") && html.includes("Not a judgement about the customer"));
});

test("responsive layout: docked panel on 2xl, sheet trigger below", () => {
  const workspace = fs.readFileSync(path.join(ROOT, "components/admin/support/TicketWorkspace.tsx"), "utf8");
  assert.ok(workspace.includes('aria-label="Open AI Copilot"') && /2xl:hidden/.test(workspace));
  assert.ok(workspace.includes('className="hidden w-[340px] shrink-0 flex-col gap-2 2xl:flex"'));
  assert.ok(render().includes("sm:grid-cols-7"));
});

// ------------------------------------------------------------------ the existing Send reply stays the only send path

test("Copilot code never sends replies or updates tickets itself", () => {
  const panel = fs.readFileSync(path.join(ROOT, "components/admin/support/CopilotPanel.tsx"), "utf8");
  const logic = fs.readFileSync(path.join(ROOT, "components/admin/support/copilot-logic.ts"), "utf8");
  const api = fs.readFileSync(path.join(ROOT, "lib/api/admin-copilot.ts"), "utf8");
  const code = (source: string) => source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
  for (const source of [panel, logic, api]) {
    assert.ok(!/adminReply|adminUpdate|adminAssign|adminAddNote|\/messages/.test(code(source)));
  }
  const workspace = fs.readFileSync(path.join(ROOT, "components/admin/support/TicketWorkspace.tsx"), "utf8");
  assert.equal((workspace.match(/supportApi\.adminReply\(/g) || []).length, 1, "exactly one reply submission path");
  assert.ok(/const sendReply = async[\s\S]*supportApi\.adminReply\(/.test(workspace));
  // Copilot hand-offs only fill composers or open the confirm dialog.
  const handoff = workspace.slice(workspace.indexOf("const insertReplyFromCopilot"), workspace.indexOf("const onConfirm"));
  assert.ok(!/adminReply|adminAddNote|adminUpdate|sendReply|addNote\(/.test(handoff));
  assert.ok(handoff.includes('setConfirm({ kind: "classify", changes })'));
});

// ------------------------------------------------------------------ logic

test("draft insertion replaces or appends", () => {
  assert.equal(mergeIntoComposer("old text", "  New draft  "), "New draft");
  assert.equal(mergeIntoComposer("Hello", "World", "append"), "Hello\n\nWorld");
  assert.equal(mergeIntoComposer("   ", "Only", "append"), "Only");
});

test("classification changes include only differing, applicable fields", () => {
  const result = {
    category: { value: "billing", reason: "" }, priority: { value: "medium", reason: "" },
    classification: { value: "billing", reason: "" }, escalation: { required: false, reason: "" }, recommended_team: null,
  };
  assert.deepEqual(classificationChanges({ category: "technical", priority: "medium" }, result), { category: "billing" });
  assert.deepEqual(classificationChanges({ category: "billing", priority: "medium" }, result), {});
  assert.deepEqual(classificationChanges({ category: "x", priority: "y" }, null), {});
});

test("error codes map to UI states", () => {
  const kind = (code: string, httpStatus = 503) => describeCopilotError({ response: { status: httpStatus, data: { detail: { code, message: "m" } } } });
  assert.equal(kind("AI_DISABLED").kind, "disabled");
  assert.equal(kind("AI_PROVIDER_NOT_CONFIGURED").kind, "not_configured");
  assert.equal(kind("AI_GLOBAL_LIMIT", 429).kind, "quota");
  assert.equal(kind("AI_REQUEST_IN_PROGRESS", 409).kind, "in_progress");
  assert.equal(kind("AI_PROVIDER_TIMEOUT", 504).kind, "timeout");
  assert.equal(kind("AI_PROVIDER_UNAVAILABLE").retryable, true);
  assert.equal(kind("AI_INVALID_RESPONSE", 502).kind, "invalid");
  assert.equal(describeCopilotError({ code: "ECONNABORTED", message: "timeout of 120000ms exceeded" }).kind, "timeout");
  assert.equal(describeCopilotError({ response: { status: 403, data: { detail: "Admin access required" } } }).kind, "forbidden");
});

test("blocked reason mirrors server checks", () => {
  assert.equal(blockedReason(status(), "ticket_summary"), null);
  assert.match(String(blockedReason(null, "ticket_summary")), /Loading/);
  const off = status();
  off.operations.translation.enabled = false;
  assert.match(String(blockedReason(off, "translation")), /turned off/);
});

test("usage line and summary text", () => {
  assert.equal(usageLine(usage), "Anthropic Claude · claude-test · 150 tokens · ~$0.0012 est. · 1.2s");
  assert.match(usageLine({ ...usage, usage_reported: false, estimated_cost_usd: null, fallback_used: true }), /tokens not reported.*fallback/);
  const text = summaryToText({ summary: "S", original_problem: "P", key_history: ["a"], attempted_steps: [], unresolved_issue: "", missing_information: ["m"], status_note: "" });
  assert.ok(text.includes("Summary: S") && text.includes("- a") && text.includes("Still needed from customer:\n- m"));
});

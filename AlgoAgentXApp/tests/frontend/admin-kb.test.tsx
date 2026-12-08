/**
 * AS-4 UI tests: safe markdown preview, knowledge-base editor permissions, upload validation,
 * Copilot feedback widget and draft-outcome helpers (node:test + react-dom/server, no network).
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { renderToStaticMarkup } from "react-dom/server";

import { ArticleEditor } from "@/components/admin/kb/ArticleEditor";
import { aiVisibility, articleActions, articleListParams, draftWasEdited, formatMinutes, parseTags, validateUpload } from "@/components/admin/kb/kb-logic";
import { isSafeHref, parseInline, parseMarkdown } from "@/components/admin/kb/markdown";
import { SafeMarkdown } from "@/components/admin/kb/SafeMarkdown";
import { CopilotFeedback, CopilotPanel } from "@/components/admin/support/CopilotPanel";
import type { CopilotResponse, CopilotStatus } from "@/lib/api/admin-copilot";
import type { KBArticle, KBCategory, KBPermissions } from "@/lib/api/admin-kb";
import type { SupportTicket } from "@/lib/api/support";

const ROOT = path.resolve(__dirname, "..", "..");
const noop = () => undefined;

// ------------------------------------------------------------------ markdown safety

test("markdown preview never renders raw HTML or unsafe links", () => {
  const html = renderToStaticMarkup(
    <SafeMarkdown source={'## Steps\n<script>alert(1)</script>\n\n[click](javascript:alert(1)) [ok](/settings) [ext](https://evil.test)\n\n<img src=x onerror=alert(1)>'} />,
  );
  assert.ok(!html.includes("<script"));
  assert.ok(!html.includes("<img"));
  assert.ok(html.includes("&lt;script&gt;"));
  assert.ok(!html.includes('href="javascript'));
  assert.ok(!html.includes('href="https://evil.test"'));
  assert.ok(html.includes('href="/settings"'));
  assert.ok(html.includes("<h2"));
});

test("markdown parser handles headings, lists, code and inline marks", () => {
  const blocks = parseMarkdown("# Title\n\n## Install\n- one\n- two\n\n1. first\n2. second\n\n```\ncode <b>\n```\nSome **bold** and `code` and _soft_ text.");
  assert.deepEqual(blocks.map((b) => b.type), ["heading", "heading", "list", "list", "code", "paragraph"]);
  assert.equal((blocks[2] as any).items.length, 2);
  assert.equal((blocks[3] as any).ordered, true);
  assert.deepEqual(parseInline("a **b** `c` _d_").map((p) => p.type), ["text", "bold", "text", "code", "text", "italic"]);
  assert.deepEqual(parseInline("snake_case_word").map((p) => p.type), ["text"]);
  assert.equal(isSafeHref("//evil.test/x"), false);
  assert.equal(isSafeHref("/docs/a#b"), true);
  assert.equal(isSafeHref("#section"), true);
});

// ------------------------------------------------------------------ editor & permissions

const categories: KBCategory[] = [
  { key: "broker_integration", label: "Broker Integration", published: 1, draft: 0, archived: 0 },
  { key: "alerts", label: "Alerts", published: 0, draft: 1, archived: 0 },
];
const perms = (overrides: Partial<KBPermissions> = {}): KBPermissions => ({
  use_copilot: true, configure: false, view_usage: false, manage_knowledge: true, publish_knowledge: false, view_analytics: false,
  view_performance: false, review_ai_quality: false, ...overrides,
});
const article = (overrides: Partial<KBArticle> = {}): KBArticle => ({
  id: "a1", slug: "mt5", kb_id: "kb-mt5", title: "Connecting MT5", summary: "How to", body: "## Install\nRun the installer.", category: "broker_integration",
  category_label: "Broker Integration", tags: ["mt5"], status: "draft", verification_status: "unverified", owner_id: null, owner_name: null, current_version: 2,
  published_version: null, has_unpublished_changes: false, used_by_ai: false, source_type: "manual", source_meta: null, created_at: null, updated_at: null,
  published_at: null, archived_at: null, verified_at: null, updated_by_name: null, ...overrides,
});
const editor = (a: KBArticle | null, p: KBPermissions) =>
  renderToStaticMarkup(<ArticleEditor article={a} categories={categories} permissions={p} onSaved={noop} onClose={noop} />);

test("editors can save drafts but only publishers see publish controls", () => {
  const asEditor = editor(article(), perms());
  assert.ok(asEditor.includes("Save new version"));
  assert.ok(!asEditor.includes("Publish v2"));
  assert.ok(asEditor.includes("Publishing needs"));
  const asPublisher = editor(article(), perms({ publish_knowledge: true }));
  assert.ok(asPublisher.includes("Publish v2"));
  assert.ok(asPublisher.includes("Draft: not used by AI until published."));
  assert.ok(asPublisher.includes('data-testid="kb-preview"'));
});

test("uploaded documents need review confirmation before publishing", () => {
  const html = editor(article({ source_type: "upload", verification_status: "needs_review", source_meta: { filename: "guide.pdf" } }), perms({ publish_knowledge: true }));
  assert.ok(html.includes("I reviewed this uploaded document"));
  assert.ok(html.includes("Uploaded: guide.pdf"));
  assert.match(html, /<button[^>]*disabled=""[^>]*>.*?Publish v2/);
});

test("article actions and AI visibility follow status and permissions", () => {
  const published = article({ status: "published", published_version: 1, current_version: 2, has_unpublished_changes: true });
  const actions = articleActions(published, perms({ publish_knowledge: true }));
  assert.equal(actions.publish, true);
  assert.equal(actions.unpublish, true);
  assert.match(aiVisibility(published), /published version 1.*version 2/);
  const archived = articleActions(article({ status: "archived" }), perms({ publish_knowledge: true }));
  assert.deepEqual([archived.edit, archived.publish, archived.restore], [false, false, true]);
  const viewer = articleActions(article(), perms({ manage_knowledge: false }));
  assert.equal(viewer.edit, false);
  assert.equal(editor(article(), perms({ manage_knowledge: false })).includes("Save new version"), false);
});

test("helpers: tags, upload validation, durations, draft edits", () => {
  assert.deepEqual(parseTags(" MT5, bridge ,mt5,, "), ["mt5", "bridge"]);
  assert.equal(validateUpload({ name: "a.exe", size: 10 }, 1000, [".pdf", ".docx", ".txt", ".md"]), "Only .pdf, .docx, .txt, .md files can be uploaded.");
  assert.match(validateUpload({ name: "a.pdf", size: 5000 }, 1000, [".pdf"]) || "", /larger than/);
  assert.equal(validateUpload({ name: "Guide.PDF", size: 500 }, 1000, [".pdf"]), null);
  assert.equal(formatMinutes(null), "—");
  assert.equal(formatMinutes(30), "30 min");
  assert.equal(formatMinutes(90), "1.5 h");
  assert.equal(formatMinutes(60 * 72), "3.0 d");
  assert.equal(draftWasEdited("Hello  there", "Hello there"), false);
  assert.equal(draftWasEdited("Hello there", "Hello there, thanks"), true);
});

// ------------------------------------------------------------------ Copilot feedback

const status: CopilotStatus = {
  enabled: true, deployment_enabled: true, configured: true, problems: [],
  permissions: { use_copilot: true, configure: false, view_usage: false, manage_knowledge: false, publish_knowledge: false, view_analytics: false, view_performance: false, review_ai_quality: false },
  operations: {
    ticket_summary: { enabled: true, label: "Ticket summary" }, issue_analysis: { enabled: true, label: "Issue analysis" }, reply_generation: { enabled: true, label: "Reply draft" },
    next_steps: { enabled: true, label: "Next steps" }, ticket_classification: { enabled: true, label: "Classification" }, sentiment_analysis: { enabled: true, label: "Sentiment" },
    translation: { enabled: true, label: "Translation" },
  },
  primary_provider: "openai", primary_label: "OpenAI", primary_model: "gpt-test", fallback_provider: null, languages: ["English"],
  limits: { daily_per_admin: 100, used_today_by_me: 0, remaining_today_for_me: 100, daily_global: 500, used_today_global: 0, daily_per_ticket: 30 },
  advisory: "advisory",
};
const ticket: SupportTicket = {
  id: "t1", user_id: "u1", subject: "MT5", category: "broker", priority: "medium", status: "open", message: "help", created_at: "2026-12-06T10:00:00Z",
  updated_at: "2026-12-06T10:00:00Z", messages: [],
};
const replyResponse = (extra: Partial<CopilotResponse> = {}): CopilotResponse => ({
  operation: "reply_generation", ticket_id: "t1", result: { reply: "Hi there", language: "English", citations: [], asks_for_information: false, notes_for_agent: "" },
  sources: [{ label: "S1", id: "kb-mt5#overview", title: "Connecting MT5: Overview", url: "", cited: true }],
  context: { messages_total: 1, messages_included: 1, internal_notes_included: 0, attachments_with_text: 0, redactions: [], documentation_found: true },
  warnings: [], prompt_version: "v", generated_at: "2026-12-06T10:00:00Z", advisory: "a", sent_to_customer: false, ticket_changed: false,
  usage: { provider: "openai", provider_label: "OpenAI", model: "gpt-test", fallback_used: false, primary_provider: "openai", primary_error: null, input_tokens: 1, output_tokens: 1,
    total_tokens: 2, usage_reported: true, latency_ms: 10, estimated_cost_usd: null, cost_status: "no_pricing" },
  ...extra,
});

test("Copilot results with a usage id offer all six feedback options", () => {
  const html = renderToStaticMarkup(
    <CopilotPanel ticket={ticket} status={status} replyDraft="" onInsertReply={noop} onInsertNote={noop} onApplyClassification={noop}
      initialState={{ action: "reply-draft", results: { "reply-draft": replyResponse({ usage_id: "u-1" }) } }} />,
  );
  assert.ok(html.includes('data-testid="copilot-feedback"'));
  for (const label of ["Helpful", "Partially helpful", "Not helpful", "Incorrect information", "Missing documentation", "Outdated documentation"]) assert.ok(html.includes(label), label);
  assert.ok(html.includes("Discard"));
  const noUsage = renderToStaticMarkup(
    <CopilotPanel ticket={ticket} status={status} replyDraft="" onInsertReply={noop} onInsertNote={noop} onApplyClassification={noop}
      initialState={{ action: "reply-draft", results: { "reply-draft": replyResponse() } }} />,
  );
  assert.ok(!noUsage.includes('data-testid="copilot-feedback"'));
  const rated = renderToStaticMarkup(<CopilotFeedback usageId="u-1" sources={[]} initialRating="missing_documentation" />);
  assert.ok(rated.includes("Feedback: Missing documentation"));
});

test("feedback and outcome code never sends replies or edits tickets", () => {
  const strip = (src: string) => src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/.*$/gm, "");
  const kbApi = strip(fs.readFileSync(path.join(ROOT, "lib/api/admin-kb.ts"), "utf8"));
  assert.ok(!/adminReply|support-tickets\/\$\{[^}]+\}\/(messages|reply)/.test(kbApi));
  const panel = strip(fs.readFileSync(path.join(ROOT, "components/admin/support/CopilotPanel.tsx"), "utf8"));
  assert.ok(!/supportApi\.(adminReply|adminUpdate|adminAssign)/.test(panel));
  for (const page of ["knowledge-base", "support-analytics", "ai-quality"]) {
    const src = fs.readFileSync(path.join(ROOT, `app/(admin)/admin/${page}/page.tsx`), "utf8");
    assert.ok(!src.includes("dangerouslySetInnerHTML"), page);
    assert.ok(!/api[_-]?key|secret/i.test(src.replace(/secrets? (stay|are)/gi, "")), page);
  }
});

// ------------------------------------------------------------------ article list filters

test("'All statuses' / 'Any verification' are omitted from the article list request", () => {
  // The page's defaults: every filter is "" (All statuses, Any verification, All categories).
  assert.deepEqual(articleListParams({ q: "", status: "", category: "", verification: "", page: 1, page_size: 25 }), { page: 1, page_size: 25 });
  assert.deepEqual(articleListParams({ q: "  ", status: undefined, verification: null as unknown as string, page: 2 }), { page: 2 });
  for (const status of ["draft", "published", "archived"]) {
    assert.deepEqual(articleListParams({ status, verification: "", page: 1 }), { status, page: 1 });
  }
  for (const verification of ["unverified", "verified", "needs_review"]) {
    assert.deepEqual(articleListParams({ status: "", verification, page: 1 }), { verification, page: 1 });
  }
  assert.deepEqual(articleListParams({ q: "refund", status: "published", verification: "verified", category: "billing" }),
    { q: "refund", status: "published", verification: "verified", category: "billing" });
});

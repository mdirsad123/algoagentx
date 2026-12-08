/**
 * Pure helpers for the Admin Support Copilot panel (no React, no network) so they can be unit-tested.
 * Nothing here sends a reply or changes a ticket: it only shapes data for the admin to review.
 */
import type {
  AnalysisResult,
  ClassificationResult,
  CopilotOperation,
  CopilotStatus,
  CopilotUsage,
  NextStepsResult,
  SummaryResult,
} from "@/lib/api/admin-copilot";

export type CopilotErrorKind = "disabled" | "not_configured" | "forbidden" | "quota" | "in_progress" | "timeout" | "unavailable" | "invalid" | "input" | "error";

export interface CopilotErrorView {
  kind: CopilotErrorKind;
  code: string;
  title: string;
  message: string;
  retryable: boolean;
}

const KINDS: Record<string, { kind: CopilotErrorKind; title: string; retryable: boolean }> = {
  AI_DISABLED: { kind: "disabled", title: "AI Copilot is turned off", retryable: false },
  AI_OPERATION_DISABLED: { kind: "disabled", title: "This action is turned off", retryable: false },
  AI_PROVIDER_NOT_CONFIGURED: { kind: "not_configured", title: "No AI provider configured", retryable: false },
  AI_PROVIDER_AUTH: { kind: "not_configured", title: "Provider credentials rejected", retryable: false },
  COPILOT_FORBIDDEN: { kind: "forbidden", title: "No Copilot access", retryable: false },
  AI_GLOBAL_LIMIT: { kind: "quota", title: "Team daily limit reached", retryable: false },
  AI_ADMIN_DAILY_LIMIT: { kind: "quota", title: "Your daily limit is reached", retryable: false },
  AI_TICKET_LIMIT: { kind: "quota", title: "Ticket limit reached", retryable: false },
  AI_OPERATION_LIMIT: { kind: "quota", title: "Action limit reached", retryable: false },
  AI_RATE_LIMITED: { kind: "quota", title: "Too many requests", retryable: true },
  AI_REQUEST_IN_PROGRESS: { kind: "in_progress", title: "Already running", retryable: false },
  AI_REQUEST_DUPLICATE: { kind: "in_progress", title: "Already submitted", retryable: false },
  AI_BUSY: { kind: "unavailable", title: "AI service busy", retryable: true },
  AI_PROVIDER_TIMEOUT: { kind: "timeout", title: "Provider timed out", retryable: true },
  AI_PROVIDER_RATE_LIMITED: { kind: "unavailable", title: "Provider rate-limited", retryable: true },
  AI_PROVIDER_UNAVAILABLE: { kind: "unavailable", title: "AI providers unavailable", retryable: true },
  AI_PROVIDER_ERROR: { kind: "unavailable", title: "Provider error", retryable: true },
  AI_INVALID_RESPONSE: { kind: "invalid", title: "Unusable AI response", retryable: true },
  AI_INPUT_TOO_LARGE: { kind: "input", title: "Ticket too long", retryable: false },
  AI_LANGUAGE_UNSUPPORTED: { kind: "input", title: "Unsupported language", retryable: false },
  AI_EMPTY_TEXT: { kind: "input", title: "Nothing to translate", retryable: false },
  MESSAGE_NOT_FOUND: { kind: "input", title: "Message not found", retryable: false },
  TICKET_NOT_FOUND: { kind: "input", title: "Ticket not found", retryable: false },
};

/** Map an API/axios error to a UI state. Accepts parsed `{code,message,status}` or a raw axios error. */
export function describeCopilotError(err: any): CopilotErrorView {
  const detail = err?.response?.data?.detail;
  const code: string = (detail && typeof detail === "object" ? detail.code : undefined) || err?.code || "";
  const message: string =
    (detail && typeof detail === "object" && typeof detail.message === "string" && detail.message) ||
    (typeof detail === "string" && detail) ||
    (typeof err?.message === "string" && err.message) ||
    "Something went wrong.";
  const known = KINDS[code];
  if (known) return { ...known, code, message };
  const status = Number(err?.response?.status || err?.status || 0);
  if (code === "ECONNABORTED" || /timeout/i.test(message)) return { kind: "timeout", code: code || "TIMEOUT", title: "Request timed out", message, retryable: true };
  if (status === 403) return { kind: "forbidden", code: code || "FORBIDDEN", title: "Not allowed", message, retryable: false };
  if (status === 429) return { kind: "quota", code: code || "LIMIT", title: "Limit reached", message, retryable: false };
  return { kind: "error", code: code || "ERROR", title: "Copilot request failed", message, retryable: true };
}

/** Why an action cannot run right now (null = it can run). Mirrors the server checks for clear UI states. */
export function blockedReason(status: CopilotStatus | null, operation: CopilotOperation): string | null {
  if (!status) return "Loading Copilot status…";
  if (!status.permissions.use_copilot) return "You do not have access to the AI Copilot.";
  if (!status.deployment_enabled || !status.enabled) return "The AI Copilot is turned off.";
  if (!status.configured) return status.problems[0] || "No AI provider is configured.";
  if (!status.operations[operation]?.enabled) return `${status.operations[operation]?.label || "This action"} is turned off in AI settings.`;
  if (status.limits.remaining_today_for_me <= 0) return "You have used your daily Copilot allowance.";
  return null;
}

/** Text placed in the reply composer. Replace by default; append keeps what the admin already wrote. */
export function mergeIntoComposer(current: string, insert: string, mode: "replace" | "append" = "replace"): string {
  const text = insert.trim();
  if (mode === "replace" || !current.trim()) return text;
  return `${current.replace(/\s+$/, "")}\n\n${text}`;
}

/** Only fields the admin can actually apply, and only when they differ from the ticket. */
export function classificationChanges(ticket: { category: string; priority: string }, result: ClassificationResult | null): { category?: string; priority?: string } {
  if (!result) return {};
  const changes: { category?: string; priority?: string } = {};
  if (result.category?.value && result.category.value !== ticket.category) changes.category = result.category.value;
  if (result.priority?.value && result.priority.value !== ticket.priority) changes.priority = result.priority.value;
  return changes;
}

const bullets = (items: string[] | undefined) => (items || []).filter(Boolean).map((item) => `- ${item}`).join("\n");

export function summaryToText(result: SummaryResult): string {
  return [
    `Summary: ${result.summary}`,
    `Original problem: ${result.original_problem}`,
    result.key_history?.length ? `History:\n${bullets(result.key_history)}` : "",
    result.attempted_steps?.length ? `Already tried:\n${bullets(result.attempted_steps)}` : "",
    result.unresolved_issue ? `Unresolved: ${result.unresolved_issue}` : "",
    result.missing_information?.length ? `Still needed from customer:\n${bullets(result.missing_information)}` : "",
    result.status_note ? `Status: ${result.status_note}` : "",
  ]
    .filter(Boolean)
    .join("\n\n");
}

export function analysisToText(result: AnalysisResult): string {
  return [
    `Problem: ${result.problem}`,
    result.facts?.length ? `Confirmed facts:\n${bullets(result.facts.map((f) => `${f.statement} (${f.source})`))}` : "",
    result.hypotheses?.length ? `Hypotheses (unconfirmed):\n${bullets(result.hypotheses.map((h) => `${h.cause} [${h.confidence} confidence]${h.how_to_verify ? ` - verify: ${h.how_to_verify}` : ""}`))}` : "",
    result.missing_information?.length ? `Missing information:\n${bullets(result.missing_information)}` : "",
    result.troubleshooting_steps?.length ? `Troubleshooting:\n${bullets(result.troubleshooting_steps)}` : "",
    result.recommended_solution ? `Recommended: ${result.recommended_solution}` : "",
    result.next_action ? `Next: ${result.next_action}` : "",
  ]
    .filter(Boolean)
    .join("\n\n");
}

export function nextStepsToText(result: NextStepsResult): string {
  return result.steps.map((s, i) => `${i + 1}. [${s.priority}] ${s.action}${s.reason ? ` - ${s.reason}` : ""}`).join("\n");
}

/** Internal-note body for an AI result, clearly marked as AI-generated and unverified. */
export function asInternalNote(title: string, body: string): string {
  return `[AI Copilot – ${title}, unverified]\n${body}`.slice(0, 5000);
}

export function usageLine(usage: CopilotUsage | null | undefined): string {
  if (!usage) return "";
  const parts = [`${usage.provider_label || usage.provider} · ${usage.model}`];
  if (usage.usage_reported) parts.push(`${usage.total_tokens.toLocaleString()} tokens`);
  else parts.push("tokens not reported");
  if (usage.estimated_cost_usd !== null && usage.estimated_cost_usd !== undefined) parts.push(`~$${usage.estimated_cost_usd.toFixed(4)} est.`);
  parts.push(`${(usage.latency_ms / 1000).toFixed(1)}s`);
  if (usage.fallback_used) parts.push("fallback");
  return parts.join(" · ");
}

/** A fresh key per click so a double-submit of the same click is rejected server-side. */
export function newIdempotencyKey(): string {
  const random = typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  return `copilot-${random}`;
}

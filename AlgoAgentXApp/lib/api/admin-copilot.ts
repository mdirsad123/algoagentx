import axiosInstance from "../axios";

/**
 * Admin Support Copilot (AS-3). Advisory only: these calls return suggestions. Customer replies are
 * still sent ONLY through supportApi.adminReply, and ticket changes ONLY through adminUpdate/adminAssign,
 * after the admin approves them. Provider API keys never reach the browser.
 */

const unwrap = <T>(payload: any): T => (payload?.success ? payload.data : payload);
const BASE = "/api/v1/admin/support-copilot";
/** Provider fallback can take a while; still bounded so the UI can offer retry. */
const COPILOT_TIMEOUT_MS = 120_000;

export type CopilotAction = "summary" | "analyze" | "reply-draft" | "next-steps" | "classify" | "sentiment" | "translate";
export type CopilotOperation =
  | "ticket_summary"
  | "issue_analysis"
  | "reply_generation"
  | "next_steps"
  | "ticket_classification"
  | "sentiment_analysis"
  | "translation";
export type AIProvider = "openai" | "anthropic" | "cohere";
export type Confidence = "low" | "medium" | "high";

export const ACTION_OPERATION: Record<CopilotAction, CopilotOperation> = {
  summary: "ticket_summary",
  analyze: "issue_analysis",
  "reply-draft": "reply_generation",
  "next-steps": "next_steps",
  classify: "ticket_classification",
  sentiment: "sentiment_analysis",
  translate: "translation",
};

export interface CopilotRunOptions {
  language?: string;
  tone?: "professional" | "friendly";
  length?: "short" | "detailed";
  audience?: "technical" | "non_technical";
  instructions?: string;
  text?: string;
  text_source?: "customer_message" | "draft" | "custom";
  message_id?: string;
  target_language?: string;
}

export interface SummaryResult {
  summary: string;
  original_problem: string;
  key_history: string[];
  attempted_steps: string[];
  unresolved_issue: string;
  missing_information: string[];
  status_note: string;
}

export interface AnalysisResult {
  problem: string;
  facts: Array<{ statement: string; source: string }>;
  hypotheses: Array<{ cause: string; confidence: Confidence; evidence: string[]; how_to_verify: string }>;
  missing_information: string[];
  admin_checks: string[];
  troubleshooting_steps: string[];
  recommended_solution: string;
  next_action: string;
  citations: string[];
}

export interface ReplyResult {
  reply: string;
  language: string;
  citations: string[];
  asks_for_information: boolean;
  notes_for_agent: string;
}

export interface NextStepsResult {
  steps: Array<{ action: string; reason: string; type: string; priority: "high" | "medium" | "low" }>;
  citations: string[];
}

export interface Choice {
  value: string;
  reason: string;
}

export interface ClassificationResult {
  category: Choice;
  priority: Choice;
  classification: Choice;
  escalation: { required: boolean; reason: string };
  recommended_team: Choice | null;
}

export interface SentimentResult {
  sentiment: "positive" | "neutral" | "concerned" | "frustrated" | "angry";
  urgency: "low" | "medium" | "high" | "critical";
  signals: Array<{ type: string; evidence: string; confidence: Confidence }>;
  summary: string;
}

export interface TranslationResult {
  translation: string;
  source_language: string;
  target_language: string;
  preserved_terms: string[];
}

export interface CopilotSource {
  label: string;
  id: string;
  title: string;
  url: string;
  cited: boolean;
}

export interface CopilotUsage {
  provider: AIProvider | string;
  provider_label: string;
  model: string;
  fallback_used: boolean;
  primary_provider: string;
  primary_error: string | null;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  usage_reported: boolean;
  latency_ms: number;
  estimated_cost_usd: number | null;
  cost_status: "estimated" | "no_pricing" | "usage_unavailable";
}

export interface CopilotResponse<T = any> {
  /** Usage record id: used for feedback and draft-outcome reporting (AS-4). */
  usage_id?: string;
  operation: CopilotOperation;
  ticket_id: string;
  result: T;
  sources: CopilotSource[];
  context: {
    messages_total: number;
    messages_included: number;
    internal_notes_included: number;
    attachments_with_text: number;
    redactions: string[];
    documentation_found: boolean;
  };
  warnings: string[];
  usage: CopilotUsage;
  prompt_version: string;
  generated_at: string;
  advisory: string;
  sent_to_customer: false;
  ticket_changed: false;
}

export interface CopilotPermissions {
  use_copilot: boolean;
  configure: boolean;
  view_usage: boolean;
  manage_knowledge: boolean;
  publish_knowledge: boolean;
  view_analytics: boolean;
  view_performance: boolean;
  review_ai_quality: boolean;
}

export interface CopilotStatus {
  enabled: boolean;
  deployment_enabled: boolean;
  configured: boolean;
  problems: string[];
  permissions: CopilotPermissions;
  operations: Record<CopilotOperation, { enabled: boolean; label: string }>;
  primary_provider: AIProvider | null;
  primary_label: string | null;
  primary_model: string | null;
  fallback_provider: AIProvider | null;
  languages: string[];
  limits: {
    daily_per_admin: number;
    used_today_by_me: number;
    remaining_today_for_me: number;
    daily_global: number;
    used_today_global: number;
    daily_per_ticket: number;
  };
  advisory: string;
}

export interface ModelPrice {
  input_per_1m: number;
  output_per_1m: number;
  /** AC-2: first UTC day the price applies (null = every date). Keys may be `provider:model@YYYY-MM-DD`. */
  effective_date?: string | null;
  source?: string;
}

export interface AdminAISettings {
  enabled: boolean;
  copilot_enabled: boolean;
  primary_provider: AIProvider | "";
  fallback_provider: AIProvider | "";
  fallback_enabled: boolean;
  models: Record<AIProvider, string>;
  max_input_tokens: number;
  max_output_tokens: number;
  max_context_messages: number;
  request_timeout_seconds: number;
  operations: Record<CopilotOperation, boolean>;
  limits: {
    daily_global: number;
    daily_per_admin: number;
    daily_per_ticket: number;
    per_minute_per_admin: number;
    operation_daily: Partial<Record<CopilotOperation, number>>;
  };
  pricing: Record<string, ModelPrice>;
  costs: { daily_threshold_usd: number; monthly_threshold_usd: number };
  permissions: {
    copilot_users: "all_admins" | "listed";
    copilot_user_ids: string[];
    usage_viewer_ids: string[];
    knowledge_manager_ids: string[];
    kb_publisher_ids: string[];
    analytics_viewer_ids: string[];
    performance_viewer_ids: string[];
    ai_reviewer_ids: string[];
  };
}

export interface ProviderHealth {
  successes: number;
  failures: number;
  last_success_at: string | null;
  last_failure_at: string | null;
  last_error: string | null;
  avg_latency_ms: number | null;
  state: "unknown" | "healthy" | "degraded" | "failing";
  window_hours: number;
}

export interface ProviderStatus {
  provider: AIProvider;
  label: string;
  credential_configured: boolean;
  credential_env_var: string;
  model: string;
  default_model: string;
  adapter_available: boolean;
  ready: boolean;
  role: "primary" | "fallback" | null;
  health?: ProviderHealth;
}

export interface AdminRef {
  id: string;
  name: string;
  email: string;
}

export interface AISettingsView {
  settings: AdminAISettings;
  providers: ProviderStatus[];
  problems: string[];
  permissions: CopilotPermissions;
  config_managers: AdminRef[];
  config_managers_env_var: string;
  admins: AdminRef[];
  operations: Array<{ key: CopilotOperation; label: string }>;
  languages: string[];
  credentials_note: string;
}

export interface UsageBucket {
  requests: number;
  success: number;
  failed: number;
  invalid_output: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  estimated_cost_usd: number;
  fallback_used: number;
  unpriced_requests: number;
  avg_latency_ms: number | null;
}

export interface UsageReport {
  days: number;
  generated_at: string;
  currency: "USD";
  cost_note: string;
  today: UsageBucket;
  month: UsageBucket;
  period: UsageBucket;
  by_provider: Array<UsageBucket & { provider: string; label: string }>;
  by_model: Array<UsageBucket & { model: string }>;
  by_operation: Array<UsageBucket & { operation: string; label: string }>;
  by_admin: Array<UsageBucket & { admin_id: string | null; name: string }>;
  daily: Array<{ date: string; requests: number; total_tokens: number; estimated_cost_usd: number }>;
  cost_status: Record<string, number>;
  thresholds: { daily_usd: number | null; monthly_usd: number | null; daily_reached: boolean; monthly_reached: boolean };
  limits: AdminAISettings["limits"];
}

export type AISettingsUpdate = Partial<AdminAISettings>;

export const adminCopilotApi = {
  /** Read-only availability; never triggers an AI request. */
  status: async (): Promise<CopilotStatus> => unwrap((await axiosInstance.get(`${BASE}/status`)).data),

  run: async <T = any>(ticketId: string, action: CopilotAction, options: CopilotRunOptions = {}, idempotencyKey?: string): Promise<CopilotResponse<T>> =>
    unwrap(
      (
        await axiosInstance.post(`/api/v1/admin/support-tickets/${ticketId}/ai/${action}`, options, {
          timeout: COPILOT_TIMEOUT_MS,
          headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined,
        })
      ).data,
    ),

  getSettings: async (): Promise<AISettingsView> => unwrap((await axiosInstance.get(`${BASE}/settings`)).data),

  updateSettings: async (payload: AISettingsUpdate): Promise<AISettingsView> => unwrap((await axiosInstance.put(`${BASE}/settings`, payload)).data),

  providerStatus: async (): Promise<{ providers: ProviderStatus[]; problems: string[] }> => unwrap((await axiosInstance.get(`${BASE}/providers/status`)).data),

  testProvider: async (provider: AIProvider): Promise<{ provider: string; ok: boolean; model?: string; latency_ms?: number; error?: string; message?: string }> =>
    unwrap((await axiosInstance.post(`${BASE}/providers/${provider}/test`, {}, { timeout: COPILOT_TIMEOUT_MS })).data),

  usage: async (days = 30): Promise<UsageReport> => unwrap((await axiosInstance.get(`${BASE}/usage`, { params: { days } })).data),
};

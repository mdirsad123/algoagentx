import axiosInstance from "../axios";
import type { AIProvider, ModelPrice } from "./admin-copilot";

/**
 * AI Control Center (AC-2). Every setting here is enforced by the backend. Provider API keys never
 * reach the browser: providers report only `credential_configured: true/false`.
 */

const unwrap = <T>(payload: any): T => (payload?.success ? payload.data : payload);
const BASE = "/api/v1/admin/ai-control";

export type ControlFeature = "backtest_ai_analysis" | "support_ai" | "ai_screener";
export type OperationKey = ControlFeature | "admin_copilot";

export interface FeatureControl {
  enabled: boolean;
  primary_provider: AIProvider | "";
  fallback_provider: AIProvider | "";
  fallback_enabled: boolean;
  models: Partial<Record<AIProvider, string>>;
  max_input_tokens: number | null;
  max_output_tokens: number | null;
  max_context_tokens: number | null;
  timeout_seconds: number | null;
  max_retries: number | null;
  daily_global: number | null;
  daily_per_user: number | null;
  per_minute_per_user: number | null;
  max_concurrent: number | null;
}

export interface ControlSettings {
  master_enabled: boolean;
  provider_enabled: Record<AIProvider, boolean>;
  features: Record<ControlFeature, FeatureControl>;
  global_limits: { daily_requests: number | null; max_concurrent: number | null };
  budget: { daily_threshold_usd: number; monthly_threshold_usd: number };
  pricing: Record<string, ModelPrice>;
}

export interface ControlSettingsView {
  settings: ControlSettings;
  providers: Array<{ key: AIProvider; label: string; default_model: string; credential_configured: boolean }>;
  operations: Array<{ key: ControlFeature; label: string; uses_llm: boolean }>;
  can_edit: boolean;
  credentials_note: string;
}

export interface OperationRouting {
  uses_provider: boolean;
  source?: "runtime" | "deployment" | "copilot_settings";
  primary_provider?: AIProvider | null;
  primary_model?: string | null;
  fallback_provider?: AIProvider | null;
  fallback_model?: string | null;
  problems?: string[];
}

export interface ControlOverview {
  master_enabled: boolean;
  operations: Array<{
    key: OperationKey;
    label: string;
    uses_llm: boolean;
    deployment_enabled: boolean | null;
    runtime_enabled: boolean;
    effective_enabled: boolean;
    reason: string | null;
    routing: OperationRouting;
    limits: Record<string, unknown>;
    settings_page?: string;
  }>;
  providers: Array<{
    provider: AIProvider;
    label: string;
    credential_configured: boolean;
    credential_env_var: string;
    model: string;
    enabled: boolean;
    ready: boolean;
    used_by: OperationKey[];
    health?: { status?: string; success_rate?: number | null; last_error_kind?: string | null } | null;
  }>;
  global_limits: ControlSettings["global_limits"];
  today: { customer_today: number; copilot_today: number; total_today: number; running: number };
  today_totals: UsageBucket;
  budget: BudgetStatus;
  estimate_note: string;
  permissions: { configure: boolean; view_usage: boolean };
  credentials_note: string;
}

export interface UsageBucket {
  requests: number;
  success: number;
  failed: number;
  pending: number;
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
  avg_latency_ms: number | null;
  success_rate: number | null;
  fallback_count: number | null;
  fallback_rate: number | null;
  estimated_cost_usd: number | null;
  unpriced_requests: number | null;
  usage_unreported: number | null;
}

export interface BudgetStatus {
  today_estimated_usd: number;
  month_to_date_estimated_usd: number;
  daily_threshold_usd: number;
  monthly_threshold_usd: number;
  warnings: Array<{ level: "info" | "warning" | "critical"; code: string; message: string }>;
}

export interface ControlUsageReport {
  period: { days: number; start: string; end: string; timezone: string };
  estimate_note: string;
  currency: "USD";
  totals: UsageBucket;
  by_operation: Array<UsageBucket & { key: OperationKey; label: string; uses_llm: boolean; usage_scope: "customer" | "internal" }>;
  by_provider_model: Array<UsageBucket & { provider: AIProvider; model: string | null; price_keys: string[]; current_price: (ModelPrice & { key: string }) | null }>;
  daily: Array<{ date: string; requests: number; success: number; failed: number; estimated_cost_usd: number }>;
  budget: BudgetStatus;
}

export const adminAIControlApi = {
  overview: async (): Promise<ControlOverview> => unwrap((await axiosInstance.get(`${BASE}/overview`)).data),
  getSettings: async (): Promise<ControlSettingsView> => unwrap((await axiosInstance.get(`${BASE}/settings`)).data),
  updateSettings: async (payload: Partial<ControlSettings>): Promise<{ settings: ControlSettings }> =>
    unwrap((await axiosInstance.put(`${BASE}/settings`, payload)).data),
  usage: async (days = 30): Promise<ControlUsageReport> => unwrap((await axiosInstance.get(`${BASE}/usage`, { params: { days } })).data),
};

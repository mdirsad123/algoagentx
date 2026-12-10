import axiosInstance from "@/lib/axios";
import { HEAVY_API_TIMEOUT_MS, POLLING_API_TIMEOUT_MS } from "@/lib/api-timeouts";
import type { AdvancedBacktestFilters, RunCostSummaryFields, TradeChartContextResponse, TradeCostFields, TradingCostsPreview } from "@/lib/api/backtests";

type ApiEnvelope<T> = { success?: boolean; data?: T; message?: string };
const unwrap = <T,>(payload: ApiEnvelope<T> | T): T => {
  if (payload && typeof payload === "object" && "success" in (payload as Record<string, unknown>)) {
    return ((payload as ApiEnvelope<T>).data ?? null) as T;
  }
  return payload as T;
};

export type ChallengeType = "ONE_STEP" | "TWO_STEP" | "INSTANT" | "CUSTOM" | string;
export type DailyDdMode = "STATIC_INITIAL_BALANCE" | "START_OF_DAY_BALANCE" | "START_OF_DAY_EQUITY";
export type MaxDdMode = "STATIC_INITIAL_BALANCE" | "TRAILING_BALANCE" | "TRAILING_EQUITY" | "HIGH_WATER_MARK";
export type QualifyingDayMode = "ANY_TRADE_DAY" | "MIN_PROFIT_DAY";
export type FundedRiskMode = "FIXED" | "DYNAMIC";

export interface FundedPayoutRules {
  profit_target_pct?: number | null;
  profit_target_amount?: number | null;
  minimum_payout_amount?: number | null;
  minimum_trading_days?: number | null;
  minimum_qualifying_profitable_days?: number | null;
  qualifying_day_minimum_profit_pct?: number | null;
  consistency_rule_enabled?: boolean;
  consistency_maximum_pct?: number | null;
  consistency_calculation_mode?: string;
  payout_waiting_calendar_days?: number | null;
  payout_profit_split_pct?: number | null;
  stop_simulation_when_payout_ready?: boolean;
}

export interface FundedAccountPhase {
  phase_number: number;
  phase_name: string;
  profit_target_pct?: number | null;
  daily_drawdown_pct: number;
  daily_drawdown_mode: DailyDdMode | string;
  max_drawdown_pct: number;
  max_drawdown_mode: MaxDdMode | string;
  minimum_trading_days: number;
  minimum_qualifying_day_profit_pct?: number | null;
  qualifying_day_mode: QualifyingDayMode | string;
  profit_target_required: boolean;
  reset_balance_after_pass: boolean;
  sequence: number;
}

export interface FundedRiskTier {
  name: string;
  sort_order: number;
  min_account_return_pct?: number | null;
  max_account_return_pct?: number | null;
  risk_percent: number;
  is_active: boolean;
}

export interface FundedAccountProfile {
  id: string;
  user_id?: string | null;
  name: string;
  provider_name?: string | null;
  challenge_type: ChallengeType;
  account_size: number;
  account_currency: string;
  is_template: boolean;
  is_active: boolean;
  description?: string | null;
  payout_config?: FundedPayoutRules | null;
  rules_json?: Record<string, unknown> | null;
  phases: FundedAccountPhase[];
  risk_tiers: FundedRiskTier[];
  /** Phase 6: informational metadata + user risk defaults (never firm rules). */
  metadata_json?: FundedProfileMetadata | null;
  /** Phase 6 (server-managed, read-only). */
  version?: number;
  source_template_id?: string | null;
  source_template_version?: number | null;
  ownership?: "TEMPLATE" | "PRIVATE";
  rule_validation?: FundedRuleValidation;
  created_at?: string;
  updated_at?: string;
}

export interface FundedRuleIssue { field: string; message: string }

export interface FundedRuleValidation {
  status: "COMPLETE" | "RULES_INCOMPLETE";
  issues: FundedRuleIssue[];
  phases: Record<string, { status: "COMPLETE" | "RULES_INCOMPLETE"; issues: FundedRuleIssue[] }>;
  phase_number?: number | null;
}

export interface FundedRiskDefaults {
  risk_mode: "FIXED" | "DYNAMIC";
  fixed_risk_pct?: number | null;
  safety_buffer_pct?: number;
}

export interface FundedProfileMetadata {
  purchase_date?: string | null;
  add_ons?: string[];
  notes?: string | null;
  risk_defaults?: FundedRiskDefaults | null;
}

export interface FundedProfileVersion {
  version: number;
  rule_status: "COMPLETE" | "RULES_INCOMPLETE";
  created_at?: string | null;
  recorded: boolean;
  current: boolean;
  snapshot: Record<string, any>;
}

export type FundedProfilePayload = Omit<FundedAccountProfile, "id" | "user_id" | "created_at" | "updated_at" | "version" | "source_template_id" | "source_template_version" | "ownership" | "rule_validation">;

/** Strip server-managed fields before create/update. */
export function toProfilePayload(profile: FundedProfilePayload & Partial<FundedAccountProfile>): FundedProfilePayload {
  const { id: _id, user_id: _user, created_at: _c, updated_at: _u, version: _v, source_template_id: _s, source_template_version: _sv, ownership: _o, rule_validation: _r, ...rest } = profile;
  return rest;
}

const PROFILE_LEVEL_FIELDS = ["challenge_type", "account_currency", "metadata_json"];

/** RULES_INCOMPLETE issues for a profile; with a phase, that phase's issues plus profile-level ones. */
export function profileRuleIssues(profile: FundedAccountProfile | null | undefined, phaseNumber?: number | null): FundedRuleIssue[] {
  const validation = profile?.rule_validation;
  if (!validation) return [];
  const phase = phaseNumber != null ? validation.phases?.[String(phaseNumber)] : undefined;
  if (!phase) return validation.issues || [];
  const profileLevel = (validation.issues || []).filter((i) => PROFILE_LEVEL_FIELDS.some((f) => i.field === f || i.field.startsWith(`${f}.`)));
  return [...profileLevel, ...(phase.issues || [])];
}

export interface FundedRunRequest {
  profile_id: string;
  strategy_id: string;
  instrument_id: number;
  timeframe: string;
  start_date: string;
  end_date: string;
  runtime_config?: Record<string, unknown>;
  strategy_preset_id?: string | null;
  advanced_filters?: AdvancedBacktestFilters;
  risk_mode: FundedRiskMode;
  fixed_risk_pct?: number | null;
  safety_buffer_pct?: number;
  configured_max_risk_pct?: number | null;
  /** Funded V1: one run simulates one phase; omitted = the profile's first phase. */
  phase_number?: number | null;
}

export interface FundedBacktestBillingPreview {
  credit_policy?: string;
  credit_cost: number;
  estimated_run_cost?: number;
  candles_before_filters?: number;
  billable_candles?: number;
  candles_removed?: number;
  pricing_rule?: string | null;
  has_enough_credits?: boolean;
  can_run?: boolean;
  subscription_state?: string | null;
  deduction_order?: string[];
  balances?: {
    included_balance?: number;
    wallet_balance?: number;
    total_available?: number;
    balance_after_run?: number;
  };
  breakdown?: Record<string, unknown>;
  advanced_filters?: Record<string, unknown>;
}

export interface FundedRunCredits {
  debited?: number;
  included_debited?: number;
  wallet_debited?: number;
  balance_after?: number;
  included_balance_after?: number;
  total_balance_after?: number;
  subscription_state?: string | null;
  deduction_order?: string[];
}

export interface FundedPreviewResponse {
  valid: boolean;
  rule_engine_version?: string;
  profile_id: string;
  strategy_id: string;
  instrument_id: number;
  account_name: string;
  challenge_type: string;
  initial_capital: number;
  risk_mode: FundedRiskMode;
  fixed_risk_pct?: number | null;
  safety_buffer_pct?: number;
  market_data?: { candles?: number; selected_candles?: number; candles_removed?: number; from?: string; to?: string };
  snapshot_preview?: Record<string, any>;
  warnings?: string[];
  credit_policy?: string;
  billing?: FundedBacktestBillingPreview;
  /** Same trading-cost check the funded run executes; null when no costs section was sent. */
  trading_costs?: TradingCostsPreview | null;
}

export interface FundedRunResponse {
  funded_backtest_id: string;
  status: string;
  progress?: number;
  message?: string;
  started_at?: string | null;
  current_phase?: number | null;
  final_balance?: number | null;
  final_equity?: number | null;
  trades_processed?: number;
  summary?: Record<string, any>;
  credits?: FundedRunCredits;
  job_id?: string;
}

export interface FundedRunStatus {
  id: string;
  status: string;
  progress?: number;
  message?: string;
  started_at?: string | null;
  duration_seconds?: number | null;
  current_phase?: number | null;
  trades_processed?: number;
  current_balance?: number | null;
  current_equity?: number | null;
  target_progress?: Record<string, any> | number | null;
  trading_days?: number;
  qualifying_days?: number;
  failure_reason?: string | null;
  payout?: Record<string, any> | null;
  technical_error?: string | null;
}

export interface FundedRunDetail extends FundedRunStatus {
  profile_id?: string;
  strategy_id?: string;
  instrument_id?: number;
  timeframe?: string;
  start_date?: string;
  end_date?: string;
  initial_capital?: number;
  final_balance?: number | null;
  final_equity?: number | null;
  passed_at?: string | null;
  failed_at?: string | null;
  payout_eligible_at?: string | null;
  rule_engine_version?: string | null;
  created_at?: string | null;
  calendar_days?: number;
  summary?: Record<string, any>;
  phase_summaries?: Array<Record<string, any>>;
  account_snapshot?: Record<string, any>;
  runtime_snapshot?: Record<string, any>;
  risk_plan_snapshot?: Record<string, any>;
}

export const fundedBacktestsApi = {
  async listProfiles(): Promise<FundedAccountProfile[]> {
    const response = await axiosInstance.get<ApiEnvelope<FundedAccountProfile[]> | FundedAccountProfile[]>("/api/v1/funded-backtests/profiles");
    const data = unwrap(response.data);
    return Array.isArray(data) ? data : [];
  },
  async getProfile(id: string): Promise<FundedAccountProfile> {
    const response = await axiosInstance.get<ApiEnvelope<FundedAccountProfile> | FundedAccountProfile>(`/api/v1/funded-backtests/profiles/${id}`);
    return unwrap(response.data);
  },
  async createProfile(payload: FundedProfilePayload): Promise<FundedAccountProfile> {
    const response = await axiosInstance.post<ApiEnvelope<FundedAccountProfile> | FundedAccountProfile>("/api/v1/funded-backtests/profiles", payload);
    return unwrap(response.data);
  },
  async updateProfile(id: string, payload: FundedProfilePayload, expectedVersion: number): Promise<FundedAccountProfile> {
    const response = await axiosInstance.put<ApiEnvelope<FundedAccountProfile> | FundedAccountProfile>(
      `/api/v1/funded-backtests/profiles/${id}`, { ...payload, expected_version: expectedVersion },
    );
    return unwrap(response.data);
  },
  async duplicateProfile(id: string, name?: string): Promise<FundedAccountProfile> {
    const response = await axiosInstance.post<ApiEnvelope<FundedAccountProfile> | FundedAccountProfile>(`/api/v1/funded-backtests/profiles/${id}/duplicate`, name ? { name } : {});
    return unwrap(response.data);
  },
  async listProfileVersions(id: string): Promise<FundedProfileVersion[]> {
    const response = await axiosInstance.get<ApiEnvelope<FundedProfileVersion[]> | FundedProfileVersion[]>(`/api/v1/funded-backtests/profiles/${id}/versions`);
    const data = unwrap(response.data);
    return Array.isArray(data) ? data : [];
  },
  async activateProfile(id: string): Promise<{ id: string; is_active: boolean }> {
    const response = await axiosInstance.post<ApiEnvelope<{ id: string; is_active: boolean }> | { id: string; is_active: boolean }>(`/api/v1/funded-backtests/profiles/${id}/activate`);
    return unwrap(response.data);
  },
  async deactivateProfile(id: string): Promise<{ id: string; is_active: boolean }> {
    const response = await axiosInstance.delete<ApiEnvelope<{ id: string; is_active: boolean }> | { id: string; is_active: boolean }>(`/api/v1/funded-backtests/profiles/${id}`);
    return unwrap(response.data);
  },
  async preview(payload: FundedRunRequest): Promise<FundedPreviewResponse> {
    const response = await axiosInstance.post<ApiEnvelope<FundedPreviewResponse> | FundedPreviewResponse>("/api/v1/funded-backtests/preview", payload, { timeout: HEAVY_API_TIMEOUT_MS });
    return unwrap(response.data);
  },
  async run(payload: FundedRunRequest): Promise<FundedRunResponse> {
    const response = await axiosInstance.post<ApiEnvelope<FundedRunResponse> | FundedRunResponse>("/api/v1/funded-backtests/run", payload, { timeout: HEAVY_API_TIMEOUT_MS });
    return unwrap(response.data);
  },
  async getStatus(id: string): Promise<FundedRunStatus> {
    const response = await axiosInstance.get<ApiEnvelope<FundedRunStatus> | FundedRunStatus>(`/api/v1/funded-backtests/${id}/status`, { timeout: POLLING_API_TIMEOUT_MS });
    return unwrap(response.data);
  },
  async getRun(id: string): Promise<FundedRunDetail> {
    const response = await axiosInstance.get<ApiEnvelope<FundedRunDetail> | FundedRunDetail>(`/api/v1/funded-backtests/${id}`, { timeout: HEAVY_API_TIMEOUT_MS });
    return unwrap(response.data);
  },
};

/** Cost totals come from the funded simulation at funded position size (absent for cost-free/legacy runs). */
export interface FundedHistoryItem extends RunCostSummaryFields {
  id: string;
  profile_id?: string;
  account_name?: string | null;
  provider_name?: string | null;
  challenge_type?: string | null;
  account_currency?: string | null;
  strategy_id?: string;
  strategy_name?: string | null;
  instrument_id?: number;
  instrument_symbol?: string | null;
  timeframe?: string;
  start_date?: string;
  end_date?: string;
  initial_capital?: number;
  final_balance?: number | null;
  status: string;
  return_pct?: number | string | null;
  max_drawdown_pct?: number | string | null;
  risk_mode?: string | null;
  calendar_days?: number;
  trading_days?: number;
  qualifying_days?: number;
  estimated_payout_amount?: number | string | null;
  created_at?: string;
  failure_reason?: string | null;
  /** Stored runtime snapshot; its ``costs`` section records whether the run used trading costs. */
  runtime_config_snapshot?: Record<string, any> | null;
}

export interface FundedListSummary {
  total_runs: number;
  status_breakdown: Record<string, number>;
  avg_return_pct: number | null;
  avg_max_drawdown_pct: number | null;
  passed_runs: number;
  pnl_by_currency: Array<{ currency: string; runs: number; net_profit: number | null }>;
  unknown_currency_runs: number;
}
export interface FundedPaged<T> { items: T[]; page: number; page_size: number; total?: number; status_counts?: Record<string, number>; summary?: FundedListSummary }
export interface FundedTradeRecord extends Record<string, any>, TradeCostFields { id: string; trade_number: number; entry_time: string; exit_time?: string | null; side: string; pnl?: number | string | null }
export interface FundedDailyRecord extends Record<string, any> { id: string; trading_date: string; day_pnl: number | string; qualifying_day: boolean }
export interface FundedEventRecord extends Record<string, any> { id: string; event_timestamp: string; event_type: string; event_title: string; message?: string | null }
export interface FundedEquityPoint { sequence: number; timestamp: string; balance?: number | string | null; equity?: number | string | null; daily_dd_pct?: number | string | null; max_dd_pct?: number | string | null; phase?: number | null; event?: string | null }

/** Owner-scoped filters shared by the funded history list and its calendar. */
export interface FundedHistoryFilterQuery {
  status?: string;
  profile_id?: string;
  strategy_id?: string;
  instrument_id?: number;
  start_date_from?: string;
  start_date_to?: string;
}

export type FundedCalendarDayStatus = "QUALIFYING" | "PARTIAL" | "NOT_QUALIFYING" | "FAILED" | "NO_TRADES";

export interface FundedCalendarDay {
  /** Trading date as defined by each account's rule timezone (yyyy-mm-dd). */
  date: string;
  pnl: number;
  /** Balance-weighted fraction: sum(day PnL) / sum(start balances). */
  return_pct: number | null;
  start_balance: number;
  trades: number;
  winning_trades: number;
  losing_trades: number;
  /** Worst single account's daily drawdown (fraction). */
  worst_daily_drawdown_pct: number | null;
  worst_daily_drawdown_amount: number | null;
  accounts: number;
  trading_accounts: number;
  qualifying_accounts: number;
  failed_accounts: number;
  status: FundedCalendarDayStatus;
}

export interface FundedCalendarProfile {
  profile_id: string | null;
  name: string;
  provider_name?: string | null;
  challenge_type?: string | null;
  account_size: number | null;
  runs: number;
}

export interface FundedCalendar {
  currency: string;
  runs: number;
  profiles: FundedCalendarProfile[];
  summary: {
    total_pnl: number;
    calendar_days: number;
    trading_days: number;
    profitable_days: number;
    losing_days: number;
    failed_days: number;
    qualifying_days: number;
    avg_daily_pnl: number | null;
    best_day: { date: string; pnl: number; return_pct: number | null } | null;
    worst_day: { date: string; pnl: number; return_pct: number | null } | null;
    worst_daily_drawdown_pct: number | null;
    total_trades: number;
    winning_trades: number;
    losing_trades: number;
    overlapping_days: number;
  };
  days: FundedCalendarDay[];
}

export interface FundedHistoryCalendarResponse {
  basis: "funded_account_simulation" | string;
  disclaimer: string;
  range: { from: string | null; to: string | null };
  total_runs: number;
  status_counts: Record<string, number>;
  calendars: FundedCalendar[];
}

export interface FundedHistoryCalendarDayAccount {
  funded_backtest_id: string;
  profile_id: string | null;
  account_name?: string | null;
  provider_name?: string | null;
  challenge_type?: string | null;
  account_size: number | null;
  account_currency: string;
  strategy_id?: string | null;
  strategy_name?: string | null;
  instrument_id?: number | null;
  instrument_symbol?: string | null;
  timeframe?: string | null;
  run_status?: string | null;
  phase_name?: string | null;
  phase_number?: number | null;
  /** Same shape as /{run_id}/days rows. */
  snapshot: FundedDailyRecord;
}

export interface FundedHistoryCalendarDay {
  date: string;
  currency: string;
  basis: string;
  summary: {
    pnl: number;
    return_pct: number | null;
    accounts: number;
    trades: number;
    winning_trades: number;
    losing_trades: number;
    qualifying_accounts: number;
    failed_accounts: number;
  };
  accounts: FundedHistoryCalendarDayAccount[];
}

export const fundedReportingApi = {
  async getHistoryCalendar(params: FundedHistoryFilterQuery & { calendar_from?: string; calendar_to?: string } = {}): Promise<FundedHistoryCalendarResponse | null> {
    const response = await axiosInstance.get<ApiEnvelope<FundedHistoryCalendarResponse> | FundedHistoryCalendarResponse>("/api/v1/funded-backtests/history/calendar", { params, timeout: HEAVY_API_TIMEOUT_MS });
    return unwrap(response.data) ?? null;
  },
  async getHistoryCalendarDay(params: FundedHistoryFilterQuery & { date: string; currency: string }): Promise<FundedHistoryCalendarDay | null> {
    const response = await axiosInstance.get<ApiEnvelope<FundedHistoryCalendarDay> | FundedHistoryCalendarDay>("/api/v1/funded-backtests/history/calendar/day", { params, timeout: HEAVY_API_TIMEOUT_MS });
    return unwrap(response.data) ?? null;
  },

  async listRuns(params: Record<string, string | number | undefined> = {}): Promise<FundedPaged<FundedHistoryItem>> {
    const response = await axiosInstance.get<ApiEnvelope<FundedPaged<FundedHistoryItem>> | FundedPaged<FundedHistoryItem>>("/api/v1/funded-backtests", { params, timeout: POLLING_API_TIMEOUT_MS });
    return unwrap(response.data);
  },
  async getTrades(id: string, params: Record<string, string | number | undefined> = {}): Promise<FundedPaged<FundedTradeRecord>> {
    const response = await axiosInstance.get<ApiEnvelope<FundedPaged<FundedTradeRecord>> | FundedPaged<FundedTradeRecord>>(`/api/v1/funded-backtests/${id}/trades`, { params, timeout: HEAVY_API_TIMEOUT_MS });
    return unwrap(response.data);
  },
  async getTradeChartContext(id: string, tradeId: string): Promise<TradeChartContextResponse> {
    const response = await axiosInstance.get<ApiEnvelope<TradeChartContextResponse> | TradeChartContextResponse>(
      `/api/v1/funded-backtests/${id}/trades/${tradeId}/chart-context`,
      { timeout: HEAVY_API_TIMEOUT_MS },
    );
    return (unwrap(response.data) || {
      trade: {} as TradeChartContextResponse["trade"],
      candles: [],
      overlays: {},
      meta: { warning: "No funded trade chart context returned.", source: "funded_trade" },
    }) as TradeChartContextResponse;
  },
  async getDays(id: string): Promise<FundedDailyRecord[]> {
    const response = await axiosInstance.get<ApiEnvelope<FundedDailyRecord[]> | FundedDailyRecord[]>(`/api/v1/funded-backtests/${id}/days`, { timeout: HEAVY_API_TIMEOUT_MS });
    const data = unwrap(response.data); return Array.isArray(data) ? data : [];
  },
  async getEvents(id: string, params: Record<string, string | number | undefined> = {}): Promise<FundedPaged<FundedEventRecord>> {
    const response = await axiosInstance.get<ApiEnvelope<FundedPaged<FundedEventRecord>> | FundedPaged<FundedEventRecord>>(`/api/v1/funded-backtests/${id}/events`, { params, timeout: HEAVY_API_TIMEOUT_MS });
    return unwrap(response.data);
  },
  async getEquity(id: string): Promise<{ items: FundedEquityPoint[]; mode: string; drawdown_evaluation_mode: string }> {
    const response = await axiosInstance.get<ApiEnvelope<{ items: FundedEquityPoint[]; mode: string; drawdown_evaluation_mode: string }> | { items: FundedEquityPoint[]; mode: string; drawdown_evaluation_mode: string }>(`/api/v1/funded-backtests/${id}/equity`, { timeout: HEAVY_API_TIMEOUT_MS });
    return unwrap(response.data);
  },
  async exportFile(id: string, kind: "csv" | "excel" | "pdf"): Promise<Blob> {
    const path = kind === "csv" ? `/${id}/export/trades.csv` : `/${id}/export/${kind}`;
    const response = await axiosInstance.get(`/api/v1/funded-backtests${path}`, { responseType: "blob", timeout: HEAVY_API_TIMEOUT_MS });
    return response.data;
  },
};

// ---------------------------------------------------------------- Admin -> Funded Profiles
// Global template management + read-only oversight of every user's funded profiles.
// Server-enforced (admin session + MFA); account numbers arrive masked, credentials never.

export type AdminProfileType = "ALL" | "TEMPLATE" | "PRIVATE";

export interface AdminFundedAssignment {
  account_state_id: string;
  broker_account_id: string;
  owner_email?: string | null;
  owner_name?: string | null;
  broker_name?: string | null;
  account_label?: string | null;
  account_mode?: string | null;
  account_number_masked?: string | null;
  phase_number: number;
  status: string;
  protection_status?: string | null;
  frozen_profile_version: number;
  snapshot_taken_at?: string | null;
  updated_at?: string | null;
}

export interface AdminFundedProfileSummary {
  id: string;
  name: string;
  profile_type: "TEMPLATE" | "PRIVATE";
  owner: { id: string; email: string; name?: string | null } | null;
  provider_name?: string | null;
  challenge_type: string;
  phase_count: number;
  account_size: number | string;
  account_currency: string;
  version: number;
  is_active: boolean;
  rule_status: "COMPLETE" | "RULES_INCOMPLETE";
  source_template_id?: string | null;
  source_template_version?: number | null;
  assignment_status: "ASSIGNED" | "UNASSIGNED";
  assigned_account_count: number;
  primary_assignment: AdminFundedAssignment | null;
  deployment_count: number;
  copy_count: number;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface AdminFundedTemplate extends FundedAccountProfile {
  usage: AdminFundedProfileSummary;
}

export interface AdminFundedAccountDetail extends AdminFundedAssignment {
  broker_status?: string | null;
  phase_name?: string | null;
  behind_current_version: boolean;
  rule_engine_version?: string | null;
  rule_timezone?: string | null;
  daily_reset_time?: string | null;
  initial_account_size?: number | string | null;
  account_currency?: string | null;
  lock_reason?: string | null;
  breach_rule?: string | null;
  last_verified_balance?: number | string | null;
  last_verified_equity?: number | string | null;
  broker_snapshot_at?: string | null;
  max_loss_floor?: number | string | null;
  trading_days?: number;
  qualifying_days?: number;
  target_progress_pct?: number | string | null;
  phase_rules?: Record<string, any>;
}

export interface AdminFundedProfileDetail {
  summary: AdminFundedProfileSummary;
  profile: FundedAccountProfile;
  owner: { id: string; email: string; name?: string | null } | null;
  versions: FundedProfileVersion[];
  accounts: AdminFundedAccountDetail[];
  deployments: Array<{ id: string; name: string; status: string; mode?: string | null; phase_number?: number | null; frozen_profile_version: number }>;
  read_only: boolean;
}

export interface AdminFundedProfileFilters {
  q?: string;
  profile_type?: AdminProfileType;
  challenge_type?: string;
  status?: "ALL" | "ACTIVE" | "INACTIVE";
  assignment?: "ALL" | "ASSIGNED" | "UNASSIGNED";
  page?: number;
  page_size?: number;
}

export interface AdminFundedProfilePage {
  items: AdminFundedProfileSummary[];
  total: number;
  page: number;
  page_size: number;
  totals: { templates: number; private: number };
}

const ADMIN_FUNDED = "/api/v1/admin/funded-profiles";

export const adminFundedProfilesApi = {
  async listTemplates(): Promise<AdminFundedTemplate[]> {
    const data = unwrap((await axiosInstance.get<ApiEnvelope<AdminFundedTemplate[]>>(`${ADMIN_FUNDED}/templates`)).data);
    return Array.isArray(data) ? data : [];
  },
  async createTemplate(payload: FundedProfilePayload): Promise<FundedAccountProfile> {
    return unwrap((await axiosInstance.post<ApiEnvelope<FundedAccountProfile>>(`${ADMIN_FUNDED}/templates`, { ...payload, is_template: true })).data);
  },
  async updateTemplate(id: string, payload: FundedProfilePayload, expectedVersion: number): Promise<FundedAccountProfile> {
    return unwrap((await axiosInstance.put<ApiEnvelope<FundedAccountProfile>>(`${ADMIN_FUNDED}/templates/${id}`, { ...payload, is_template: true, expected_version: expectedVersion })).data);
  },
  async activateTemplate(id: string): Promise<{ id: string; is_active: boolean }> {
    return unwrap((await axiosInstance.post<ApiEnvelope<{ id: string; is_active: boolean }>>(`${ADMIN_FUNDED}/templates/${id}/activate`)).data);
  },
  async deactivateTemplate(id: string): Promise<{ id: string; is_active: boolean }> {
    return unwrap((await axiosInstance.post<ApiEnvelope<{ id: string; is_active: boolean }>>(`${ADMIN_FUNDED}/templates/${id}/deactivate`)).data);
  },
  async templateVersions(id: string): Promise<FundedProfileVersion[]> {
    const data = unwrap((await axiosInstance.get<ApiEnvelope<FundedProfileVersion[]>>(`${ADMIN_FUNDED}/templates/${id}/versions`)).data);
    return Array.isArray(data) ? data : [];
  },
  async listProfiles(filters: AdminFundedProfileFilters = {}): Promise<AdminFundedProfilePage> {
    const params = Object.fromEntries(Object.entries(filters).filter(([, v]) => v !== undefined && v !== "" && v !== null));
    return unwrap((await axiosInstance.get<ApiEnvelope<AdminFundedProfilePage>>(`${ADMIN_FUNDED}/profiles`, { params })).data);
  },
  async getProfile(id: string): Promise<AdminFundedProfileDetail> {
    return unwrap((await axiosInstance.get<ApiEnvelope<AdminFundedProfileDetail>>(`${ADMIN_FUNDED}/profiles/${id}`)).data);
  },
};

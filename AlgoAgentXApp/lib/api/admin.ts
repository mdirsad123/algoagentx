import axiosInstance from "../axios";
import { HEAVY_API_TIMEOUT_MS, POLLING_API_TIMEOUT_MS } from "../api-timeouts";
import { pollSandboxJob } from "./sandbox-polling";

const unwrap = <T>(response: any): T => {
  const payload = response?.data;
  return payload?.success ? payload.data : payload;
};

export interface AdminMetrics {
  users?: { total: number; active: number; recent: any[] };
  payments?: { total: number; revenue: number; recent: any[] };
  credits?: { total: number; active_subscriptions: number; used?: number; available?: number };
  subscriptions?: { total: number; active: number };
  strategies?: { pending: number };
  backtests?: { total: number };
  orders?: { total: number; recent: any[] };
}

export interface AdminDashboardSummary {
  users: {
    total_users: number;
    active_users: number;
    admin_users: number;
    new_users_today: number;
    new_users_7d: number;
  };
  billing: {
    total_revenue: number;
    paid_revenue: number;
    refunded_amount: number;
    failed_amount: number;
    total_orders: number;
    paid_orders: number;
    failed_orders: number;
    refunded_orders: number;
    active_subscriptions: number;
    expired_subscriptions: number;
    total_credits_issued: number;
    total_credits_used: number;
  };
  strategies: {
    total_strategies: number;
    published_strategies: number;
    private_strategies: number;
    pending_strategy_requests: number;
    approved_strategy_requests: number;
    rejected_strategy_requests: number;
  };
  backtests: {
    total_backtests: number;
    completed_backtests: number;
    failed_backtests: number;
    running_backtests: number;
    backtests_today: number;
    backtests_7d: number;
  };
  brokers: {
    total_broker_accounts: number;
    connected_broker_accounts: number;
    failed_broker_accounts: number;
    broker_breakdown: any[];
  };
  live_trading: {
    total_deployments: number;
    running_deployments: number;
    paused_deployments: number;
    stopped_deployments: number;
    live_sync_enabled_users: number;
    approval_required_users: number;
    orders_today: number;
    orders_total: number;
    successful_orders: number;
    failed_orders: number;
    open_positions: number;
  };
  system: {
    market_data_symbols: number;
    market_data_rows: number;
    last_market_data_sync: string | null;
    latest_execution_log_at: string | null;
    api_health: string;
  };
  recent: {
    recent_users: any[];
    recent_payments: any[];
    recent_orders: any[];
    recent_backtests: any[];
    recent_live_deployments: any[];
    recent_broker_connections: any[];
    recent_strategy_requests: any[];
  };
  generated_at?: string;
}

export interface BacktestPricingDateRangeBucket {
  max_days: number | null;
  multiplier: number;
}

export interface BacktestPricingTimeframeBucket {
  max_minutes: number | null;
  multiplier: number;
}

export interface BacktestPricingRuleSetSummary {
  id: string;
  name: string;
  version: string;
  description?: string | null;
  is_active: boolean;
  is_locked: boolean;
  base_cost: number;
  min_credit_charge: number;
  max_credit_charge?: number | null;
  updated_at?: string | null;
  created_at?: string | null;
}

export interface BacktestPricingActiveRuleSet extends BacktestPricingRuleSetSummary {
  range_days_step: number;
  date_range_buckets: BacktestPricingDateRangeBucket[];
  timeframe_multipliers: BacktestPricingTimeframeBucket[];
  strategy_complexity_enabled: boolean;
  strategy_complexity_step: number;
  strategy_complexity_cap: number;
  plan_discounts: Record<string, number>;
  is_db_configured?: boolean;
}

export interface BacktestPricingConfigResponse {
  active: BacktestPricingActiveRuleSet;
  items: BacktestPricingRuleSetSummary[];
  notes?: string;
}

export interface BacktestPricingUpdatePayload {
  name?: string;
  version?: string;
  description?: string;
  base_cost?: number;
  range_days_step?: number;
  min_credit_charge?: number;
  max_credit_charge?: number | null;
  date_range_buckets?: BacktestPricingDateRangeBucket[];
  timeframe_multipliers?: BacktestPricingTimeframeBucket[];
  strategy_complexity_enabled?: boolean;
  strategy_complexity_step?: number;
  strategy_complexity_cap?: number;
  plan_discounts?: Record<string, number>;
}

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  skip?: number;
  limit?: number;
  page?: number;
  page_size?: number;
}

export interface User {
  id: string;
  email: string;
  role: string;
  is_active: boolean;
  created_at: string;
  updated_at?: string;
  fullname?: string;
  mobile?: string;
  plan?: string;
  billing_period?: string;
  subscription_status?: string;
  credits?: number;
  /** Effective access under the current global modes. */
  feature_access?: FeatureAccessMap;
  /** Individual setting: true = granted, false = blocked, null = follows global default. */
  feature_access_overrides?: FeatureOverrideMap;
}

/** The original opt-in features (default mode "selected"). */
export type LegacyFeatureKey = "brokers" | "live_trading" | "alerts";
/** AC-1 feature matrix: the legacy three plus features that default to "everyone". */
export type FeatureKey =
  | LegacyFeatureKey
  | "backtesting"
  | "funded_backtesting"
  | "backtest_ai_analysis"
  | "ai_screener"
  | "support_ai"
  | "strategy_builder"
  | "strategy_publishing"
  | "advanced_exports"
  | "community_strategies";
export type FeatureAccessMap = Record<FeatureKey, boolean>;
export type FeatureOverrideAction = "grant" | "block" | "clear";
export type PlanCode = "FREE" | "BASIC" | "PRO" | "PREMIUM" | "ULTIMATE";
export type FeatureOverrideMap = Record<FeatureKey, boolean | null>;
export type GlobalAccessMode = "disabled" | "selected" | "everyone";
export type GlobalModeMap = Record<FeatureKey, GlobalAccessMode>;

export interface GlobalFeatureAccessHistoryItem {
  old_mode: GlobalAccessMode;
  new_mode: GlobalAccessMode;
  changed_by?: string | null;
  changed_by_email?: string | null;
  changed_at?: string | null;
}

export interface GlobalFeatureAccessItem {
  key: FeatureKey;
  label: string;
  description?: string;
  mode: GlobalAccessMode;
  /** Mode used while no admin choice is stored. */
  default_mode?: GlobalAccessMode;
  /** False when a server kill switch has turned the feature off (overrides everything). */
  operational?: boolean;
  /** Pricing Master key that also gates it, or null when it is not plan-gated by the matrix. */
  plan_entitlement?: string | null;
  plans?: Partial<Record<PlanCode, boolean>> | null;
  granted_users: number;
  blocked_users: number;
  updated_by_email?: string | null;
  updated_at?: string | null;
  history: GlobalFeatureAccessHistoryItem[];
}

export interface GlobalFeatureAccess {
  features: GlobalFeatureAccessItem[];
  modes: { key: GlobalAccessMode; label: string }[];
  plan_codes?: PlanCode[];
}

export interface UserFeatureAccessHistoryItem {
  feature: FeatureKey;
  action?: FeatureOverrideAction;
  /** null = no individual setting (before the first grant / after a clear). */
  old_enabled: boolean | null;
  new_enabled: boolean | null;
  reason?: string | null;
  expires_at?: string | null;
  changed_by?: string | null;
  changed_by_email?: string | null;
  changed_at?: string | null;
}

export interface UserFeatureAccess {
  user_id: string;
  email: string;
  role: string;
  /** Stored grants (absent = false). */
  features: FeatureAccessMap;
  overrides: FeatureOverrideMap;
  global_modes: GlobalModeMap;
  effective: FeatureAccessMap;
  available_features: { key: FeatureKey; label: string; description?: string; default_mode?: GlobalAccessMode; plan_entitlement?: string | null }[];
  /** Stored override rows, including lapsed temporary ones (active = false). */
  override_details?: Partial<Record<FeatureKey, UserFeatureOverrideDetail | null>>;
  /** Final decision per feature: operational switch, global mode, override and plan. */
  effective_details?: Partial<Record<FeatureKey, EffectiveFeatureState>>;
  plan?: { code: string; billing_period: string; subscription_active: boolean; end_at: string | null };
  history: UserFeatureAccessHistoryItem[];
}

export interface UserFeatureOverrideDetail {
  enabled: boolean;
  active: boolean;
  expires_at: string | null;
  reason: string | null;
  updated_by_email: string | null;
  updated_at: string | null;
}

export interface EffectiveFeatureState {
  state: "available" | "upgrade_required" | "access_restricted" | "unavailable";
  available: boolean;
  admin_allowed: boolean;
  plan_allowed: boolean;
  operational?: boolean;
  plan_gated?: boolean;
  required_plan: string | null;
  read_only_access: boolean;
  message: string | null;
}

export interface UserFeatureOverrideRequest {
  feature: FeatureKey;
  action: FeatureOverrideAction;
  /** ISO timestamp; omit for a permanent override. */
  expires_at?: string | null;
  reason: string;
}

export interface Payment {
  id: string;
  user_id: string;
  user_email?: string;
  user_name?: string;
  amount: number;
  currency: string;
  status: string;
  payment_method: string;
  purpose?: string;
  transaction_id?: string;
  billing_order_id?: string;
  razorpay_order_id?: string;
  razorpay_payment_id?: string;
  verified_at?: string;
  failure_reason?: string;
  is_reconciled?: boolean;
  reconciliation?: {
    is_reconciled?: boolean;
    status?: string;
    provider?: string;
    purpose?: string;
  };
  created_at: string;
  updated_at?: string;
}

export interface Subscription {
  id: string;
  user_id: string;
  plan_id: string;
  plan_code: string;
  billing_period: string;
  price_usd: number;
  price_inr: number;
  included_credits: number;
  included_credits_total?: number;
  included_credits_remaining?: number;
  status: string;
  start_at: string;
  end_at: string;
  next_credit_refill_at?: string;
  last_credit_refill_at?: string;
  user_email?: string;
  user_name?: string;
  renews?: boolean;
  created_at: string;
  updated_at?: string;
}

export interface CreditBalance {
  user_id: string;
  user_email?: string;
  user_name?: string;
  balance: number;
  updated_at?: string;
}

export interface CreditTransaction {
  id: string;
  user_id: string;
  user_email?: string;
  user_name?: string;
  credits?: number;
  type: string;
  source?: string;
  source_type?: string;
  actor_user_id?: string;
  reason?: string;
  balance_after?: number;
  credits_added?: number;
  credits_used?: number;
  remaining_credits?: number;
  created_at: string;
}


export interface CreditTopupPack {
  id: string;
  code: string;
  title: string;
  credits: number;
  price_usd: number;
  bonus_credits: number;
  total_credits: number;
  description?: string | null;
  is_popular: boolean;
  popular?: boolean;
  is_active: boolean;
  sort_order: number;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface SupportTicketReply {
  id: string;
  ticket_id: string;
  user_id?: string | null;
  admin_id?: string | null;
  message: string;
  created_at: string;
}

export interface SupportTicket {
  id: string;
  user_id: string;
  user_email: string;
  title: string;
  message: string;
  status: string;
  category?: string | null;
  priority?: string | null;
  created_at: string;
  updated_at: string;
  replies?: SupportTicketReply[];
}

export interface Order {
  id: string;
  user_id: string;
  order_number: string;
  order_type?: string;
  source_type?: string;
  status: string;
  linked_payment_id?: string;
  linked_payment_status?: string;
  reconciliation_status?: string;
  total_amount: number;
  currency: string;
  payment_method: string;
  provider?: string;
  coupon_code?: string | null;
  discount_usd?: number;
  transaction_id?: string;
  created_at: string;
  updated_at?: string;
  user_email: string;
  user_name: string;
}



export interface BillingSummary {
  total_revenue_usd: number;
  total_revenue_inr: number;
  total_gst_collected_inr: number;
  total_discounts_usd: number;
  total_paid_orders: number;
  pending_orders: number;
  failed_orders: number;
  coupon_redemptions: number;
  credit_topup_revenue_usd: number;
  subscription_revenue_usd: number;
}

export interface BillingAuditOrder {
  id: string;
  order_date: string;
  user_id?: string;
  user_email?: string;
  user_name?: string;
  purchase_type?: string;
  plan_code?: string | null;
  billing_period?: string | null;
  credit_amount?: number | null;
  subtotal_usd?: number;
  coupon_code?: string | null;
  discount_usd?: number;
  final_usd?: number;
  payment_method?: string;
  payment_currency?: string;
  payment_amount?: number;
  gst_inr?: number;
  final_amount_inr?: number;
  provider?: string;
  status?: string;
  provider_order_id?: string | null;
  provider_payment_id?: string | null;
  linked_payment_id?: string | null;
  billing_order_id?: string | null;
  verified_at?: string | null;
}

export interface BillingAuditPayment {
  id: string;
  user_id?: string;
  user_email?: string;
  user_name?: string;
  provider?: string;
  method?: string;
  currency?: string;
  amount?: number;
  status?: string;
  linked_order?: string | null;
  purchase_type?: string | null;
  final_usd?: number;
  discount_usd?: number;
  coupon_code?: string | null;
  razorpay_order_id?: string | null;
  razorpay_payment_id?: string | null;
  provider_reference?: string | null;
  verified_at?: string | null;
  created_at?: string;
  updated_at?: string | null;
}

export interface AdminBacktestEngineSource {
  engine_path: string;
  source_code: string;
  supporting_files: Array<{ path: string; content: string }>;
}

export interface AdminBacktest {
  id: string;
  strategy_id?: string;
  strategy_name?: string;
  instrument_symbol?: string;
  user_id: string;
  user_email?: string;
  user_name?: string;
  timeframe?: string;
  total_return?: number;
  net_profit?: number;
  sharpe_ratio?: number;
  max_drawdown?: number;
  win_rate?: number;
  total_trades?: number;
  credit_cost?: number;
  effective_credit_cost?: number;
  included_debited?: number;
  wallet_debited?: number;
  included_refunded?: number;
  wallet_refunded?: number;
  refund_total?: number;
  charge_status?: "not_charged" | "charged" | "partially_refunded" | "refunded" | string;
  debit_transaction_id?: string | null;
  refund_transaction_ids?: string[];
  status?: string;
  created_at: string;
}

/** AC-3: statistics over the complete filtered dataset (server-side), not the loaded page. */
export interface AdminBacktestSummary {
  total_runs: number;
  status_breakdown: Record<string, number>;
  avg_return_pct: number | null;
  avg_max_drawdown: number | null;
  avg_win_rate: number | null;
  total_trades: number;
  profitable_runs: number;
  losing_runs: number;
  /** PnL is only summed within one currency; unknown currencies are never added. */
  pnl_by_currency: Array<{ currency: string; runs: number; net_profit: number | null }>;
  unknown_currency_runs: number;
}

export interface AdminBacktestListResponse {
  items: AdminBacktest[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  summary?: AdminBacktestSummary;
}

export interface OrderItem {
  id: string;
  order_id: string;
  product_type: string;
  product_id: string;
  quantity: number;
  unit_price: number;
  total_price: number;
  product_name?: string;
  product_description?: string;
}

export type StrategyRequestStatus =
  | "UNDER_DEVELOPMENT"
  | "NEEDS_CLARIFICATION"
  | "REJECTED"
  | "DEPLOYED";

export type StrategyVisibility = "PUBLIC" | "PRIVATE";

export interface StrategyAttachment {
  id: string;
  public_url?: string | null;
  publicUrl?: string | null;
  original_name?: string | null;
  originalName?: string | null;
  mime_type?: string | null;
  mimeType?: string | null;
  size_bytes?: number | null;
  sizeBytes?: number | null;
  sort_order?: number | null;
  sortOrder?: number | null;
  is_public?: boolean | null;
  isPublic?: boolean | null;
  is_cover?: boolean | null;
  isCover?: boolean | null;
  caption?: string | null;
  created_at?: string | null;
  createdAt?: string | null;
  updated_at?: string | null;
  updatedAt?: string | null;
}

export interface StrategyRequest {
  id: string;
  title: string;
  name?: string;
  strategy_type?: string | null;
  strategyType?: string | null;
  market?: string | null;
  timeframe?: string | null;
  indicators?: Record<string, any> | null;
  entry_rules?: string | null;
  exit_rules?: string | null;
  risk_rules?: string | null;
  confirmation_rules?: string | null;
  invalidation_rules?: string | null;
  trade_management_rules?: string | null;
  notes?: string | null;
  attachments?: StrategyAttachment[];
  assets?: StrategyAttachment[];
  strategy_assets?: StrategyAttachment[];
  strategyAssets?: StrategyAttachment[];
  attachment_count?: number;
  attachmentCount?: number;
  source_code?: string | null;
  sourceCode?: string | null;
  description?: string | null;
  status: StrategyRequestStatus | string;
  user_id?: string;
  user_email?: string | null;
  user_name?: string | null;
  admin_notes?: string | null;
  user_update_notes?: string | null;
  userUpdateNotes?: string | null;
  clarification_reply?: string | null;
  clarificationReply?: string | null;
  clarification_submitted_at?: string | null;
  clarificationSubmittedAt?: string | null;
  last_user_update_at?: string | null;
  lastUserUpdateAt?: string | null;
  parent_strategy_id?: string | null;
  parentStrategyId?: string | null;
  parent_request_id?: string | null;
  parentRequestId?: string | null;
  request_kind?: string | null;
  requestKind?: string | null;
  refinement_notes?: string | null;
  refinementNotes?: string | null;
  original_strategy?: { id: string; name?: string | null; visibility?: string | null } | null;
  originalStrategy?: { id: string; name?: string | null; visibility?: string | null } | null;
  original_strategy_name?: string | null;
  originalStrategyName?: string | null;
  original_request?: { id: string; title?: string | null; status?: string | null } | null;
  originalRequest?: { id: string; title?: string | null; status?: string | null } | null;
  assigned_to?: string | null;
  deployed_strategy_id?: string | null;
  deployedStrategyId?: string | null;
  linked_strategy_id?: string | null;
  linkedStrategyId?: string | null;
  workspace_status?: string | null;
  workspaceStatus?: string | null;
  created_at: string;
  createdAt?: string | null;
  updated_at?: string | null;
  updatedAt?: string | null;
  workflow?: StrategyWorkflowStatus | null;
  version_count?: number | null;
  lifecycle_status?: string | null;
  lifecycleStatus?: string | null;
  is_deployable_paper?: boolean;
  isDeployablePaper?: boolean;
  is_deployable_demo?: boolean;
  isDeployableDemo?: boolean;
  is_live_approved?: boolean;
  isLiveApproved?: boolean;
  verified_at?: string | null;
  verifiedAt?: string | null;
  sandbox_passed_at?: string | null;
  sandboxPassedAt?: string | null;
  paper_enabled_at?: string | null;
  paperEnabledAt?: string | null;
  demo_enabled_at?: string | null;
  demoEnabledAt?: string | null;
  live_approved_at?: string | null;
  liveApprovedAt?: string | null;
  approved_by?: string | null;
  approvedBy?: string | null;
}


export interface AdminStrategySandboxResult {
  strategy_id: string;
  strategy_name?: string;
  summary: {
    initial_capital: number;
    final_capital: number;
    net_profit: number;
    return_pct: number;
    win_rate: number;
    max_drawdown: number;
    sharpe_ratio: number;
    profit_factor: number;
    avg_win: number;
    avg_loss: number;
    expectancy: number;
    total_trades: number;
    total_zones?: number;
    zone_interactions?: number;
    rejection_setups?: number;
    confirmed_setups?: number;
    executed_trades?: number;
    rejected_setups?: number;
    strategy_rejection_reasons?: Record<string, number>;
    strategy_diagnostics?: Record<string, any>;
  };
  trades: Array<{
    entry_time?: string;
    exit_time?: string;
    side?: string;
    quantity?: number;
    entry_price?: number;
    exit_price?: number;
    pnl?: number;
    exit_type?: string;
    stop_loss?: number | null;
    target?: number | null;
    risk_points?: number | null;
    reward_points?: number | null;
    rr_ratio?: number | null;
    risk_amount?: number | null;
    reward_amount?: number | null;
    r_multiple?: number | null;
    signal_reason?: string | null;
  }>;
  equity_curve: Array<{ timestamp?: string; equity: number }>;
  pnl_calendar: Array<{ date?: string; pnl: number }>;
}

export interface StrategyWorkflowCheck {
  ok?: boolean;
  message?: string;
  checked_at?: string;
  source_hash?: string;
  sample_result?: any;
  summary?: any;
}

export interface StrategyWorkflowStatus {
  validation?: StrategyWorkflowCheck;
  sandbox?: StrategyWorkflowCheck;
}

export interface StrategyVersion {
  version_id: string;
  captured_at: string;
  editor_user_id?: string | null;
  reason?: string | null;
  name?: string | null;
  description?: string | null;
  visibility?: string | null;
  payload?: Record<string, any> | null;
}

export interface StrategyPreset {
  key: string;
  name: string;
  config: Record<string, any>;
}

export interface StrategyRuntimePreset {
  id: string;
  strategy_id?: string;
  strategyId?: string;
  name: string;
  description?: string | null;
  config_json?: Record<string, any>;
  configJson?: Record<string, any>;
  risk_label?: string | null;
  riskLabel?: string | null;
  is_default?: boolean;
  isDefault?: boolean;
  is_active?: boolean;
  isActive?: boolean;
  created_at?: string | null;
  createdAt?: string | null;
  updated_at?: string | null;
  updatedAt?: string | null;
}

export interface ImplementedStrategy {
  id: string;
  name: string;
  description?: string | null;
  default_runtime_config?: Record<string, any> | null;
  defaultRuntimeConfig?: Record<string, any> | null;
  runtime_config_schema?: Record<string, any> | null;
  runtimeConfigSchema?: Record<string, any> | null;
  supports_runtime_config?: boolean;
  supportsRuntimeConfig?: boolean;
  config_version?: number;
  configVersion?: number;
  strategy_type?: string | null;
  strategyType?: string | null;
  market?: string | null;
  timeframe?: string | null;
  entry_rules?: string | null;
  exit_rules?: string | null;
  confirmation_rules?: string | null;
  risk_rules?: string | null;
  invalidation_rules?: string | null;
  trade_management_rules?: string | null;
  notes?: string | null;
  attachments?: StrategyAttachment[];
  assets?: StrategyAttachment[];
  strategy_assets?: StrategyAttachment[];
  strategyAssets?: StrategyAttachment[];
  attachment_count?: number;
  attachmentCount?: number;
  source_code?: string | null;
  sourceCode?: string | null;
  winRate?: number | null;
  sharpeRatio?: number | null;
  maxDrawdown?: number | null;
  totalTrades?: number | null;
  profitFactor?: number | null;
  win_rate?: number | null;
  sharpe_ratio?: number | null;
  max_drawdown?: number | null;
  total_trades?: number | null;
  profit_factor?: number | null;
  performance_metrics?: Record<string, any> | null;
  parameters?: Record<string, any> | null;
  visibility?: string | null;
  status?: string | null;
  source_request_id?: string | null;
  sourceRequestId?: string | null;
  created_by?: string | null;
  published_by?: string | null;
  created_at: string;
  createdAt?: string | null;
  updated_at?: string | null;
  updatedAt?: string | null;
  workflow?: StrategyWorkflowStatus | null;
  version_count?: number | null;
  lifecycle_status?: string | null;
  lifecycleStatus?: string | null;
  is_deployable_paper?: boolean;
  isDeployablePaper?: boolean;
  is_deployable_demo?: boolean;
  isDeployableDemo?: boolean;
  is_live_approved?: boolean;
  isLiveApproved?: boolean;
  verified_at?: string | null;
  verifiedAt?: string | null;
  sandbox_passed_at?: string | null;
  sandboxPassedAt?: string | null;
  paper_enabled_at?: string | null;
  paperEnabledAt?: string | null;
  demo_enabled_at?: string | null;
  demoEnabledAt?: string | null;
  live_approved_at?: string | null;
  liveApprovedAt?: string | null;
  approved_by?: string | null;
  approvedBy?: string | null;
  workspace_status?: string | null;
  workspaceStatus?: string | null;
  source_request?: StrategyRequest | null;
  sourceRequest?: StrategyRequest | null;
}

export interface StrategyRequestsResponse {
  items: StrategyRequest[];
  implemented: ImplementedStrategy[];
  total: number;
  skip: number;
  limit: number;
  strategy_total?: number;
  strategy_skip?: number;
  strategy_limit?: number;
}

export interface StrategyListResponse {
  items: ImplementedStrategy[];
  total: number;
  skip: number;
  limit: number;
}

export type MarketDataFreshnessStatus = "fresh" | "warning" | "stale" | "no_data";

export interface AdminMarketDataInstrument {
  id: number;
  symbol: string;
  exchange: string;
  market: string;
  instrument_type?: string | null;
  broker_symbol?: string | null;
  upstox_instrument_key?: string | null;
}

export interface AdminMarketDataCatalog {
  instruments: AdminMarketDataInstrument[];
  timeframes: string[];
}

export interface AdminMarketDataDatasetSummary {
  total_datasets: number;
  total_records: number;
  fresh_count: number;
  warning_count: number;
  stale_count: number;
  no_data_count: number;
}

export interface AdminMarketDataDataset {
  instrument_id: number;
  instrument_symbol: string;
  exchange: string;
  market: string;
  timeframe: string;
  first_candle_at?: string | null;
  last_candle_at?: string | null;
  latest_candle_at?: string | null;
  latest_candle_date?: string | null;
  total_records: number;
  record_count?: number;
  freshness_status: MarketDataFreshnessStatus;
  status?: "FRESH" | "WARNING" | "STALE" | "NO_DATA";
  freshness_age_hours?: number | null;
  expected_freshness_status?: "FRESH" | "WARNING" | "STALE" | "NO_DATA";
  expected_fresh_hours?: number | null;
  warning_after_hours?: number | null;
  missing_from_date?: string | null;
  market_rule?: string | null;
  is_stale: boolean;
}

export interface AdminMarketDataDatasetListResponse {
  items: AdminMarketDataDataset[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  summary: AdminMarketDataDatasetSummary;
}

export interface AdminMarketDataJobRecord {
  job_id: string;
  job_type: "market_data_import" | "market_data_upload" | "market_data_refresh" | string;
  status: string;
  progress: number;
  message?: string | null;
  retry_count: number;
  max_retries: number;
  created_at?: string | null;
  updated_at?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
  instrument_id?: number | null;
  timeframe?: string | null;
  source?: string | null;
  dataset_uri?: string | null;
  imported_rows?: number | null;
  invalid_rows?: number | null;
  has_invalid_data: boolean;
  error_message?: string | null;
}

export interface AdminMarketDataJobListResponse {
  items: AdminMarketDataJobRecord[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export interface AdminMarketDataImportPayload {
  instrument_id?: number;
  timeframe?: string;
  source?: string;
  dataset_uri?: string;
  note?: string;
  dry_run?: boolean;
  force?: boolean;
  metadata?: Record<string, any>;
}

export interface AdminMarketDataRefreshPayload {
  instrument_id?: number;
  timeframe?: string;
  source?: string;
  note?: string;
  force?: boolean;
  metadata?: Record<string, any>;
}

export interface AdminMarketDataJobEnqueueResponse {
  job_id: string;
  status: string;
  job_type: string;
  pipeline_ready: boolean;
  message: string;
  payload: Record<string, any>;
}

export interface AdminMarketDataFetchPayload {
  provider: string;
  instrument_id: number;
  symbol: string;
  instrument_key?: string;
  broker_account_id?: string;
  timeframe: string;
  start_date: string;
  end_date: string;
  dry_run?: boolean;
}

export interface AdminMarketDataImportSummary {
  total_input_rows?: number;
  valid_rows?: number;
  invalid_rows?: number;
  duplicate_rows?: number;
  inserted_rows?: number;
  updated_rows?: number;
  skipped_rows?: number;
  min_timestamp?: string | null;
  max_timestamp?: string | null;
  errors_sample?: any[];
  errors?: any[];
  [key: string]: any;
}

export interface AdminMarketDataFetchResponse {
  provider: string;
  symbol: string;
  instrument_key?: string | null;
  instrument_id: number;
  timeframe: string;
  start_date?: string;
  end_date?: string;
  dry_run?: boolean;
  saved?: boolean;
  note?: string;
  summary: AdminMarketDataImportSummary;
}

export interface AdminMarketDataRefreshMissingPayload {
  provider: string;
  instrument_id: number;
  symbol: string;
  instrument_key?: string;
  broker_account_id?: string;
  timeframe: string;
  end_date?: string;
  dry_run?: boolean;
}

export interface AdminMarketDataRefreshMissingResponse extends AdminMarketDataFetchResponse {
  latest_existing_candle_at?: string;
  refresh_start_date?: string;
  refresh_end_date?: string;
}


export interface AdminMarketDataCsvUploadPayload {
  instrument_id: number;
  timeframe: string;
  source?: string;
  dry_run?: boolean;
  file: File;
}

export interface AdminMarketDataCsvUploadResponse {
  status: string;
  job_id?: string | null;
  instrument_id: number;
  timeframe: string;
  source: string;
  dry_run: boolean;
  filename?: string | null;
  summary: AdminMarketDataImportSummary;
}

export interface AdminStrategyCreatePayload {
  name: string;
  description?: string | null;
  strategy_type?: string | null;
  market?: string | null;
  timeframe?: string | null;
  entry_rules?: string | null;
  exit_rules?: string | null;
  confirmation_rules?: string | null;
  risk_rules?: string | null;
  invalidation_rules?: string | null;
  trade_management_rules?: string | null;
  notes?: string | null;
  source_code?: string | null;
  visibility?: StrategyVisibility;
  source_request_id?: string | null;
  created_by?: string | null;
  performance_metrics?: {
    winRate?: number | null;
    win_rate?: number | null;
    sharpeRatio?: number | null;
    sharpe_ratio?: number | null;
    maxDrawdown?: number | null;
    max_drawdown?: number | null;
    totalTrades?: number | null;
    total_trades?: number | null;
    profitFactor?: number | null;
    profit_factor?: number | null;
  } | null;
  parameters?: Record<string, any> | null;
}

export interface AdminStrategyUpdatePayload {
  name?: string;
  description?: string | null;
  strategy_type?: string | null;
  market?: string | null;
  timeframe?: string | null;
  entry_rules?: string | null;
  exit_rules?: string | null;
  confirmation_rules?: string | null;
  risk_rules?: string | null;
  invalidation_rules?: string | null;
  trade_management_rules?: string | null;
  notes?: string | null;
  source_code?: string | null;
  visibility?: StrategyVisibility;
  source_request_id?: string | null;
  performance_metrics?: {
    winRate?: number | null;
    win_rate?: number | null;
    sharpeRatio?: number | null;
    sharpe_ratio?: number | null;
    maxDrawdown?: number | null;
    max_drawdown?: number | null;
    totalTrades?: number | null;
    total_trades?: number | null;
    profitFactor?: number | null;
    profit_factor?: number | null;
  } | null;
  parameters?: Record<string, any> | null;
}

export interface DeployStrategyRequestPayload {
  strategy_id?: string;
  strategy_name?: string;
  strategy_description?: string;
  publish?: boolean;
  visibility?: StrategyVisibility;
  admin_notes?: string;
}

// Add these interfaces near the other admin interfaces

export type CouponDiscountType = "PERCENT" | "FIXED_USD";
export type CouponAppliesTo = "ALL" | "SUBSCRIPTION" | "CREDITS";
export type CouponBillingPeriod = "NONE" | "MONTHLY" | "YEARLY" | "";

export interface AdminCoupon {
  id: string;
  code: string;
  description?: string | null;
  discount_type: CouponDiscountType;
  discount_value: number;
  applies_to: CouponAppliesTo;
  plan_code?: string | null;
  billing_period?: CouponBillingPeriod | null;
  min_order_usd?: number | null;
  max_discount_usd?: number | null;
  max_redemptions?: number | null;
  per_user_limit?: number | null;
  starts_at?: string | null;
  expires_at?: string | null;
  is_active: boolean;
  redemption_count?: number;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface AdminCouponPayload {
  code: string;
  description?: string | null;
  discount_type: CouponDiscountType;
  discount_value: number;
  applies_to: CouponAppliesTo;
  plan_code?: string | null;
  billing_period?: CouponBillingPeriod | null;
  min_order_usd?: number | null;
  max_discount_usd?: number | null;
  max_redemptions?: number | null;
  per_user_limit?: number | null;
  starts_at?: string | null;
  expires_at?: string | null;
  is_active: boolean;
}

export interface AdminCouponListResponse {
  items: AdminCoupon[];
  total: number;
}

export type CreditRuleOperationType =
  | "BACKTEST"
  | "AI_SCREENER"
  | "BACKTEST_AI_ANALYSIS"
  | "SUPPORT_AI"
  | "LIVE_DEPLOYMENT"
  | "OTHER";
export type CreditRuleMarket = "FOREX" | "INDIAN" | "CRYPTO" | "ALL" | "";

export interface AdminCreditRule {
  id: string;
  name: string;
  operation_type: CreditRuleOperationType;
  market?: CreditRuleMarket | null;
  instrument_symbol?: string | null;
  timeframe?: string | null;
  base_credits: number;
  per_1000_candles_credits: number;
  min_credits: number;
  max_credits?: number | null;
  advanced_filter_multiplier: number;
  is_active: boolean;
  priority: number;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface AdminCreditRulePayload {
  name: string;
  operation_type: CreditRuleOperationType;
  market?: CreditRuleMarket | null;
  instrument_symbol?: string | null;
  timeframe?: string | null;
  base_credits: number;
  per_1000_candles_credits: number;
  min_credits: number;
  max_credits?: number | null;
  advanced_filter_multiplier: number;
  is_active: boolean;
  priority: number;
}

export interface AdminCreditRuleListResponse {
  items: AdminCreditRule[];
  total: number;
}

export interface AdminPricingPlan {
  id: string;
  code: string;
  billing_period: "NONE" | "MONTHLY" | "YEARLY";
  price_usd: number;
  price_inr: number;
  included_credits: number;
  summary: string;
  daily_backtests: number;
  daily_ai_screener_runs: number;
  max_date_range_days: number;
  export_results: boolean;
  advanced_strategies: boolean;
  ai_screener_access: boolean;
  priority_support: boolean;
  dedicated_account_manager: boolean;
  max_custom_strategies?: number | null;
  monthly_strategy_requests?: number | null;
  strategy_requests_access?: boolean | null;
  brokers_access?: boolean | null;
  alerts_access?: boolean | null;
  live_trading_access?: boolean | null;
  max_broker_connections?: number | null;
  max_active_alerts?: number | null;
  max_concurrent_backtests?: number | null;
  support_ai_access?: boolean | null;
  support_ai_daily_messages?: number | null;
  backtest_ai_analysis_access?: boolean | null;
  monthly_backtest_ai_analyses?: number | null;
  monthly_support_ai_messages?: number | null;
  funded_backtest_access?: boolean | null;
  /** AC-3 funded-backtest limits: 0 = no funded-specific limit. */
  daily_funded_backtests?: number | null;
  max_concurrent_funded_backtests?: number | null;
  max_funded_date_range_days?: number | null;
  report_level?: "basic" | "standard" | "advanced" | null;
  support_level?: "standard" | "priority" | "dedicated" | null;
  /** Read-only yearly-vs-monthly check (policy: yearly = 10 x monthly). */
  annual_pricing?: {
    monthly_price_usd: number;
    twelve_month_total_usd: number;
    recommended_yearly_usd: number;
    discount_pct: number;
    is_consistent: boolean;
    warning: string | null;
  } | null;
  features: Record<string, any>;
  is_active: boolean;
  created_at?: string;
}

export interface AdminPricingPlanPayload {
  code: string;
  billing_period: "NONE" | "MONTHLY" | "YEARLY";
  price_usd: number;
  price_inr: number;
  included_credits: number;
  summary: string;
  daily_backtests: number;
  daily_ai_screener_runs: number;
  max_date_range_days: number;
  export_results: boolean;
  advanced_strategies: boolean;
  ai_screener_access: boolean;
  priority_support: boolean;
  dedicated_account_manager: boolean;
  max_custom_strategies?: number | null;
  monthly_strategy_requests?: number | null;
  strategy_requests_access?: boolean | null;
  brokers_access?: boolean | null;
  alerts_access?: boolean | null;
  live_trading_access?: boolean | null;
  max_broker_connections?: number | null;
  max_active_alerts?: number | null;
  max_concurrent_backtests?: number | null;
  support_ai_access?: boolean | null;
  support_ai_daily_messages?: number | null;
  backtest_ai_analysis_access?: boolean | null;
  monthly_backtest_ai_analyses?: number | null;
  monthly_support_ai_messages?: number | null;
  funded_backtest_access?: boolean | null;
  /** AC-3 funded-backtest limits: 0 = no funded-specific limit. */
  daily_funded_backtests?: number | null;
  max_concurrent_funded_backtests?: number | null;
  max_funded_date_range_days?: number | null;
  report_level?: "basic" | "standard" | "advanced" | null;
  support_level?: "standard" | "priority" | "dedicated" | null;
  is_active: boolean;
}


export interface MarketMasterAssetClass {
  id: number;
  code: string;
  label: string;
  description?: string | null;
  is_active: boolean;
}

export interface MarketMasterTimeframe {
  id: number;
  code: string;
  label: string;
  minutes?: number | null;
  is_intraday: boolean;
  is_active: boolean;
  display_order: number;
}

export type QuantityMode = "SHARES" | "LOTS" | "UNITS" | "CONTRACTS";

export interface MarketMasterInstrument {
  id: number;
  symbol: string;
  name?: string | null;
  exchange?: string | null;
  market?: string | null;
  instrument_type?: string | null;
  asset_class?: string | null;
  base_currency?: string | null;
  quote_currency?: string | null;
  account_currency?: string | null;
  currency_symbol?: string | null;
  price_unit_name?: string | null;
  quantity_mode?: QuantityMode | string | null;
  contract_size?: number | null;
  tick_size?: number | null;
  tick_value_per_lot?: number | null;
  pip_size?: number | null;
  min_quantity?: number | null;
  max_quantity?: number | null;
  quantity_step?: number | null;
  min_lot?: number | null;
  max_lot?: number | null;
  lot_step?: number | null;
  lot_size?: number | null;
  price_precision?: number | null;
  quantity_precision?: number | null;
  broker_symbol?: string | null;
  upstox_instrument_key?: string | null;
  default_spread_price?: number | null;
  commission_per_lot_round_turn?: number | null;
  default_slippage_price?: number | null;
  historical_price_basis?: string | null;
  is_tradeable_backtest: boolean;
  is_tradeable_live: boolean;
  is_active: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface MarketMasterInstrumentFilters {
  asset_class?: string;
  exchange?: string;
  is_active?: boolean;
  is_tradeable_backtest?: boolean;
  is_tradeable_live?: boolean;
}

export type MarketMasterInstrumentPayload = Partial<Omit<MarketMasterInstrument, "id" | "created_at" | "updated_at">> & {
  symbol?: string;
};

export const duplicateAdminStrategyById = async (strategyId: string): Promise<ImplementedStrategy> =>
  unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/strategies/${strategyId}/duplicate`));

export interface AdminUserStrategy {
  id: string;
  name: string;
  description?: string | null;
  market?: string | null;
  timeframe?: string | null;
  creationMethod?: string | null;
  visibility?: string | null;
  lifecycleStatus?: string | null;
  creatorName?: string | null;
  createdBy?: string | null;
  verifiedAt?: string | null;
  updatedAt?: string | null;
}

export interface AdminUserOverviewAIUsage {
  feature: string
  label?: string
  enabled?: boolean
  access?: boolean
  reason?: string | null
  limit_period?: string
  limit?: number
  used?: number
  remaining?: number
  resets_at?: string
  unavailable?: boolean
}

// AC-6: read-only platform health snapshot from GET /api/v1/admin/platform-operations.
export type PlatformStatus = "healthy" | "degraded" | "unhealthy" | "stale" | "not_reporting" | "unavailable" | "not_configured" | "not_deployed"

export interface PlatformSection {
  status: PlatformStatus
  checked_at?: string | null
  error?: string | null
  note?: string
  [key: string]: any
}

export interface PlatformWorker {
  name: string
  kind: "celery" | "process"
  source: string
  status: PlatformStatus
  responding: boolean
  /** False when this environment does not run the worker (PLATFORM_EXPECTED_* lists). */
  expected?: boolean
  last_heartbeat_at?: string | null
  heartbeat_ttl_seconds?: number
  reported_status?: string | null
  checked_at: string
}

export interface PlatformAlertCondition {
  key: string
  severity: "critical" | "warning"
  title: string
  message: string
}

export interface PlatformOperationsSnapshot {
  generated_at: string
  overall: PlatformStatus
  thresholds: Record<string, number>
  api: PlatformSection
  database: PlatformSection
  redis: PlatformSection
  workers: PlatformSection & { workers: PlatformWorker[]; ping_available: boolean; heartbeats_available: boolean; not_observable?: string[] }
  jobs: PlatformSection
  queues: PlatformSection & { queues?: Record<string, number>; backlogged?: string[] }
  ai: PlatformSection
  market_data: PlatformSection
  email: PlatformSection
  server: PlatformSection
  alerts: PlatformAlertCondition[]
}

export interface AdminUserOverview {
  generated_at: string
  account: {
    id: string; email: string; fullname?: string | null; mobile?: string | null; role: string; is_active: boolean
    email_verified: boolean; auth_provider?: string | null; created_at?: string | null; last_login_at?: string | null
    last_login_provider?: string | null; failed_login_count: number
  }
  subscription: {
    plan_code: string; billing_period: string; status: string; active: boolean; lapse?: string | null
    start_at?: string | null; end_at?: string | null; renews?: boolean | null; included_credits_remaining?: number | null
    history: { id: string; plan_code?: string | null; billing_period?: string | null; status: string; start_at?: string | null; end_at?: string | null; price_inr?: number | null; created_at?: string | null }[]
  }
  credits: {
    balance: number
    transactions: { id: string; type: string; amount: number | null; balance_after: number | null; description?: string | null; source?: string | null; created_at?: string | null }[]
  }
  backtests: {
    standard: { used_today: number; daily_limit: number; active: number; max_concurrent: number; total: number
      recent: { id: string; strategy_id?: string | null; instrument_id?: number | null; timeframe?: string | null; status?: string | null; net_profit?: number | null; total_trades?: number | null; created_at?: string | null }[] }
    funded: { used_today?: number | null; daily_limit?: number | null; active?: number | null; max_concurrent?: number | null; total: number
      recent: { id: string; strategy_id?: string | null; instrument_id?: number | null; timeframe?: string | null; status?: string | null; initial_capital?: number | null; final_equity?: number | null; created_at?: string | null }[] }
  }
  ai: {
    usage: Record<string, AdminUserOverviewAIUsage>
    recent_analyses: { id: string; backtest_id: string; status: string; created_at?: string | null }[]
  }
  feature_access: {
    plan?: { code?: string } | null
    effective_details?: Record<string, { state?: string; admin_allowed?: boolean; plan_allowed?: boolean; reason?: string | null; [key: string]: unknown }> | null
  }
  support: {
    total: number
    by_status: Record<string, number>
    recent: { id: string; subject: string; category?: string | null; priority?: string | null; status: string; created_at?: string | null; updated_at?: string | null }[]
  }
}

export const adminApi = {
  // Phase F: moderation of user-authored strategies (public library takedown).
  getUserStrategies: async (): Promise<AdminUserStrategy[]> =>
    unwrap(await axiosInstance.get("/api/v1/user-strategies/admin/all")),
  unpublishUserStrategy: async (strategyId: string): Promise<{ id: string; visibility: string }> =>
    unwrap(await axiosInstance.post(`/api/v1/user-strategies/admin/${encodeURIComponent(strategyId)}/unpublish`)),

  getMarketMasterAssetClasses: async (): Promise<MarketMasterAssetClass[]> =>
    unwrap(await axiosInstance.get("/api/v1/admin/market-master/asset-classes")),

  getMarketMasterTimeframes: async (): Promise<MarketMasterTimeframe[]> =>
    unwrap(await axiosInstance.get("/api/v1/admin/market-master/timeframes")),

  getMarketMasterInstruments: async (search?: string, filters: MarketMasterInstrumentFilters = {}): Promise<MarketMasterInstrument[]> => {
    const params: Record<string, string | boolean> = {};
    if (search) params.search = search;
    for (const [key, value] of Object.entries(filters)) {
      if (value !== undefined && value !== null && value !== "") params[key] = value;
    }
    return unwrap(await axiosInstance.get("/api/v1/admin/market-master/instruments", { params }));
  },

  getMarketMasterInstrument: async (instrumentId: number): Promise<MarketMasterInstrument> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/market-master/instruments/${instrumentId}`)),

  createMarketMasterInstrument: async (payload: MarketMasterInstrumentPayload): Promise<MarketMasterInstrument> =>
    unwrap(await axiosInstance.post("/api/v1/admin/market-master/instruments", payload)),

  updateMarketMasterInstrument: async (instrumentId: number, payload: MarketMasterInstrumentPayload): Promise<MarketMasterInstrument> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/market-master/instruments/${instrumentId}`, payload)),

  getDashboardSummary: async (): Promise<AdminDashboardSummary> =>
    unwrap(await axiosInstance.get("/api/v1/admin/dashboard/summary")),

  getBillingSummary: async (): Promise<BillingSummary> =>
    unwrap(await axiosInstance.get("/api/v1/admin/billing/summary")),

  getBillingAuditOrders: async (params?: {
    page?: number; page_size?: number; status?: string; payment_method?: string; purchase_type?: string; coupon_code?: string; user_email?: string; from_date?: string; to_date?: string;
  }): Promise<PaginatedResponse<BillingAuditOrder>> =>
    unwrap(await axiosInstance.get("/api/v1/admin/billing/orders", { params })),

  getBillingAuditPayments: async (params?: {
    skip?: number; limit?: number; status?: string; payment_method?: string; purchase_type?: string; user_email?: string; from_date?: string; to_date?: string;
  }): Promise<PaginatedResponse<BillingAuditPayment>> =>
    unwrap(await axiosInstance.get("/api/v1/admin/billing/payments", { params })),


  getMetrics: async (): Promise<AdminMetrics> =>
    unwrap(await axiosInstance.get("/api/v1/admin/metrics")),

  getUsers: async (skip = 0, limit = 20, search?: string): Promise<PaginatedResponse<User>> =>
    unwrap(await axiosInstance.get("/api/v1/admin/users", { params: { skip, limit, ...(search && { search }) } })),

  createUser: async (payload: any) =>
    unwrap(await axiosInstance.post("/api/v1/admin/users", payload)),

  updateUser: async (userId: string, payload: any) =>
    unwrap(await axiosInstance.put(`/api/v1/admin/users/${userId}`, payload)),

  deleteUser: async (userId: string) =>
    unwrap(await axiosInstance.delete(`/api/v1/admin/users/${userId}`)),

  updateUserStatus: async (userId: string, isActive: boolean) =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/users/${userId}/status`, { is_active: isActive })),

  updateUserRole: async (userId: string, role: string) =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/users/${userId}/role`, { role })),

  /** Read-only customer overview (account, subscription, credits, usage, access, support). */
  getPlatformOperations: async (): Promise<PlatformOperationsSnapshot> =>
    unwrap(await axiosInstance.get("/api/v1/admin/platform-operations")),

  getUserOverview: async (userId: string): Promise<AdminUserOverview> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/users/${userId}/overview`)),

  getUserFeatureAccess: async (userId: string): Promise<UserFeatureAccess> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/users/${userId}/feature-access`)),

  updateUserFeatureAccess: async (userId: string, features: Partial<FeatureAccessMap>): Promise<UserFeatureAccess> =>
    unwrap(await axiosInstance.put(`/api/v1/admin/users/${userId}/feature-access`, features)),

  /** Grant, block or clear one feature for one user, with a reason and optional expiry (audited). */
  changeUserFeatureOverride: async (userId: string, body: UserFeatureOverrideRequest): Promise<UserFeatureAccess> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/users/${userId}/feature-access/overrides`, body)),

  getGlobalFeatureAccess: async (): Promise<GlobalFeatureAccess> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/feature-access/global`)),

  updateGlobalFeatureAccess: async (feature: FeatureKey, mode: GlobalAccessMode): Promise<GlobalFeatureAccess> =>
    unwrap(await axiosInstance.put(`/api/v1/admin/feature-access/global/${feature}`, { mode })),

  getPayments: async (
    skip = 0,
    limit = 20,
    status?: string,
    search?: string,
    method?: string,
    purpose?: string,
    from_date?: string,
    to_date?: string,
  ): Promise<PaginatedResponse<Payment>> =>
    unwrap(
      await axiosInstance.get("/api/v1/admin/payments", {
        params: {
          skip,
          limit,
          ...(status && { status }),
          ...(search && { search }),
          ...(method && { method }),
          ...(purpose && { purpose }),
          ...(from_date && { from_date }),
          ...(to_date && { to_date }),
        },
      }),
    ),

  getSubscriptions: async (skip = 0, limit = 20, status?: string, search?: string): Promise<PaginatedResponse<Subscription>> =>
    unwrap(await axiosInstance.get("/api/v1/admin/subscriptions", { params: { skip, limit, ...(status && { status }), ...(search && { search }) } })),

  getCreditBalances: async (skip = 0, limit = 20, search?: string): Promise<PaginatedResponse<CreditBalance>> =>
    unwrap(await axiosInstance.get("/api/v1/admin/credits/balances", { params: { skip, limit, ...(search && { search }) } })),

  getCredits: async (skip = 0, limit = 20, search?: string, transaction_type?: string): Promise<PaginatedResponse<CreditTransaction>> =>
    unwrap(await axiosInstance.get("/api/v1/admin/credits/ledger", { params: { skip, limit, ...(search && { search }), ...(transaction_type && { transaction_type }) } })),

  getCreditPacks: async (): Promise<CreditTopupPack[]> =>
    unwrap(await axiosInstance.get("/api/v1/admin/credit-packs")),

  createCreditPack: async (payload: Partial<CreditTopupPack>): Promise<CreditTopupPack> =>
    unwrap(await axiosInstance.post("/api/v1/admin/credit-packs", payload)),

  updateCreditPack: async (id: string, payload: Partial<CreditTopupPack>): Promise<CreditTopupPack> =>
    unwrap(await axiosInstance.put(`/api/v1/admin/credit-packs/${id}`, payload)),

  updateCreditPackStatus: async (id: string, payload: { is_active?: boolean; is_popular?: boolean }): Promise<CreditTopupPack> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/credit-packs/${id}/status`, payload)),

  getSupportTickets: async (skip = 0, limit = 20, status?: string): Promise<PaginatedResponse<SupportTicket>> =>
    unwrap(await axiosInstance.get("/api/v1/admin/support-tickets", { params: { skip, limit, ...(status && { status }) } })),

  updateTicketStatus: async (ticketId: string, status: string) =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/support-tickets/${ticketId}`, { status })),

  replyToTicket: async (ticketId: string, message: string) =>
    unwrap(await axiosInstance.post(`/api/v1/admin/support-tickets/${ticketId}/reply`, { message })),

  getOrders: async (
    page = 1,
    page_size = 20,
    status?: string,
    search?: string,
    source_type?: string,
    method?: string,
    from_date?: string,
    to_date?: string,
  ): Promise<PaginatedResponse<Order>> =>
    unwrap(
      await axiosInstance.get("/api/v1/admin/orders", {
        params: {
          page,
          page_size,
          ...(status && { status }),
          ...(search && { search }),
          ...(source_type && { source_type }),
          ...(method && { method }),
          ...(from_date && { from_date }),
          ...(to_date && { to_date }),
        },
      }),
    ),

  getBacktests: async (params?: {
    page?: number;
    page_size?: number;
    search?: string;
    status?: string;
    from_date?: string;
    to_date?: string;
  }): Promise<AdminBacktestListResponse> =>
    unwrap(
      await axiosInstance.get("/api/v1/admin/backtests", {
        params: {
          page: params?.page ?? 1,
          page_size: params?.page_size ?? 20,
          ...(params?.search && { search: params.search }),
          ...(params?.status && { status: params.status }),
          ...(params?.from_date && { from_date: params.from_date }),
          ...(params?.to_date && { to_date: params.to_date }),
        },
      }),
    ),


  getBacktestDetail: async (backtestId: string) =>
    unwrap(await axiosInstance.get(`/api/v1/admin/backtests/${backtestId}/detail`)),

  getOrder: async (orderId: string): Promise<Order> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/orders/${orderId}`)),

  updateOrderStatus: async (orderId: string, status: string) =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/orders/${orderId}/status`, { status })),

  getBacktestPricingConfig: async (): Promise<BacktestPricingConfigResponse> =>
    unwrap(await axiosInstance.get("/api/v1/admin/backtests/pricing-config")),

  updateBacktestPricingConfig: async (payload: BacktestPricingUpdatePayload): Promise<BacktestPricingActiveRuleSet> =>
    unwrap(await axiosInstance.put("/api/v1/admin/backtests/pricing-config", payload)),

  activateBacktestPricingRuleSet: async (ruleSetId: string): Promise<{ id: string; name: string; version: string; is_active: boolean }> =>
    unwrap(await axiosInstance.post("/api/v1/admin/backtests/pricing-config/activate", { rule_set_id: ruleSetId })),

  updateSubscription: async (subscriptionId: string, payload: { status?: string; renews?: boolean; end_at?: string }) =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/subscriptions/${subscriptionId}`, payload)),

  getPayment: async (paymentId: string): Promise<Payment> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/payments/${paymentId}`)),

  refundPayment: async (paymentId: string, note?: string) =>
    unwrap(await axiosInstance.post(`/api/v1/admin/payments/${paymentId}/refund`, note ? { note } : {})),

  addCredits: async (userId: string, amount: number, reason: string) =>
    unwrap(await axiosInstance.post(`/api/v1/admin/credits/add`, { user_id: userId, amount, reason })),

  deductCredits: async (userId: string, amount: number, reason: string) =>
    unwrap(await axiosInstance.post(`/api/v1/admin/credits/deduct`, { user_id: userId, amount, reason })),

  getStrategies: async (skip = 0, limit = 20, status?: string, search?: string): Promise<StrategyRequestsResponse> =>
    unwrap(await axiosInstance.get("/api/v1/admin/strategy-requests", { params: { skip, limit, ...(status && { status }), ...(search && { search }) } })),

  getStrategyManagementData: async (params?: {
    requestSkip?: number;
    requestLimit?: number;
    requestStatus?: string;
    requestSearch?: string;
    strategySkip?: number;
    strategyLimit?: number;
    strategySearch?: string;
    strategyVisibility?: StrategyVisibility | "";
    strategySource?: "MANUAL" | "REQUESTED" | "";
  }): Promise<StrategyRequestsResponse> =>
    unwrap(
      await axiosInstance.get("/api/v1/admin/strategy-requests", {
        params: {
          skip: params?.requestSkip ?? 0,
          limit: params?.requestLimit ?? 20,
          ...(params?.requestStatus ? { status: params.requestStatus } : {}),
          ...(params?.requestSearch ? { search: params.requestSearch } : {}),
          strategy_skip: params?.strategySkip ?? 0,
          strategy_limit: params?.strategyLimit ?? 100,
          ...(params?.strategySearch ? { strategy_search: params.strategySearch } : {}),
          ...(params?.strategyVisibility ? { strategy_visibility: params.strategyVisibility } : {}),
          ...(params?.strategySource ? { strategy_source: params.strategySource } : {}),
        },
      }),
    ),

  getStrategy: async (requestId: string): Promise<StrategyRequest> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/strategy-requests/${requestId}`)),

  updateStrategy: async (requestId: string, payload: Partial<StrategyRequest>): Promise<StrategyRequest> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/strategy-requests/${requestId}`, payload)),

  deployStrategy: async (requestId: string) =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/${requestId}/deploy`)),

  deployStrategyWithPayload: async (requestId: string, payload: DeployStrategyRequestPayload) =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/${requestId}/deploy`, payload)),

  createStrategyWorkspace: async (requestId: string): Promise<{ request: StrategyRequest; strategy: ImplementedStrategy }> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/${requestId}/workspace`)),

  publishStrategy: async (requestId: string) =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/${requestId}/publish`)),

  publishStrategyWithPayload: async (requestId: string, payload: DeployStrategyRequestPayload) =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/${requestId}/publish`, payload)),


  validateAdminStrategyById: async (strategyId: string, payload?: {
    instrument_id?: number;
    timeframe?: string;
    start_date?: string;
    end_date?: string;
    capital?: number;
  }): Promise<any> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/strategies/${strategyId}/validate`, payload || {}, { timeout: HEAVY_API_TIMEOUT_MS })),


  getAdminStrategyById: async (strategyId: string): Promise<ImplementedStrategy> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/strategy-requests/strategies/${strategyId}`)),

  listAdminStrategyVersions: async (strategyId: string): Promise<{ items: StrategyVersion[]; current_hash?: string; workflow?: StrategyWorkflowStatus }> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/strategy-requests/strategies/${strategyId}/versions`)),

  rollbackAdminStrategyVersion: async (strategyId: string, versionId: string): Promise<ImplementedStrategy> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/strategies/${strategyId}/rollback/${versionId}`)),

  listAdminStrategyPresets: async (): Promise<{ items: StrategyPreset[] }> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/strategy-requests/strategy-presets`)),


  listStrategyRuntimePresets: async (strategyId: string): Promise<{ items: StrategyRuntimePreset[] }> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/strategies/${strategyId}/runtime-presets`)),

  createStrategyRuntimePreset: async (strategyId: string, payload: Partial<StrategyRuntimePreset>): Promise<StrategyRuntimePreset> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategies/${strategyId}/runtime-presets`, payload)),

  updateStrategyRuntimePreset: async (presetId: string, payload: Partial<StrategyRuntimePreset>): Promise<StrategyRuntimePreset> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/strategy-runtime-presets/${presetId}`, payload)),

  deactivateStrategyRuntimePreset: async (presetId: string): Promise<StrategyRuntimePreset> =>
    unwrap(await axiosInstance.delete(`/api/v1/admin/strategy-runtime-presets/${presetId}`)),

  makeStrategyRuntimePresetDefault: async (presetId: string): Promise<StrategyRuntimePreset> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-runtime-presets/${presetId}/make-default`)),

  runAdminStrategySandboxBacktest: async (
    strategyId: string,
    payload: { instrument_id: number; timeframe: string; start_date: string; end_date: string; capital?: number; runtime_config?: Record<string, any> },
    onUpdate?: (job: { jobId: string; status: string; progress: number; message: string }) => void,
  ): Promise<AdminStrategySandboxResult> => {
    const queued = unwrap<any>(await axiosInstance.post(
      `/api/v1/admin/strategy-requests/strategies/${strategyId}/sandbox-backtest`,
      payload,
      { timeout: HEAVY_API_TIMEOUT_MS },
    ));

    return pollSandboxJob<AdminStrategySandboxResult>(queued, async (jobId) => {
      const response = await axiosInstance.get(`/api/v1/jobs/${jobId}`, { timeout: POLLING_API_TIMEOUT_MS });
      return response.data;
    }, { onUpdate });
  },

  getAdminBacktestEngineSource: async (): Promise<AdminBacktestEngineSource> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/backtest-engine/source`)),

  updateAdminBacktestEngineSource: async (source_code: string): Promise<AdminBacktestEngineSource> =>
    unwrap(await axiosInstance.put(`/api/v1/admin/backtest-engine/source`, { source_code })),

  listAdminStrategies: async (params?: {
    skip?: number;
    limit?: number;
    search?: string;
    visibility?: StrategyVisibility | "";
    source?: "MANUAL" | "REQUESTED" | "";
  }): Promise<StrategyListResponse> =>
    unwrap(
      await axiosInstance.get("/api/v1/admin/strategy-requests/strategies", {
        params: {
          skip: params?.skip ?? 0,
          limit: params?.limit ?? 20,
          ...(params?.search ? { search: params.search } : {}),
          ...(params?.visibility ? { visibility: params.visibility } : {}),
          ...(params?.source ? { source: params.source } : {}),
        },
      }),
    ),

  createAdminStrategy: async (payload: AdminStrategyCreatePayload): Promise<ImplementedStrategy> =>
    unwrap(await axiosInstance.post("/api/v1/admin/strategy-requests/strategies", payload)),

  listAdminStrategyAssets: async (strategyId: string): Promise<{ items: StrategyAttachment[] }> =>
    unwrap(await axiosInstance.get(`/api/v1/admin/strategy-requests/strategies/${strategyId}/assets`)),

  uploadAdminStrategyAssets: async (strategyId: string, files: File[], options?: { captions?: string[]; is_public?: boolean }): Promise<{ items: StrategyAttachment[] }> => {
    const formData = new FormData();
    files.forEach((file) => formData.append("files", file));
    (options?.captions || []).forEach((caption) => formData.append("captions", caption));
    if (typeof options?.is_public === "boolean") formData.append("is_public", String(options.is_public));
    return unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/strategies/${strategyId}/assets`, formData));
  },

  updateAdminStrategyAsset: async (strategyId: string, assetId: string, payload: Partial<StrategyAttachment>): Promise<StrategyAttachment> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/strategy-requests/strategies/${strategyId}/assets/${assetId}`, payload)),

  deleteAdminStrategyAsset: async (strategyId: string, assetId: string): Promise<{ id: string }> =>
    unwrap(await axiosInstance.delete(`/api/v1/admin/strategy-requests/strategies/${strategyId}/assets/${assetId}`)),

  reorderAdminStrategyAssets: async (strategyId: string, items: { id: string; sort_order: number }[]): Promise<{ items: StrategyAttachment[] }> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/strategies/${strategyId}/assets/reorder`, { items })),

  updateAdminStrategyById: async (strategyId: string, payload: AdminStrategyUpdatePayload): Promise<ImplementedStrategy> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/strategy-requests/strategies/${strategyId}`, payload)),

  deleteAdminStrategyById: async (strategyId: string): Promise<{
    id: string;
    deletion_mode: "DELETED" | "ARCHIVED";
    archived: boolean;
    released_request_count: number;
    preserved_references?: {
      normal_backtests?: number;
      funded_backtests?: number;
      deployments?: number;
      active_deployments?: number;
      live_signals?: number;
    };
  }> =>
    unwrap(await axiosInstance.delete(`/api/v1/admin/strategy-requests/strategies/${strategyId}`)),

  duplicateAdminStrategyById,

  publishAdminStrategyById: async (strategyId: string): Promise<ImplementedStrategy> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/strategies/${strategyId}/publish`)),

  deployPrivateAdminStrategyById: async (strategyId: string): Promise<ImplementedStrategy> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/strategies/${strategyId}/deploy-private`)),

  unpublishAdminStrategyById: async (strategyId: string): Promise<ImplementedStrategy> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategy-requests/strategies/${strategyId}/unpublish`)),

  updateAdminStrategyDeploymentGate: async (strategyId: string, payload: { is_deployable_paper?: boolean; is_deployable_demo?: boolean; is_live_approved?: boolean; reason?: string }): Promise<ImplementedStrategy> =>
    unwrap(await axiosInstance.post(`/api/v1/admin/strategies/${strategyId}/deployment-gate`, payload)),

  getMarketDataCatalog: async (): Promise<AdminMarketDataCatalog> =>
    unwrap(await axiosInstance.get("/api/v1/admin/market-data/catalog")),

  getMarketDataDatasets: async (params?: {
    page?: number;
    page_size?: number;
    search?: string;
    instrument_id?: number;
    timeframe?: string;
    freshness_status?: MarketDataFreshnessStatus;
    stale_after_hours?: number;
  }): Promise<AdminMarketDataDatasetListResponse> =>
    unwrap(
      await axiosInstance.get("/api/v1/admin/market-data/datasets", {
        params: {
          page: params?.page ?? 1,
          page_size: params?.page_size ?? 20,
          ...(params?.search ? { search: params.search } : {}),
          ...(params?.instrument_id ? { instrument_id: params.instrument_id } : {}),
          ...(params?.timeframe ? { timeframe: params.timeframe } : {}),
          ...(params?.freshness_status ? { freshness_status: params.freshness_status } : {}),
          ...(params?.stale_after_hours ? { stale_after_hours: params.stale_after_hours } : {}),
        },
      }),
    ),

  getMarketDataJobs: async (params?: {
    page?: number;
    page_size?: number;
    status?: string;
    failed_only?: boolean;
    has_invalid?: boolean;
    search?: string;
    job_type?: "market_data_import" | "market_data_upload" | "market_data_refresh";
  }): Promise<AdminMarketDataJobListResponse> =>
    unwrap(
      await axiosInstance.get("/api/v1/admin/market-data/jobs", {
        params: {
          page: params?.page ?? 1,
          page_size: params?.page_size ?? 20,
          ...(params?.status ? { status: params.status } : {}),
          ...(params?.failed_only !== undefined ? { failed_only: params.failed_only } : {}),
          ...(params?.has_invalid !== undefined ? { has_invalid: params.has_invalid } : {}),
          ...(params?.search ? { search: params.search } : {}),
          ...(params?.job_type ? { job_type: params.job_type } : {}),
        },
      }),
    ),

  triggerMarketDataImport: async (payload: AdminMarketDataImportPayload): Promise<AdminMarketDataJobEnqueueResponse> =>
    unwrap(await axiosInstance.post("/api/v1/admin/market-data/hooks/import", payload)),

  triggerMarketDataUpload: async (payload: AdminMarketDataImportPayload): Promise<AdminMarketDataJobEnqueueResponse> =>
    unwrap(await axiosInstance.post("/api/v1/admin/market-data/hooks/upload", payload)),

  triggerMarketDataRefresh: async (payload: AdminMarketDataRefreshPayload): Promise<AdminMarketDataJobEnqueueResponse> =>
    unwrap(await axiosInstance.post("/api/v1/admin/market-data/hooks/refresh", payload)),

  fetchMarketDataPreview: async (payload: AdminMarketDataFetchPayload): Promise<AdminMarketDataFetchResponse> =>
    unwrap(await axiosInstance.post("/api/v1/admin/market-data/fetch-preview", payload, { timeout: HEAVY_API_TIMEOUT_MS })),

  fetchMarketDataImport: async (payload: AdminMarketDataFetchPayload): Promise<AdminMarketDataFetchResponse> =>
    unwrap(await axiosInstance.post("/api/v1/admin/market-data/fetch-import", payload, { timeout: HEAVY_API_TIMEOUT_MS })),

  refreshMissingMarketData: async (payload: AdminMarketDataRefreshMissingPayload): Promise<AdminMarketDataRefreshMissingResponse> =>
    unwrap(await axiosInstance.post("/api/v1/admin/market-data/refresh-missing", payload, { timeout: HEAVY_API_TIMEOUT_MS })),

  uploadMarketDataCsv: async (payload: AdminMarketDataCsvUploadPayload): Promise<AdminMarketDataCsvUploadResponse> => {
    const formData = new FormData();
    formData.append("instrument_id", String(payload.instrument_id));
    formData.append("timeframe", payload.timeframe);
    formData.append("source", payload.source || "CSV");
    formData.append("dry_run", String(Boolean(payload.dry_run)));
    formData.append("file", payload.file);
    return unwrap(
      await axiosInstance.post("/api/v1/admin/market-data/upload-csv", formData, {
        headers: { "Content-Type": "multipart/form-data" },
        timeout: HEAVY_API_TIMEOUT_MS,
      }),
    );
  },



  getCreditRules: async (search?: string): Promise<AdminCreditRuleListResponse> =>
    unwrap(await axiosInstance.get("/api/v1/admin/credit-rules", { params: { ...(search ? { search } : {}) } })),

  createCreditRule: async (payload: AdminCreditRulePayload): Promise<AdminCreditRule> =>
    unwrap(await axiosInstance.post("/api/v1/admin/credit-rules", payload)),

  updateCreditRule: async (ruleId: string, payload: AdminCreditRulePayload): Promise<AdminCreditRule> =>
    unwrap(await axiosInstance.put(`/api/v1/admin/credit-rules/${ruleId}`, payload)),

  toggleCreditRule: async (ruleId: string, is_active: boolean): Promise<AdminCreditRule> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/credit-rules/${ruleId}/status`, { is_active })),

  getCoupons: async (search?: string): Promise<AdminCouponListResponse> =>
    unwrap(await axiosInstance.get("/api/v1/admin/coupons", { params: { ...(search ? { search } : {}) } })),

  createCoupon: async (payload: AdminCouponPayload): Promise<AdminCoupon> =>
    unwrap(await axiosInstance.post("/api/v1/admin/coupons", payload)),

  updateCoupon: async (couponId: string, payload: Partial<AdminCouponPayload>): Promise<AdminCoupon> =>
    unwrap(await axiosInstance.put(`/api/v1/admin/coupons/${couponId}`, payload)),

  toggleCoupon: async (couponId: string, is_active: boolean): Promise<AdminCoupon> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/coupons/${couponId}/status`, { is_active })),

  getPricingPlans: async (): Promise<AdminPricingPlan[]> =>
    unwrap(await axiosInstance.get("/api/v1/admin/pricing/plans")),

  createPricingPlan: async (payload: AdminPricingPlanPayload): Promise<AdminPricingPlan> =>
    unwrap(await axiosInstance.post("/api/v1/admin/pricing/plans", payload)),

  updatePricingPlan: async (
    planId: string,
    payload: Partial<AdminPricingPlanPayload>,
  ): Promise<AdminPricingPlan> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/pricing/plans/${planId}`, payload)),

  togglePricingPlan: async (planId: string, is_active: boolean): Promise<AdminPricingPlan> =>
    unwrap(await axiosInstance.patch(`/api/v1/admin/pricing/plans/${planId}`, { is_active })),


};

// Isolated market-data history feeds: admin only. Does not touch live candle endpoints.
export interface MarketHistoryAccount {
  id: string; provider: string; label: string; user: string; mode: string; status: string;
  subaccounts: { id: string; label: string; environment: string }[];
  history_supported: boolean; capability: string;
}
export interface MarketHistoryBrokerSymbol { symbol: string; symbol_id?: string; description?: string; }
export interface MarketHistoryConfig {
  id: string; broker_account_id: string; provider: string; subaccount_id: string;
  instrument_id: number; broker_symbol: string; timeframe: string;
  enabled: boolean; is_primary: boolean; publish_approved: boolean; is_archived?: boolean;
  initial_start?: string | null; last_candle?: string | null; expected_last_closed_utc?: string | null;
  source_count?: number; source_first?: string | null;
  checkpoint?: string | null; last_status: string; last_error?: string | null;
  last_synced_at?: string | null;
}
export interface MarketHistoryVerification {
  feed_id: string; provider: string; broker_symbol: string; instrument_id: number; timeframe: string;
  source: {table: string; count: number; first: string | null; last: string | null};
  canonical: {table: string; count: number; first: string | null; last: string | null};
  is_primary: boolean; publish_approved: boolean;
  last_run_status: string | null; last_run_dry_run: boolean | null;
  latest_candles: Array<{timestamp: string; open: string; high: string; low: string; close: string; volume: string}>;
  note: string;
}
export interface MarketHistoryRun {
  id: string; config_id: string; status: string; scheduled_date?: string | null;
  started_at?: string | null; finished_at?: string | null;
  last_before?: string | null; last_after?: string | null;
  fetched: number; inserted: number; updated?: number; invalid: number; skipped: number; error?: string | null;
}
const unboxHistory = <T>(response: any): T => response?.data?.success ? response.data.data as T : response.data as T;
const historyBase = "/api/v1/admin/market-data/auto-sync";
export const marketHistoryApi = {
  overview: async () => unboxHistory<{ feature_enabled: boolean; enabled_count: number; config_count: number; archived_count?: number; paused_inactive_count?: number; failed_count?: number; stale_run_count?: number; run_lease_hours?: number; next_scheduled_at: string; timezone: string; local_time?: string; note: string }>(await axiosInstance.get(`${historyBase}/overview`)),
  accounts: async (page = 1, search = "", page_size = 30) => unboxHistory<{ items: MarketHistoryAccount[]; total: number; page: number; page_size: number }>(await axiosInstance.get(`${historyBase}/accounts`, { params: { page, search, page_size } })),
  symbols: async (accountId: string, subaccount_id: string) => unboxHistory<{ items: MarketHistoryBrokerSymbol[]; total: number; provider: string }>(await axiosInstance.get(`${historyBase}/accounts/${accountId}/symbols`, {params:{subaccount_id}, timeout: 45000})),
  verify: async (id: string) => unboxHistory<MarketHistoryVerification>(await axiosInstance.get(`${historyBase}/configs/${id}/verification`)),
  configs: async (page = 1, include_archived = false) => unboxHistory<{ items: MarketHistoryConfig[]; total: number; page: number; page_size: number }>(await axiosInstance.get(`${historyBase}/configs`, { params: { page, include_archived } })),
  runs: async (page = 1) => unboxHistory<{ items: MarketHistoryRun[]; total: number; page: number }>(await axiosInstance.get(`${historyBase}/runs`, { params: { page } })),
  create: async (data: { broker_account_id: string; subaccount_id: string; instrument_id: number; broker_symbol: string; timeframe: string; initial_start?: string | null; enabled?: boolean }) => unboxHistory<MarketHistoryConfig>(await axiosInstance.post(`${historyBase}/configs`, data)),
  edit: async (id: string, data: { enabled?: boolean; initial_start?: string | null; broker_symbol?: string }) => unboxHistory<MarketHistoryConfig>(await axiosInstance.patch(`${historyBase}/configs/${id}`, data)),
  disable: async (id: string) => unboxHistory<any>(await axiosInstance.delete(`${historyBase}/configs/${id}`)),
  canonicalSource: async (instrument_id: number, timeframe: string) => unboxHistory<{ feed: MarketHistoryConfig | null }>(await axiosInstance.get(`${historyBase}/canonical-source`, {params: {instrument_id, timeframe}})),
  publishPreview: async (id: string) => unboxHistory<{ source_rows: number; overlapping_rows: number; missing_rows: number; different_ohlc_overlaps_preserved: number; source_first?: string | null; source_last?: string | null; mode: string; overwrites: number }>(await axiosInstance.get(`${historyBase}/configs/${id}/publish-preview`)),
  publishMissing: async (id: string) => unboxHistory<{status: string; run_id: string; publish_approved: boolean; mode: string; overwrites: number}>(await axiosInstance.post(`${historyBase}/configs/${id}/publish-missing`, {confirm_insert_missing_only: true})),
  archive: async (id: string) => unboxHistory<{status: string; note: string}>(await axiosInstance.post(`${historyBase}/configs/${id}/archive`)),
  restore: async (id: string) => unboxHistory<MarketHistoryConfig & {status: string; note: string}>(await axiosInstance.post(`${historyBase}/configs/${id}/restore`)),
  primary: async (id: string) => unboxHistory<{ publish_approved: boolean; note: string }>(await axiosInstance.post(`${historyBase}/configs/${id}/primary`)),
  run: async (id: string, bootstrap_days = 7) => unboxHistory<{ status: string; run_id: string; bootstrap_days?: number | null }>(await axiosInstance.post(`${historyBase}/configs/${id}/run-now`, { bootstrap_days })),
  manual: async (id: string, start_date: string, end_date: string, dry_run: boolean) => unboxHistory<{ status: string; run_id: string; dry_run: boolean }>(await axiosInstance.post(`${historyBase}/configs/${id}/manual-fetch`, { start_date, end_date, dry_run })),
};

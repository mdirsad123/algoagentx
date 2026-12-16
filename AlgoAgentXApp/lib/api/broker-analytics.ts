import axiosInstance from "@/lib/axios";
import type { BrokerFinancialView, FundedDailyView } from "@/types/live-trading";

/** Account overview data. Every call here reads our database only; only startSync leads to a broker read. */

type Money = number | null;

export type BrokerSyncStatus = {
  status: "NEVER" | "IDLE" | "QUEUED" | "RUNNING" | "SUCCESS" | "FAILED" | "SKIPPED";
  active: boolean;
  last_synced_at: string | null;
  last_trigger: string | null;
  last_error: string | null;
  error_code: string | null;
  history_from: string | null;
  history_complete: boolean;
  cooldown_seconds: number;
  finished_at: string | null;
  started_at: string | null;
  queued_at: string | null;
  runner?: string;
};

export type AnalyticsFilters = { from?: string | null; to?: string | null; symbol?: string | null; side?: "LONG" | "SHORT" | null; tag?: string | null };

export type BreakdownRow = { key: string; pnl: Money; trades: number; wins: number; losses: number; win_rate: Money };
export type PeriodResult = { period: string; pnl: Money; trades: number } | null;

export type AccountTrade = {
  id: string;
  symbol: string | null;
  side: string | null;
  quantity: number | null;
  open_price: number | null;
  close_price: number | null;
  opened_at: string | null;
  closed_at: string;
  trade_date: string;
  gross_pnl: Money;
  commission: Money;
  swap: Money;
  net_pnl: Money;
  closes: number;
  outcome: "WIN" | "LOSS" | "BREAKEVEN";
  hold_seconds: number | null;
  note?: string | null;
  tags?: string[];
  account_id?: string | null;
  account_label?: string | null;
};

export type AccountStatistics = {
  summary: {
    net_pnl: Money; gross_pnl: Money; total_trades: number; winning_trades: number; losing_trades: number; breakeven_trades: number;
    win_rate: Money; profit_factor: Money; profit_factor_before_fees: Money; avg_win: Money; avg_loss: Money;
    avg_win_loss_ratio: Money; max_drawdown: Money;
  };
  pnl: { average_day: Money; average_trade: Money; average_winning_trade: Money; average_losing_trade: Money; average_winning_day: Money; average_losing_day: Money };
  activity: { total_trades: number; winning_trades: number; losing_trades: number; breakeven_trades: number; trading_days: number; winning_days: number; losing_days: number; trades_per_day: Money; average_hold_seconds: number | null };
  streaks: { longest_winning_trades: number; longest_losing_trades: number; longest_winning_days: number; longest_losing_days: number };
  costs: { commission: Money; swap: Money; total_fees: Money };
  best_worst: {
    trade: { best: AccountTrade | null; worst: AccountTrade | null };
    day: { best: PeriodResult; worst: PeriodResult };
    week: { best: PeriodResult; worst: PeriodResult };
    month: { best: PeriodResult; worst: PeriodResult };
  };
  breakdowns: { weekday: BreakdownRow[]; symbol: BreakdownRow[]; side: BreakdownRow[]; tag?: BreakdownRow[] };
  calendar: {
    days: { date: string; pnl: number; trades: number; wins: number; losses: number }[];
    weeks: { week_start: string; pnl: number; trades: number }[];
    months: { month: string; pnl: number; trades: number }[];
  };
  charts: { daily: { date: string; pnl: number; cumulative: number; trades: number }[] };
};

export type OpenPosition = { id: string; symbol: string | null; side: string | null; quantity: string | null; open_price: string | null; opened_at: string | null; unrealized_pnl: string | null };

export type FundedProgressView = {
  status: string;
  phase_number: number | null;
  phase_name: string | null;
  phase_started_at: string | null;
  initial_account_size: number | string | null;
  account_currency: string | null;
  target_required: boolean;
  profit_target_pct: number | string | null;
  target_metric: "EQUITY" | "BALANCE" | string | null;
  target_value: number | string | null;
  target_progress_pct: number | string | null;
  verified_balance: number | string | null;
  verified_equity: number | string | null;
  verified_at: string | null;
  trading_days: number | null;
  qualifying_days: number | null;
  qualifying_day_mode: string | null;
  minimum_qualifying_day_profit_pct: number | string | null;
  minimum_trading_days: number | null;
  days_needed: number | null;
  target_reached_at: string | null;
  pass_ready_at: string | null;
  passed_at: string | null;
  breached_at: string | null;
  breach_reason: string | null;
};

export type FundedLimitsView = FundedDailyView & { initial_account_size?: number | null; max_loss_allowance?: number | null; progress?: FundedProgressView | null };

export type AccountAnalytics = {
  account: { id: string; account_label: string; provider: string; status: string; mode: string; server_name?: string | null; financial?: BrokerFinancialView | null };
  supported: boolean;
  message?: string;
  sync: BrokerSyncStatus;
  funded: FundedLimitsView | null;
  filters: AnalyticsFilters;
  today?: { date: string; pnl: Money; trades: number; basis: string };
  symbols?: string[];
  tags?: string[];
  has_trades?: boolean;
  statistics?: AccountStatistics;
  open_positions?: { rows: OpenPosition[]; as_of: string | null };
  history?: { from: string | null; complete: boolean; time_basis: string };
};

export type CombinedAccountRow = {
  id: string; account_label: string; provider: string; status: string; currency: string;
  balance: Money; equity: Money; net_pnl: Money; total_trades: number; win_rate: Money; profit_factor: Money;
  max_drawdown: Money; last_synced_at: string | null;
};

export type CombinedAnalytics = Omit<AccountAnalytics, "sync" | "open_positions" | "history"> & {
  currency: string | null;
  currencies: string[];
  excluded_accounts: { id: string; account_label: string; currency: string }[];
  accounts: CombinedAccountRow[];
  accounts_in_currency: { id: string; account_label: string }[];
  last_synced_at: string | null;
};

export type CombinedScope = { currency?: string | null; accounts?: string[] | null };

export type TradesPage = { rows: AccountTrade[]; total: number; page: number; page_size: number };

type Envelope<T> = { success?: boolean; data?: T; message?: string };
const unwrap = <T,>(payload: Envelope<T> | T): T =>
  payload && typeof payload === "object" && "success" in (payload as Record<string, unknown>) ? ((payload as Envelope<T>).data as T) : (payload as T);

const params = (filters: AnalyticsFilters, extra: Record<string, unknown> = {}) => {
  const out: Record<string, unknown> = { ...extra };
  if (filters.from) out.from = filters.from;
  if (filters.to) out.to = filters.to;
  if (filters.symbol) out.symbol = filters.symbol;
  if (filters.side) out.side = filters.side;
  if (filters.tag) out.tag = filters.tag;
  return out;
};

const scopeParams = (scope: CombinedScope = {}) => {
  const out: Record<string, unknown> = {};
  if (scope.currency) out.currency = scope.currency;
  if (scope.accounts && scope.accounts.length) out.accounts = scope.accounts.join(",");
  return out;
};

/** Save a CSV response as a file in the browser. */
async function downloadCsv(url: string, query: Record<string, unknown>, fallbackName: string) {
  const response = await axiosInstance.get(url, { params: query, responseType: "blob", timeout: 60000 });
  const disposition = String(response.headers?.["content-disposition"] || "");
  const name = /filename="?([^";]+)"?/i.exec(disposition)?.[1] || fallbackName;
  const blob = response.data instanceof Blob ? response.data : new Blob([response.data], { type: "text/csv" });
  const href = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = href;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}

export const brokerAnalyticsApi = {
  async getAnalytics(accountId: string, filters: AnalyticsFilters = {}): Promise<AccountAnalytics> {
    const response = await axiosInstance.get<Envelope<AccountAnalytics>>(`/api/v1/broker-accounts/${accountId}/analytics`, { params: params(filters), timeout: 20000 });
    return unwrap(response.data);
  },

  async getTrades(accountId: string, filters: AnalyticsFilters = {}, page = 1, pageSize = 25): Promise<TradesPage> {
    const response = await axiosInstance.get<Envelope<TradesPage>>(`/api/v1/broker-accounts/${accountId}/trades`, { params: params(filters, { page, page_size: pageSize }), timeout: 20000 });
    return unwrap(response.data);
  },

  async getSyncStatus(accountId: string): Promise<BrokerSyncStatus> {
    const response = await axiosInstance.get<Envelope<BrokerSyncStatus>>(`/api/v1/broker-accounts/${accountId}/trades/sync`, { timeout: 10000 });
    return unwrap(response.data);
  },

  exportTrades(accountId: string, filters: AnalyticsFilters = {}) {
    return downloadCsv(`/api/v1/broker-accounts/${accountId}/trades/export`, params(filters), "trades.csv");
  },

  async saveJournal(accountId: string, tradeId: string, body: { note: string | null; tags: string[] }): Promise<{ trade_id: string; note: string | null; tags: string[] }> {
    const response = await axiosInstance.put(`/api/v1/broker-accounts/${accountId}/trades/${encodeURIComponent(tradeId)}/journal`, body, { timeout: 15000 });
    return unwrap(response.data);
  },

  async getJournalTags(): Promise<string[]> {
    const response = await axiosInstance.get<Envelope<string[]>>(`/api/v1/broker-accounts/journal/tags`, { timeout: 10000 });
    return unwrap(response.data) || [];
  },

  async getCombinedAnalytics(filters: AnalyticsFilters = {}, scope: CombinedScope = {}): Promise<CombinedAnalytics> {
    const response = await axiosInstance.get<Envelope<CombinedAnalytics>>(`/api/v1/broker-accounts/combined/analytics`, { params: params(filters, scopeParams(scope)), timeout: 30000 });
    return unwrap(response.data);
  },

  async getCombinedTrades(filters: AnalyticsFilters = {}, scope: CombinedScope = {}, page = 1, pageSize = 25): Promise<TradesPage> {
    const response = await axiosInstance.get<Envelope<TradesPage>>(`/api/v1/broker-accounts/combined/trades`, { params: params(filters, { ...scopeParams(scope), page, page_size: pageSize }), timeout: 30000 });
    return unwrap(response.data);
  },

  exportCombinedTrades(filters: AnalyticsFilters = {}, scope: CombinedScope = {}) {
    return downloadCsv(`/api/v1/broker-accounts/combined/trades/export`, params(filters, scopeParams(scope)), "all_accounts_trades.csv");
  },

  /** Sync button: queues one background sync and returns at once. */
  async startSync(accountId: string): Promise<BrokerSyncStatus> {
    const response = await axiosInstance.post<Envelope<BrokerSyncStatus>>(`/api/v1/broker-accounts/${accountId}/trades/sync`, undefined, { timeout: 15000 });
    return unwrap(response.data);
  },
};

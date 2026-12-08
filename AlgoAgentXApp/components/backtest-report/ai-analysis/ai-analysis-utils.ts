import type { BacktestAIAnalysisState, BacktestAIEvidenceValue, BacktestAISampleLevel } from "@/lib/api/backtests";
import { parseApiError } from "@/lib/api/error";

// ---------------------------------------------------------------- evidence labels

const FAMILY: Record<string, string> = {
  trades: "All trades",
  r: "R-multiple",
  side: "Side",
  exit: "Exit",
  hour_ist: "Entry hour",
  weekday: "Weekday",
  days: "Daily",
  month: "Month",
  months: "Months",
  metrics: "Report",
  settings: "Setting",
  context: "Context",
};

const PART: Record<string, string> = {
  long: "Long",
  short: "Short",
  unknown: "Unknown side",
  win_rate_pct: "Win rate",
  win_rate: "Win rate",
  net_pnl: "Net PnL",
  avg_pnl: "Avg PnL",
  profit_factor: "Profit factor",
  avg_r: "Avg R",
  trades: "Trades",
  count: "Count",
  wins: "Wins",
  losses: "Losses",
  breakeven: "Breakeven",
  gross_profit: "Gross profit",
  gross_loss: "Gross loss",
  expectancy: "Expectancy",
  avg_win: "Avg win",
  avg_loss: "Avg loss",
  largest_win: "Largest win",
  largest_loss: "Largest loss",
  payoff_ratio: "Payoff ratio",
  max_consecutive_wins: "Max win streak",
  max_consecutive_losses: "Max loss streak",
  max_drawdown_closed: "Closed-trade drawdown",
  max_drawdown_closed_pct: "Closed-trade drawdown",
  max_drawdown: "Max drawdown",
  avg_holding_minutes: "Avg holding time",
  median_holding_minutes: "Median holding time",
  trades_with_r: "Trades with R",
  avg: "Average",
  median: "Median",
  total: "Total",
  best: "Best",
  worst: "Worst",
  best_date: "Best day",
  best_pnl: "Best day PnL",
  worst_date: "Worst day",
  worst_pnl: "Worst day PnL",
  profitable: "Profitable",
  losing: "Losing",
  max_consecutive_losing_days: "Max losing-day streak",
  max_trades_per_day: "Max trades per day",
  pnl_stdev: "PnL std. dev.",
  sharpe_ratio: "Sharpe",
  sortino_ratio: "Sortino",
  calmar_ratio: "Calmar",
  return_pct: "Return",
  net_profit: "Net profit",
  initial_capital: "Initial capital",
  final_capital: "Final capital",
  total_trades: "Total trades",
  winning_trades: "Winning trades",
  losing_trades: "Losing trades",
  sl_tp: "SL/TP",
  trade_management: "Trade mgmt",
  strategy_params: "Strategy params",
  le_minus_1: "≤ −1R",
  minus_1_to_0: "−1R to 0R",
  "0_to_1": "0R to 1R",
  "1_to_2": "1R to 2R",
  ge_2: "≥ 2R",
};

const humanize = (part: string) => {
  const text = part.replace(/_/g, " ").trim();
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : part;
};

/** Readable label for a fact key such as ``side.short.win_rate_pct`` → "Side · Short · Win rate". */
export function metricLabel(key: string): string {
  const parts = key.split(".");
  const [family, ...rest] = parts;
  const labels = rest.map((part, index) => {
    if (family === "hour_ist" && index === 0) return `${part}:00 IST`;
    if (family === "r" && part === "bucket") return "Bucket";
    if (family === "exit" && index === 0) return part.replace(/_/g, " ");
    if (family === "month" && index === 0) return part;
    return PART[part] ?? humanize(part);
  });
  return [FAMILY[family] ?? humanize(family), ...labels].join(" · ");
}

const MONEY_FIELDS = new Set([
  "net_pnl", "avg_pnl", "gross_profit", "gross_loss", "expectancy", "avg_win", "avg_loss", "largest_win", "largest_loss",
  "max_drawdown_closed", "best_pnl", "worst_pnl", "pnl_stdev", "initial_capital", "final_capital", "net_profit",
]);

const numberText = (value: number, digits = 2) =>
  value.toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: 0 });

/** Formats a cited value with the right unit (%, currency, R, minutes). */
export function formatEvidenceValue(key: string, value: BacktestAIEvidenceValue, currencySymbol?: string | null): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "On" : "Off";
  if (typeof value === "string") return value;
  const parts = key.split(".");
  const family = parts[0];
  const field = parts[parts.length - 1];
  if (family === "settings") return numberText(value, 4);
  if (field.endsWith("_pct") || field === "win_rate") return `${numberText(value)}%`;
  if (field.endsWith("_minutes")) return `${numberText(value, 1)} min`;
  if ((family === "r" && parts[1] !== "bucket" && field !== "trades_with_r") || field === "avg_r") return `${numberText(value, 3)}R`;
  if (MONEY_FIELDS.has(field)) {
    const sign = value < 0 ? "−" : "";
    return `${sign}${currencySymbol || ""}${numberText(Math.abs(value))}`;
  }
  return numberText(value, 3);
}

// ---------------------------------------------------------------- availability & errors

export const SAMPLE_LABEL: Record<BacktestAISampleLevel, string> = {
  too_small: "Too few trades",
  insufficient: "Insufficient sample",
  limited: "Limited sample",
  adequate: "Adequate sample",
};

export type AIBlockerKind = "upgrade" | "quota" | "not_eligible" | "disabled" | "provider";

export type AIBlocker = {
  title: string;
  message: string;
  action?: { label: string; href: string };
  kind?: AIBlockerKind;
};

/** Reset instant as a UTC calendar date, e.g. "1 Jan 2027". */
export function formatResetDate(value?: string | null): string {
  if (!value) return "the start of next month";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "the start of next month";
  return new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }).format(date);
}

const planName = (code?: string | null) => (code ? code.charAt(0) + code.slice(1).toLowerCase() : "your");

export function upgradeAction(upgrade?: { plan_code: string; limit: number } | null) {
  return upgrade
    ? { label: `Upgrade to ${planName(upgrade.plan_code)} (${upgrade.limit}/month)`, href: "/pricing" }
    : { label: "View plans", href: "/pricing" };
}

/** Message for a user whose plan does not include the feature, by server-provided reason. */
export function accessMessage(reason?: string | null, plan?: string | null): { title: string; message: string } {
  switch (reason) {
    case "SUBSCRIPTION_EXPIRED":
      return { title: "Your subscription has expired", message: "Renew a paid plan to generate new AI analyses. Saved analyses stay available." };
    case "SUBSCRIPTION_CANCELLED":
      return { title: "Your subscription was cancelled", message: "Choose a paid plan to generate new AI analyses. Saved analyses stay available." };
    case "SUBSCRIPTION_INACTIVE":
      return { title: "Your subscription is not active", message: "Choose a paid plan to generate new AI analyses. Saved analyses stay available." };
    default:
      return {
        title: "AI Analysis is a paid-plan feature",
        message: `AI Backtest Analysis isn't included in the ${planName(plan || "FREE")} plan. It's available on paid plans with a monthly allowance.`,
      };
  }
}

/** Why a new analysis cannot be generated right now (null = it can). Purely from the server state. */
export function generationBlocker(state: BacktestAIAnalysisState | null): AIBlocker | null {
  if (!state) return null;
  const { feature, eligibility } = state;
  if (!feature.enabled) {
    return { kind: "disabled", title: "AI analysis is currently unavailable", message: "Backtest AI analysis has been turned off. Please check back later." };
  }
  if (!feature.access) {
    return { kind: "upgrade", ...accessMessage(feature.reason, feature.current_plan), action: upgradeAction(feature.recommended_upgrade) };
  }
  if (!eligibility.eligible) {
    return { kind: "not_eligible", title: "Not eligible for AI analysis", message: eligibility.reason?.message || "This backtest cannot be analysed." };
  }
  if (!feature.provider_available) {
    return { kind: "provider", title: "AI service unavailable", message: "No AI provider is available right now. Please try again later." };
  }
  if (feature.remaining <= 0 && !feature.overage_available) {
    return {
      kind: "quota",
      title: "Monthly AI analysis limit reached",
      message: `You've used all ${feature.limit} analyses included in your ${planName(feature.current_plan)} plan this month. Your allowance resets on ${formatResetDate(feature.resets_at)} (UTC).`,
      action: upgradeAction(feature.recommended_upgrade),
    };
  }
  return null;
}

export type AIRequestErrorKind =
  | "credits" | "plan" | "quota" | "rate_limited" | "unavailable" | "invalid_output"
  | "not_eligible" | "in_progress" | "too_large" | "not_found" | "network" | "unknown";

export type AIRequestError = Omit<AIBlocker, "kind"> & { kind: AIRequestErrorKind; retryable: boolean };

/** Maps an API error from the generate/regenerate endpoints to a user-facing message. */
export function describeAIError(err: unknown): AIRequestError {
  const info = parseApiError(err);
  const code = info.code || "";
  const status = info.status;
  const serverMessage = info.message;
  if (code === "INSUFFICIENT_CREDITS" || status === 402) {
    return {
      kind: "credits", retryable: false, title: "Not enough credits",
      message: "This analysis requires credits under your current pricing. Top up and try again — you were not charged.",
      action: { label: "Buy credits", href: "/credits" },
    };
  }
  const detail = (info.raw?.detail ?? {}) as Record<string, any>;
  if (code === "AI_FEATURE_NOT_INCLUDED") {
    const { title } = accessMessage(detail.reason, detail.current_plan);
    return { kind: "plan", retryable: false, title, message: serverMessage, action: upgradeAction(detail.recommended_upgrade) };
  }
  if (code === "AI_MONTHLY_LIMIT" || code === "AI_DAILY_LIMIT") {
    const reset = code === "AI_MONTHLY_LIMIT" ? `on ${formatResetDate(detail.resets_at)} (UTC)` : "at 00:00 UTC";
    return {
      kind: "quota", retryable: false, title: "Monthly AI analysis limit reached",
      message: `${serverMessage} Your allowance resets ${reset}.`, action: upgradeAction(detail.recommended_upgrade),
    };
  }
  if (code === "AI_RATE_LIMITED") {
    return { kind: "rate_limited", retryable: false, title: "Too many attempts", message: `${serverMessage} This doesn't use your monthly allowance.` };
  }
  if (status === 429) {
    return { kind: "rate_limited", retryable: true, title: "Too many requests", message: "Please wait a moment and try again." };
  }
  if (code === "AI_ANALYSIS_IN_PROGRESS" || status === 409) {
    return { kind: "in_progress", retryable: false, title: "Analysis already running", message: "We'll show the result here as soon as it's ready." };
  }
  if (code === "AI_ANALYSIS_NOT_ELIGIBLE" || status === 422) {
    return { kind: "not_eligible", retryable: false, title: "Not eligible for AI analysis", message: serverMessage };
  }
  if (code === "AI_ANALYSIS_INVALID_OUTPUT" || status === 502) {
    return {
      kind: "invalid_output", retryable: true, title: "Analysis could not be verified",
      message: "The AI response didn't match your backtest data, so it was discarded. You were not charged — please retry.",
    };
  }
  if (code === "AI_INPUT_TOO_LARGE" || status === 413) {
    return { kind: "too_large", retryable: false, title: "Backtest too large", message: "This backtest is too large for AI analysis." };
  }
  if (["AI_FEATURE_DISABLED", "AI_UNAVAILABLE", "AI_PROVIDER_UNAVAILABLE", "AI_BUSY"].includes(code) || status === 503) {
    return {
      kind: "unavailable", retryable: true, title: "AI service temporarily unavailable",
      message: code === "AI_FEATURE_DISABLED" ? serverMessage : "The AI service didn't respond. You were not charged — please try again shortly.",
    };
  }
  if (status === 404) {
    return { kind: "not_found", retryable: false, title: "Backtest not found", message: "This backtest is not available." };
  }
  if (!status) {
    return { kind: "network", retryable: true, title: "Connection problem", message: "We couldn't reach the server. Check your connection and retry." };
  }
  return { kind: "unknown", retryable: true, title: "AI analysis failed", message: serverMessage || "Something went wrong. Please retry." };
}

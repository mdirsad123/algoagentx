/** Today PnL presentation: never shows a missing broker value as 0, and states the day boundary. */
export interface TodayPnlMetrics {
  today_pnl?: number | string | null;
  today_realized_pnl?: number | string | null;
  today_unrealized_pnl?: number | string | null;
  today_fees?: number | string | null;
  broker_pnl_source?: string | null;
  pnl_day_boundary?: string | null;
  pnl_day_start?: string | null;
  today_pnl_unavailable_reason?: string | null;
  today_closed_trades?: number | null;
}

export function todayPnlAvailable(m?: TodayPnlMetrics | null): boolean {
  return !!m && m.today_pnl !== null && m.today_pnl !== undefined && m.today_pnl !== "" && m.broker_pnl_source !== "TRADELOCKER_UNAVAILABLE";
}

/** " • Today = from 2026-12-10 00:00 UTC (UTC day; broker timezone unknown)" style suffix. */
export function dayBoundaryText(m?: TodayPnlMetrics | null): string {
  const boundary = String(m?.pnl_day_boundary || "");
  const start = m?.pnl_day_start ? `${String(m.pnl_day_start).slice(0, 16).replace("T", " ")} UTC` : null;
  if (boundary.includes("UTC_FALLBACK") || boundary.includes("FALLBACK_UTC")) return ` • Today = UTC day${start ? ` from ${start}` : ""} (broker timezone unknown)`;
  if (boundary === "BROKER_TRADING_DAY") return " • Today = broker trading day";
  if (boundary) return ` • Today = ${boundary.split(":")[0]} day${start ? ` from ${start}` : ""}`;
  return "";
}

export function pnlSourceText(source?: string | null): string {
  if (source === "TRADELOCKER_CLOSED_TRADES") return "PnL source: TradeLocker closed trades today (net of commission & swap) + open floating PnL";
  if (source === "TRADELOCKER_UNAVAILABLE") return "PnL source: TradeLocker trade history unavailable — Today PnL not shown";
  if (source === "TRADELOCKER_ACCOUNT_STATE") return "PnL source: TradeLocker account state (broker trading day, net of fees)";
  if (source === "MT5_AGENT_POSITIONS_AND_DEALS") return "PnL source: MT5 broker positions + today deal history";
  if (source && source !== "LOCAL_DEPLOYMENT_RECORDS") return `PnL source: ${source}`;
  return "PnL source: local deployment records (not broker account PnL)";
}

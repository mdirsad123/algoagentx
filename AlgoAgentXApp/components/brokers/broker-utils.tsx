"use client";

import { Copy } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { BrokerAccount, BrokerProvider, MT5AgentStatus } from "@/types/live-trading";
import { formatDateTimeIST } from "@/lib/timezone";

/** Shared helpers of the Brokers list, Add Broker popup and account overview (moved from the old page). */

export const CRYPTO_CODES = new Set(["BINANCE", "BYBIT", "OKX"]);
export const CTRADER_CODES = new Set(["CTRADER", "CTRADER_API"]);
export const ANALYTICS_PROVIDERS = new Set(["TRADELOCKER", "MT5"]);

export type ActiveForm = null | "MT5" | "UPSTOX" | "CRYPTO" | "CTRADER" | "TRADELOCKER";

export function displayBrokerName(code?: string | null) {
  const value = String(code || "").toUpperCase();
  if (value === "UPSTOX") return "Upstox India";
  if (value === "TRADELOCKER") return "TradeLocker REST API";
  if (value === "MT5") return "MT5 Agent / MetaTrader 5";
  if (value === "CTRADER" || value === "CTRADER_API") return "cTrader Open API";
  if (value === "ANGEL_ONE") return "Angel One";
  if (value === "BINANCE") return "Binance";
  if (value === "BYBIT") return "Bybit";
  if (value === "OKX") return "OKX";
  if (value === "ZERODHA") return "Zerodha Kite";
  if (value === "DHAN") return "Dhan";
  if (value === "GROWW") return "Groww";
  return value || "Broker";
}

/** Short provider name for cards. */
export function providerShortName(code?: string | null) {
  const value = String(code || "").toUpperCase();
  if (value === "TRADELOCKER") return "TradeLocker";
  if (value === "MT5") return "MT5";
  if (CTRADER_CODES.has(value)) return "cTrader";
  if (value === "UPSTOX") return "Upstox";
  return displayBrokerName(value);
}

export const formatDate = (value?: string | null) => (value ? formatDateTimeIST(value) : "Not connected yet");
export const money = (value: unknown) => Number(value || 0).toLocaleString(undefined, { maximumFractionDigits: 2 });
export const optMoney = (value: unknown) => (value === null || value === undefined || value === "" ? "—" : money(value));
export const signedMoney = (value: unknown) =>
  value === null || value === undefined || value === "" ? "—" : `${Number(value) > 0 ? "+" : ""}${money(value)}`;
export const ageText = (seconds?: number | null) =>
  seconds == null ? "—" : seconds < 120 ? `${Math.round(seconds)}s ago` : seconds < 7200 ? `${Math.round(seconds / 60)}m ago` : seconds < 172800 ? `${Math.round(seconds / 3600)}h ago` : `${Math.round(seconds / 86400)}d ago`;

export const brokerCodeOf = (broker: BrokerAccount) => (broker.broker_code || broker.broker_name || "").toUpperCase();

export const statusOf = (broker: BrokerAccount, agent?: MT5AgentStatus | null) => {
  const code = brokerCodeOf(broker);
  if (code === "MT5" && agent?.status !== "CONNECTED" && broker.status === "CONNECTED") return "AGENT_OFFLINE";
  return String(broker.status || "DISCONNECTED").toUpperCase();
};

export function statusBadge(status: string) {
  const normalized = String(status || "DISCONNECTED").toUpperCase();
  if (normalized === "CONNECTED") return <Badge className="border-green-500/30 bg-green-500/20 text-green-100">Connected</Badge>;
  if (normalized === "PENDING_AUTH") return <Badge className="border-blue-500/30 bg-blue-500/20 text-blue-100">Pending Auth</Badge>;
  if (normalized === "PENDING_ACCOUNT_SYNC") return <Badge className="border-blue-500/30 bg-blue-500/20 text-blue-100">Sync Required</Badge>;
  if (normalized === "AGENT_OFFLINE") return <Badge className="border-orange-500/30 bg-orange-500/20 text-orange-100">Agent Offline</Badge>;
  if (normalized === "COMING_SOON") return <Badge className="border-white/20 bg-white/10 text-purple-100">Coming Soon</Badge>;
  if (normalized === "ERROR") return <Badge className="border-yellow-500/30 bg-yellow-500/20 text-yellow-100">Error</Badge>;
  return <Badge className="border-red-500/30 bg-red-500/20 text-red-100">Disconnected</Badge>;
}

/** Small coloured dot + label used on the cards. */
export function StatusDot({ status }: { status: string }) {
  const normalized = String(status || "DISCONNECTED").toUpperCase();
  const tone = normalized === "CONNECTED" ? "bg-emerald-400" : normalized === "AGENT_OFFLINE" ? "bg-orange-400" : normalized === "ERROR" ? "bg-yellow-400" : normalized.startsWith("PENDING") ? "bg-blue-400" : "bg-rose-400";
  const label = normalized === "AGENT_OFFLINE" ? "Agent offline" : normalized === "PENDING_AUTH" ? "Pending auth" : normalized === "PENDING_ACCOUNT_SYNC" ? "Sync required" : normalized.charAt(0) + normalized.slice(1).toLowerCase();
  return (
    <span className="inline-flex items-center gap-1.5 text-xs text-purple-100">
      <span className={`h-2 w-2 rounded-full ${tone}`} aria-hidden />
      {label}
    </span>
  );
}

export function agentStatusBadge(agent?: MT5AgentStatus | null) {
  return agent?.status === "CONNECTED" ? (
    <Badge className="border-green-500/30 bg-green-500/20 text-green-100">Agent Connected</Badge>
  ) : (
    <Badge className="border-orange-500/30 bg-orange-500/20 text-orange-100">Agent Disconnected</Badge>
  );
}

export function categoryTitle(provider: BrokerProvider) {
  const code = provider.code?.toUpperCase();
  if (CRYPTO_CODES.has(code)) return "Crypto API Broker";
  if (code === "MT5") return "MT5 Agent Broker";
  if (code === "TRADELOCKER") return "Cloud Forex Broker";
  if (CTRADER_CODES.has(code)) return "Cloud Forex Broker";
  return provider.broker_category || "Cloud Broker";
}

export function defaultCtraderOrderSymbol(broker: BrokerAccount) {
  const meta = (broker.metadata_json || {}) as any;
  const preview = Array.isArray(meta.ctrader_symbols_preview) ? meta.ctrader_symbols_preview : [];
  const first = preview.find((item: any) => item?.symbol_name || item?.trading_symbol || item?.symbol);
  return String(first?.symbol_name || first?.trading_symbol || first?.symbol || "EURUSD").toUpperCase();
}

export function isCtraderDemoSelected(selected: any, broker: BrokerAccount) {
  const mode = String(selected?.account_type || broker.mode || "DEMO").toUpperCase();
  return !mode.includes("LIVE") && mode !== "REAL";
}

/** Balance shown on a card: saved values only. null means unknown ("—"), never 0. */
export function cardBalance(broker: BrokerAccount, agent?: MT5AgentStatus | null): { value: number | null; currency: string; ageSeconds: number | null; stale: boolean } {
  const code = brokerCodeOf(broker);
  const meta = (broker.metadata_json || {}) as any;
  const last = (broker.last_connection_result as any) || meta.last_test || {};
  if (code === "UPSTOX") return { value: null, currency: "INR", ageSeconds: null, stale: false };
  if (CTRADER_CODES.has(code)) {
    const selected = meta.ctrader_selected_account;
    const value = selected?.balance;
    return { value: value === null || value === undefined || value === "" ? null : Number(value), currency: selected?.currency || "", ageSeconds: null, stale: false };
  }
  const fin = broker.financial;
  let raw: unknown = fin?.balance ?? last?.balance;
  if ((raw === null || raw === undefined || raw === "") && code === "MT5") raw = agent?.balance;
  const value = raw === null || raw === undefined || raw === "" ? null : Number(raw);
  const ageSeconds = fin?.snapshot_age_seconds ?? null;
  return { value: Number.isFinite(value as number) ? value : null, currency: fin?.currency || last?.currency || agent?.currency || "", ageSeconds, stale: ageSeconds != null && ageSeconds > 3600 };
}

export function formatAmount(value: number | null | undefined, currency = "", signed = false) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
  const n = Number(value);
  const text = Math.abs(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const sign = n < 0 ? "-" : signed && n > 0 ? "+" : "";
  const symbol = currency === "USD" ? "$" : currency === "EUR" ? "€" : currency === "GBP" ? "£" : currency === "INR" ? "₹" : "";
  return `${sign}${symbol}${text}${!symbol && currency ? ` ${currency}` : ""}`;
}

export function relativeTime(value?: string | null) {
  if (!value) return null;
  const at = new Date(value).getTime();
  if (!Number.isFinite(at)) return null;
  return ageText(Math.max(0, (Date.now() - at) / 1000));
}

export function AgentStatusPanel({ agent }: { agent?: MT5AgentStatus | null }) {
  return <div className="rounded-xl border border-white/10 bg-black/10 p-4 text-sm text-purple-100"><div className="mb-2 flex flex-wrap items-center gap-2"><span className="font-semibold text-white">Agent Status</span>{agentStatusBadge(agent)}</div><div className="grid grid-cols-1 gap-2 md:grid-cols-3"><span>Last heartbeat: {formatDate(agent?.last_heartbeat_at)}</span><span>Terminal: {agent?.terminal_status || "Waiting"}</span><span>Login: {agent?.mt5_account_login || "—"}</span><span>Balance: {money(agent?.balance)}</span><span>Equity: {money(agent?.equity)}</span><span>Currency: {agent?.currency || "—"}</span></div></div>;
}

export function TokenPanel({ token, onCopy }: { token: string; onCopy: () => void }) {
  return <div className="rounded-xl border border-yellow-400/30 bg-yellow-500/10 p-4 text-sm text-yellow-100"><div className="font-semibold text-white">Copy this Agent Token now. It is shown only once.</div><div className="mt-2 flex flex-col gap-2 md:flex-row md:items-center"><code className="min-w-0 flex-1 overflow-auto rounded-lg bg-black/30 px-3 py-2 text-xs text-yellow-50">{token}</code><Button type="button" onClick={onCopy} className="gap-2 bg-white/10 text-white hover:bg-white/15"><Copy className="h-4 w-4" /> Copy Agent Token</Button></div></div>;
}

export async function copyText(text: string, showToast: (message: string, type?: any) => void, label = "Copied") {
  try { await navigator.clipboard.writeText(text); showToast(label, "success"); } catch { showToast("Copy failed. Please copy manually.", "error"); }
}

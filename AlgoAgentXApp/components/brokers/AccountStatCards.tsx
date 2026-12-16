"use client";

import type { ReactNode } from "react";
import type { AccountAnalytics } from "@/lib/api/broker-analytics";
import { formatAmount } from "./broker-utils";

const tone = (value: number | null | undefined) =>
  value == null ? "text-white" : value > 0 ? "text-emerald-300" : value < 0 ? "text-rose-300" : "text-white";

function Card({ label, value, hint, valueClass = "text-white", title }: { label: string; value: ReactNode; hint?: ReactNode; valueClass?: string; title?: string }) {
  return (
    <div className="min-w-0 rounded-2xl border border-white/10 bg-white/[0.04] p-4" title={title}>
      <p className="text-xs font-medium uppercase tracking-wide text-purple-200/80">{label}</p>
      <p className={`mt-1 truncate text-xl font-bold sm:text-2xl ${valueClass}`}>{value}</p>
      {hint ? <p className="mt-0.5 truncate text-xs text-purple-200/70">{hint}</p> : null}
    </div>
  );
}

const num = (value: unknown) => (value === null || value === undefined || value === "" ? null : Number(value));

/** A. Top cards. Balance, equity and today P&L are the latest saved values (never filtered). */
export function AccountStatCards({ data }: { data: Pick<AccountAnalytics, "account" | "statistics" | "today"> }) {
  const fin = data.account.financial || {};
  const currency = String(fin.currency || "");
  const s = data.statistics?.summary;
  const balance = num(fin.balance);
  const equity = num(fin.equity);
  const today = data.today;
  const winRate = s?.win_rate;
  const pf = s?.profit_factor;
  return (
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <Card label="Balance" value={formatAmount(balance, currency)} />
      <Card label="Net P&L" value={s ? formatAmount(s.net_pnl, currency, true) : "—"} valueClass={tone(s?.net_pnl)} hint={s ? `${s.total_trades} closed trade${s.total_trades === 1 ? "" : "s"}` : undefined} />
      <Card label="Win rate" value={winRate == null ? "—" : `${Number(winRate).toFixed(1)}%`} hint={s ? `${s.winning_trades}W / ${s.losing_trades}L${s.breakeven_trades ? ` / ${s.breakeven_trades}BE` : ""}` : undefined} />
      <Card
        label="Profit factor"
        value={pf == null ? "—" : Number(pf).toFixed(2)}
        hint={s?.profit_factor_before_fees != null ? `Before fees: ${Number(s.profit_factor_before_fees).toFixed(2)}` : pf == null && s?.total_trades ? "No losing trades" : undefined}
        title="Total of winning trades ÷ total of losing trades, after fees"
      />
      <Card label="Equity" value={formatAmount(equity, currency)} />
      <Card label="Today P&L" value={today ? formatAmount(today.pnl, currency, true) : "—"} valueClass={tone(today?.pnl)} hint={today ? `${today.trades} trade${today.trades === 1 ? "" : "s"} · as of last sync` : undefined} />
      <Card
        label="Avg win / avg loss"
        value={s?.avg_win_loss_ratio == null ? "—" : Number(s.avg_win_loss_ratio).toFixed(2)}
        hint={s ? `${formatAmount(s.avg_win, currency)} / ${formatAmount(s.avg_loss, currency)}` : undefined}
      />
      <Card label="Max drawdown" value={s?.max_drawdown == null ? "—" : formatAmount(-Math.abs(Number(s.max_drawdown)), currency)} valueClass={s && Number(s.max_drawdown) > 0 ? "text-rose-300" : "text-white"} hint="Closed trades only" />
    </div>
  );
}

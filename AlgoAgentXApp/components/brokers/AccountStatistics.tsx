"use client";

import type { ReactNode } from "react";
import type { AccountStatistics as Stats, BreakdownRow, PeriodResult } from "@/lib/api/broker-analytics";
import { formatAmount } from "./broker-utils";

const tone = (value: number | null | undefined) =>
  value == null ? "text-white" : value > 0 ? "text-emerald-300" : value < 0 ? "text-rose-300" : "text-white";

function Panel({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="min-w-0 rounded-2xl border border-white/10 bg-white/[0.04] p-4">
      <h3 className="mb-2 text-sm font-semibold text-white">{title}</h3>
      <dl className="space-y-1.5 text-sm">{children}</dl>
    </div>
  );
}

function Row({ label, value, valueClass = "text-white" }: { label: string; value: ReactNode; valueClass?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <dt className="truncate text-purple-200/80">{label}</dt>
      <dd className={`shrink-0 font-medium ${valueClass}`}>{value}</dd>
    </div>
  );
}

export function holdText(seconds: number | null | undefined) {
  if (seconds == null) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ${Math.round((seconds % 3600) / 60)}m`;
  return `${Math.floor(seconds / 86400)}d ${Math.round((seconds % 86400) / 3600)}h`;
}

function BreakdownTable({ title, rows, currency, empty = "No trades", className = "" }: { title: string; rows: BreakdownRow[]; currency: string; empty?: string; className?: string }) {
  return (
    <div className={`min-w-0 ${className} rounded-2xl border border-white/10 bg-white/[0.04] p-4`}>
      <h3 className="mb-2 text-sm font-semibold text-white">{title}</h3>
      {rows.length ? (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead><tr className="text-left text-xs uppercase tracking-wide text-purple-200/70"><th className="py-1 pr-2 font-medium" /><th className="py-1 pr-2 text-right font-medium">Trades</th><th className="py-1 pr-2 text-right font-medium">Win %</th><th className="py-1 text-right font-medium">P&amp;L</th></tr></thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.key} className="border-t border-white/5">
                  <td className="max-w-[12rem] truncate py-1.5 pr-2 text-white">{r.key}</td>
                  <td className="py-1.5 pr-2 text-right text-purple-100">{r.trades}</td>
                  <td className="py-1.5 pr-2 text-right text-purple-100">{r.win_rate == null ? "—" : `${Number(r.win_rate).toFixed(0)}%`}</td>
                  <td className={`py-1.5 text-right font-medium ${r.trades ? tone(r.pnl) : "text-purple-200/50"}`}>{r.trades ? formatAmount(r.pnl, currency, true) : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : <p className="text-sm text-purple-200/70">{empty}</p>}
    </div>
  );
}

function period(result: PeriodResult, currency: string) {
  return result ? <span><span className={tone(result.pnl)}>{formatAmount(result.pnl, currency, true)}</span> <span className="text-xs text-purple-200/70">{result.period}</span></span> : "—";
}

/** E. All statistics for the filtered closed trades. */
export function AccountStatistics({ stats, currency }: { stats: Stats; currency: string }) {
  const m = (value: number | null | undefined, signed = true) => formatAmount(value, currency, signed);
  const bw = stats.best_worst;
  const sideRows = stats.breakdowns.side.map((r) => ({ ...r, key: r.key === "LONG" ? "Long" : r.key === "SHORT" ? "Short" : "Unknown" }));
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <Panel title="P&L">
          <Row label="Average day" value={m(stats.pnl.average_day)} valueClass={tone(stats.pnl.average_day)} />
          <Row label="Average trade" value={m(stats.pnl.average_trade)} valueClass={tone(stats.pnl.average_trade)} />
          <Row label="Avg winning trade" value={m(stats.pnl.average_winning_trade)} valueClass="text-emerald-300" />
          <Row label="Avg losing trade" value={m(stats.pnl.average_losing_trade)} valueClass="text-rose-300" />
          <Row label="Avg winning day" value={m(stats.pnl.average_winning_day)} valueClass="text-emerald-300" />
          <Row label="Avg losing day" value={m(stats.pnl.average_losing_day)} valueClass="text-rose-300" />
        </Panel>
        <Panel title="Activity">
          <Row label="Total trades" value={stats.activity.total_trades} />
          <Row label="Winning / losing" value={`${stats.activity.winning_trades} / ${stats.activity.losing_trades}`} />
          <Row label="Breakeven" value={stats.activity.breakeven_trades} />
          <Row label="Trading days" value={stats.activity.trading_days} />
          <Row label="Trades per day" value={stats.activity.trades_per_day == null ? "—" : Number(stats.activity.trades_per_day).toFixed(2)} />
          <Row label="Average hold time" value={holdText(stats.activity.average_hold_seconds)} />
        </Panel>
        <Panel title="Streaks">
          <Row label="Longest win streak" value={`${stats.streaks.longest_winning_trades} trades`} valueClass="text-emerald-300" />
          <Row label="Longest loss streak" value={`${stats.streaks.longest_losing_trades} trades`} valueClass="text-rose-300" />
          <Row label="Winning days in a row" value={`${stats.streaks.longest_winning_days} days`} valueClass="text-emerald-300" />
          <Row label="Losing days in a row" value={`${stats.streaks.longest_losing_days} days`} valueClass="text-rose-300" />
        </Panel>
        <Panel title="Costs">
          <Row label="Commission" value={m(stats.costs.commission, false)} />
          <Row label="Swap" value={m(stats.costs.swap, false)} />
          <Row label="Total fees" value={m(stats.costs.total_fees, false)} />
          <Row label="Gross P&L (before fees)" value={m(stats.summary.gross_pnl)} valueClass={tone(stats.summary.gross_pnl)} />
        </Panel>
      </div>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <Panel title="Best / worst">
          <Row label="Best trade" value={bw.trade.best ? <span className={tone(bw.trade.best.net_pnl)}>{m(bw.trade.best.net_pnl)}</span> : "—"} />
          <Row label="Worst trade" value={bw.trade.worst ? <span className={tone(bw.trade.worst.net_pnl)}>{m(bw.trade.worst.net_pnl)}</span> : "—"} />
          <Row label="Best day" value={period(bw.day.best, currency)} />
          <Row label="Worst day" value={period(bw.day.worst, currency)} />
          <Row label="Best week" value={period(bw.week.best, currency)} />
          <Row label="Worst week" value={period(bw.week.worst, currency)} />
          <Row label="Best month" value={period(bw.month.best, currency)} />
          <Row label="Worst month" value={period(bw.month.worst, currency)} />
        </Panel>
        <BreakdownTable title="By weekday" rows={stats.breakdowns.weekday} currency={currency} />
        <BreakdownTable title="By symbol" rows={stats.breakdowns.symbol} currency={currency} />
        <BreakdownTable title="Long / short" rows={sideRows} currency={currency} />
        <BreakdownTable title="By tag" rows={stats.breakdowns.tag || []} currency={currency} className="sm:col-span-2 xl:col-span-4" empty="No tagged trades. Add tags from the trades table (journal button)." />
      </div>
    </div>
  );
}

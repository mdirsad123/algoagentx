"use client";

import { useState } from "react";
import { ChevronRight } from "lucide-react";
import type { FundedLimitsView } from "@/lib/api/broker-analytics";
import { formatDate, optMoney } from "./broker-utils";

const n = (value: unknown) => (value === null || value === undefined || value === "" ? null : Number(value));

function Bar({ label, left, total, currency }: { label: string; left: number | null; total: number | null; currency: string }) {
  const pct = left != null && total ? Math.max(0, Math.min(100, (left / total) * 100)) : null;
  const color = pct == null ? "bg-white/20" : pct > 50 ? "bg-emerald-400" : pct > 20 ? "bg-amber-400" : "bg-rose-500";
  return (
    <div className="min-w-0">
      <div className="flex items-baseline justify-between gap-2 text-sm">
        <span className="font-medium text-white">{label}</span>
        <span className="truncate text-purple-100">{optMoney(left)} {currency}{total ? <span className="text-purple-200/70"> of {optMoney(total)}</span> : null}</span>
      </div>
      <div className="mt-2 h-2.5 overflow-hidden rounded-full bg-white/10" role="progressbar" aria-label={label} aria-valuenow={pct ?? undefined} aria-valuemin={0} aria-valuemax={100}>
        <div className={`h-full rounded-full ${color}`} style={{ width: `${pct ?? 0}%` }} />
      </div>
    </div>
  );
}

/** B. Funded limits: two bars from the existing funded rule-day view, details on demand. */
export function FundedLimits({ daily, currency }: { daily: FundedLimitsView; currency: string }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="rounded-2xl border border-amber-300/20 bg-amber-400/5 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold text-white">Funded limits</h2>
        <span className="text-xs text-amber-100/80">Rule day {daily.rule_date} ({daily.status}) · resets {daily.daily_reset_time} {daily.rule_timezone}</span>
      </div>
      <div className="mt-3 grid grid-cols-1 gap-4 md:grid-cols-2">
        <Bar label="Daily loss left" left={n(daily.remaining_daily_capacity)} total={n(daily.daily_allowance)} currency={currency} />
        <Bar label="Max loss left" left={n(daily.remaining_max_capacity)} total={n(daily.max_loss_allowance)} currency={currency} />
      </div>
      <button type="button" onClick={() => setOpen(!open)} className="mt-3 inline-flex items-center gap-1 text-xs font-medium text-amber-100 hover:text-white">
        <ChevronRight className={`h-3.5 w-3.5 transition-transform ${open ? "rotate-90" : ""}`} /> More details
      </button>
      {open ? (
        <div className="mt-2 grid grid-cols-1 gap-2 text-sm text-amber-50 sm:grid-cols-2 lg:grid-cols-4">
          <span>Daily allowance: {optMoney(daily.daily_allowance)} {currency}</span>
          <span>Rule-day start equity: {optMoney(daily.rule_day_start_equity)}</span>
          <span>Rule-day loss: {optMoney(daily.rule_day_loss)}</span>
          <span>Daily floor: {optMoney(daily.entry_floor)}</span>
          <span>Floor source: {daily.floor_source === "BROKER_DAY_NET_PNL" ? "Broker day P&L" : daily.floor_source === "OBSERVED_RULE_DAY_BASELINE" ? "Rule-day baseline" : (daily.floor_source || "—")}</span>
          <span>Max DD floor: {optMoney(daily.max_loss_floor)}</span>
          <span>Rule day started: {formatDate(daily.rule_day_start_at)}</span>
          <span>Last verified: {formatDate(daily.last_verified_at)}</span>
          <p className="text-xs text-amber-100/70 sm:col-span-2 lg:col-span-4">The rule day is not the calendar day: it resets at {daily.daily_reset_time} {daily.rule_timezone}. The safety buffer and per-trade caps are applied per deployment.</p>
        </div>
      ) : null}
    </div>
  );
}

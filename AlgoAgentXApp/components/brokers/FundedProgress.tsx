"use client";

import { CheckCircle2, Target, XCircle } from "lucide-react";
import type { FundedProgressView } from "@/lib/api/broker-analytics";
import { fmtPct, fmtSignedPct, measuredForMetric, targetMetrics } from "@/lib/live/target-metrics";
import { formatAmount, formatDate } from "./broker-utils";

const num = (value: unknown) => (value === null || value === undefined || value === "" ? null : Number(value));
/** Rule percentages are saved as fractions (0.08 = 8%). */
const rulePct = (value: unknown) => { const v = num(value); return v === null ? null : v <= 1 ? v * 100 : v; };

const STATUS_TEXT: Record<string, string> = {
  ACTIVE: "In progress",
  PENDING_VERIFICATION: "Waiting for verification",
  PASS_READY: "Ready to pass",
  PASSED: "Passed",
  BREACHED: "Breached",
  CLOSED: "Closed",
};

export type FundedProgressSummary = {
  progressPct: number | null;
  accountReturnPct: number | null;
  profitRequired: number | null;
  reached: boolean;
  measured: number | null;
  targetPct: number | null;
  countedDays: number;
  minDays: number | null;
  daysNeeded: number | null;
  dayLabel: string;
};

/** Same formulas as the live funded page (lib/live/target-metrics), so both pages show the same numbers. */
export function summarizeFundedProgress(p: FundedProgressView): FundedProgressSummary {
  const measured = num(measuredForMetric(p.target_metric, p.verified_balance, p.verified_equity));
  const metrics = targetMetrics(p.initial_account_size, p.target_required ? p.target_value : null, measured);
  const qualifying = String(p.qualifying_day_mode || "").toUpperCase() === "MIN_PROFIT_DAY";
  const countedDays = Number((qualifying ? p.qualifying_days : p.trading_days) || 0);
  const minDays = p.minimum_trading_days == null ? null : Number(p.minimum_trading_days);
  return {
    ...metrics,
    measured,
    targetPct: rulePct(p.profit_target_pct),
    countedDays,
    minDays,
    daysNeeded: p.days_needed ?? (minDays == null ? null : Math.max(0, minDays - countedDays)),
    dayLabel: qualifying ? "Qualifying days" : "Trading days",
  };
}

function Tile({ label, value, hint, valueClass = "text-white" }: { label: string; value: string; hint?: string; valueClass?: string }) {
  return (
    <div className="min-w-0 rounded-xl border border-white/10 bg-white/[0.03] px-3 py-2">
      <p className="text-[11px] font-medium uppercase tracking-wide text-purple-200/70">{label}</p>
      <p className={`truncate text-lg font-bold ${valueClass}`}>{value}</p>
      {hint ? <p className="truncate text-xs text-purple-200/70">{hint}</p> : null}
    </div>
  );
}

/** Funded phase progress: profit target, % reached and the minimum days still needed (last verified values). */
export function FundedProgress({ progress, currency }: { progress: FundedProgressView; currency: string }) {
  const s = summarizeFundedProgress(progress);
  const cur = progress.account_currency || currency;
  const status = String(progress.status || "").toUpperCase();
  const phase = progress.phase_name || (progress.phase_number ? `Phase ${progress.phase_number}` : "Phase");
  const initial = num(progress.initial_account_size);
  const minDayProfit = rulePct(progress.minimum_qualifying_day_profit_pct);
  const metricLabel = String(progress.target_metric || "EQUITY").toUpperCase() === "BALANCE" ? "balance" : "equity";
  const breached = status === "BREACHED";
  const done = status === "PASSED" || status === "PASS_READY";
  const barColor = breached ? "bg-rose-500" : s.reached || done ? "bg-emerald-400" : "bg-brand-purple";

  return (
    <div className="rounded-2xl border border-purple-300/20 bg-purple-500/[0.06] p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="flex items-center gap-2 font-semibold text-white"><Target className="h-4 w-4 text-purple-200" /> Funded progress · {phase}</h2>
        <span className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-xs font-medium ${breached ? "bg-rose-500/15 text-rose-200" : done ? "bg-emerald-500/15 text-emerald-200" : "bg-white/10 text-purple-100"}`}>
          {breached ? <XCircle className="h-3.5 w-3.5" /> : done ? <CheckCircle2 className="h-3.5 w-3.5" /> : null}
          {STATUS_TEXT[status] || status || "—"}
        </span>
      </div>

      {progress.target_required ? (
        <div className="mt-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2 text-sm">
            <span className="text-purple-100">Profit target {s.targetPct != null ? `${s.targetPct.toFixed(s.targetPct % 1 ? 1 : 0)}% · ` : ""}{formatAmount(num(progress.target_value), cur)} {metricLabel}</span>
            <span className="font-semibold text-white">{fmtPct(s.progressPct)} reached</span>
          </div>
          <div className="mt-2 h-3 overflow-hidden rounded-full bg-white/10" role="progressbar" aria-label="Profit target reached" aria-valuenow={s.progressPct ?? undefined} aria-valuemin={0} aria-valuemax={100}>
            <div className={`h-full rounded-full ${barColor}`} style={{ width: `${s.progressPct ?? 0}%` }} />
          </div>
        </div>
      ) : <p className="mt-3 text-sm text-purple-100">This phase has no profit target.</p>}

      <div className="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-4">
        <Tile label={`Verified ${metricLabel}`} value={formatAmount(s.measured, cur)} hint={initial != null ? `Start ${formatAmount(initial, cur)}` : undefined} />
        <Tile label="Account return" value={fmtSignedPct(s.accountReturnPct)} valueClass={s.accountReturnPct == null ? "text-white" : s.accountReturnPct > 0 ? "text-emerald-300" : s.accountReturnPct < 0 ? "text-rose-300" : "text-white"} />
        <Tile label="Profit still needed" value={progress.target_required ? (s.reached ? "Target reached" : formatAmount(s.profitRequired, cur)) : "—"} hint={progress.target_reached_at ? `Reached ${formatDate(progress.target_reached_at)}` : undefined} />
        <Tile
          label={s.dayLabel}
          value={s.minDays != null ? `${s.countedDays} / ${s.minDays}` : String(s.countedDays)}
          valueClass={s.daysNeeded === 0 ? "text-emerald-300" : "text-white"}
          hint={s.daysNeeded == null ? undefined : s.daysNeeded === 0 ? "Minimum days met" : `${s.daysNeeded} more day${s.daysNeeded === 1 ? "" : "s"} needed`}
        />
      </div>

      <p className="mt-2 text-xs text-purple-200/70">
        {String(progress.qualifying_day_mode || "").toUpperCase() === "MIN_PROFIT_DAY" && minDayProfit != null && initial != null
          ? `A qualifying day is a rule day with profit of at least ${minDayProfit.toFixed(2)}% (${formatAmount((initial * minDayProfit) / 100, cur)}). `
          : ""}
        Values as last verified{progress.verified_at ? ` ${formatDate(progress.verified_at)}` : ""}{progress.phase_started_at ? ` · phase started ${formatDate(progress.phase_started_at)}` : ""}.
        {breached && progress.breach_reason ? ` Breach: ${progress.breach_reason}.` : ""}
      </p>
    </div>
  );
}

"use client";

import { money, percent, humanize, dateText } from "@/components/funded-backtest/report-utils";

type Summary = Record<string, any>;

const Item = ({ label, value, helper }: { label: string; value: unknown; helper?: string }) => (
  <div className="rounded-xl border border-white/10 bg-white/[0.03] p-3">
    <p className="text-xs text-muted-foreground">{label}</p>
    <p className="mt-1 font-semibold">{value === null || value === undefined || value === "" ? "—" : String(value)}</p>
    {helper ? <p className="mt-1 text-[11px] text-muted-foreground">{helper}</p> : null}
  </div>
);

/**
 * Funded V1 single-phase report block. Renders only backend-computed values from the
 * run summary (simulation_mode SINGLE_PHASE_V1); the browser does not recalculate rules.
 */
export function PhaseV1Report({ summary, currency = "USD" }: { summary: Summary | null | undefined; currency?: string }) {
  if (!summary) return null;
  if (summary.status === "RULES_INCOMPLETE" && Array.isArray(summary.rules_issues)) {
    return (
      <div className="rounded-xl border border-amber-400/30 bg-amber-400/10 p-4 text-sm text-amber-100" data-testid="funded-rules-incomplete">
        <p className="font-semibold">Rules incomplete — the simulation did not run and no credits were used.</p>
        <ul className="mt-2 list-disc space-y-1 pl-5 text-xs">
          {summary.rules_issues.map((issue: any) => <li key={`${issue.field}-${issue.message}`}><code>{issue.field}</code>: {issue.message}</li>)}
        </ul>
      </div>
    );
  }
  if (summary.simulation_mode !== "SINGLE_PHASE_V1") return null;
  const target = summary.target || {};
  const daily = summary.daily_drawdown || {};
  const max = summary.max_drawdown || {};
  const flags: string[] = Array.isArray(summary.outcome_flags) ? summary.outcome_flags : [];
  const reasons = Object.entries(summary.rejection_reasons || {});
  return (
    <div className="space-y-4" data-testid="funded-phase-v1-report">
      <div className="rounded-xl border border-white/10 bg-black/10 p-4">
        <div className="flex flex-wrap items-center gap-2">
          <p className="font-semibold">{summary.phase_name || `Phase ${summary.phase_number}`} · single-phase simulation</p>
          {flags.map((f) => <span key={f} className="rounded-md border border-white/15 px-2 py-0.5 text-[11px]">{humanize(f)}</span>)}
        </div>
        <p className="mt-2 text-sm text-muted-foreground">{summary.stop_reason || "—"}</p>
        {summary.status === "PASS_READY" && (
          <p className="mt-2 rounded-lg border border-emerald-400/25 bg-emerald-400/10 p-2 text-xs text-emerald-100">
            Calculated as pass-ready on {dateText(summary.pass_ready_at, true)}. This is not an official prop-firm confirmation. No phase or broker account changes automatically — select the next account, profile and phase yourself.
          </p>
        )}
      </div>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Item label="Start Balance" value={money(summary.initial_balance, currency)} />
        <Item label="Final Balance / Equity" value={`${money(summary.final_balance, currency)} / ${money(summary.final_equity, currency)}`} />
        <Item label={`Target (${target.metric || "—"})`} value={target.required === false ? "Not required" : `${money(target.target_value, currency)} · ${percent(target.target_pct)}`} helper={`Progress ${percent(target.progress_pct)}${target.reached_at ? ` · first reached ${dateText(target.reached_at, true)}` : ""}`} />
        <Item label="Trading / Qualifying Days" value={`${summary.trading_days ?? 0} / ${summary.qualifying_days ?? 0}`} helper={`Required ${summary.minimum_trading_days ?? 0} (${humanize(summary.qualifying_day_mode)})`} />
        <Item label="Daily DD Rule" value={`${percent(daily.pct)} · ${humanize(daily.mode)}`} helper={`Resets ${summary.daily_reset_time || "—"} ${summary.rule_timezone || ""}`} />
        <Item label="Max DD Rule" value={`${percent(max.pct)} · ${humanize(max.mode)}`} helper={`Final floor ${money(max.final_floor, currency)}`} />
        <Item label="Max DD Experienced" value={`${money(summary.max_drawdown_amount, currency)} · ${percent(summary.max_drawdown_pct)}`} helper={`Worst day ${money(summary.worst_daily_drawdown_amount, currency)} · ${percent(summary.worst_daily_drawdown_pct)}`} />
        <Item label="Trades (W / L)" value={`${summary.total_trades ?? 0} (${summary.wins ?? 0} / ${summary.losses ?? 0})`} helper={`Win rate ${percent(summary.win_rate)}`} />
        <Item label="Risk Per Trade" value={summary.risk_mode === "FIXED" ? `Fixed ${percent(summary.fixed_risk_pct)}` : "Dynamic ladder (research)"} helper={`Safety buffer ${percent(summary.safety_buffer_pct)} · avg effective ${percent(summary.average_effective_risk_pct)}`} />
        <Item label="Reduced by Safety Limits" value={summary.trades_reduced_by_safety_limits ?? 0} />
        <Item label="Rejected — Insufficient Capacity" value={summary.trades_rejected_insufficient_capacity ?? 0} helper={reasons.length ? reasons.map(([k, v]) => `${humanize(k)} ${v}`).join(" · ") : undefined} />
        <Item label="Day-Paused Entries" value={summary.day_paused_rejections ?? 0} helper={`${summary.days_paused ?? 0} day(s) paused`} />
        <Item label="Costs" value={summary.total_costs == null ? "Costs off" : money(summary.total_costs, currency)} helper={summary.total_costs == null ? undefined : `Spread ${money(summary.total_spread_cost, currency)} · Commission ${money(summary.total_commission_cost, currency)} · Slippage ${money(summary.total_slippage_cost, currency)} · Swap not modelled`} />
        {summary.breach_reason ? <Item label="Breach" value={humanize(summary.breach_rule)} helper={summary.breach_reason} /> : null}
      </div>
      <details className="rounded-xl border border-white/10 p-4 text-sm">
        <summary className="cursor-pointer font-semibold">Assumptions & limitations</summary>
        <ul className="mt-3 list-disc space-y-1 pl-5 text-xs text-muted-foreground">
          {[...(summary.assumptions || []), ...(summary.limitations || [])].map((line: string) => <li key={line}>{line}</li>)}
        </ul>
      </details>
    </div>
  );
}

export default PhaseV1Report;

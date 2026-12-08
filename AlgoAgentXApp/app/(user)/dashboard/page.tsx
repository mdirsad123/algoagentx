"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  Award,
  BarChart3,
  Bot,
  Briefcase,
  CheckCircle2,
  Clock,
  Coins,
  CreditCard,
  FileText,
  History,
  Layers,
  Lock,
  PlayCircle,
  PlugZap,
  RefreshCw,
  Rocket,
  Target,
  LifeBuoy,
  TrendingUp,
  Wallet,
  XCircle,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { GlassCard } from "@/components/ui/GlassCard";
import { PageHeader } from "@/components/ui/PageHeader";
import { useUser } from "@/contexts/user-context";
import { apiGet } from "@/lib/axios";
import { formatDateTimeIST } from "@/lib/timezone";
import { cn } from "@/lib/utils";

/* -------------------------------------------------------------------------- */
/* API contract (null = unavailable, never a fake zero)                       */
/* -------------------------------------------------------------------------- */

type Nullable<T> = T | null | undefined;

interface BrokerAccountItem {
  id: string;
  broker_name: string;
  account_label: string;
  mode: string;
  status: string;
  last_sync_at: string | null;
}

interface RecentOrderItem {
  id: string;
  symbol: string;
  side: string;
  qty: number;
  price: number;
  status: string;
  created_at: string | null;
}

interface BestBacktest {
  id: string;
  kind: "STANDARD" | "FUNDED";
  strategy_name: string;
  symbol?: string | null;
  timeframe?: string | null;
  return_pct: number;
  created_at?: string | null;
}

interface RunStats {
  completed: number;
  failed?: Nullable<number>;
  average_return_pct: Nullable<number>;
  win_rate_pct: Nullable<number>;
  profit_factor: Nullable<number>;
  max_drawdown_pct: Nullable<number>;
  total_trades: number;
  best: BestBacktest | null;
  passed?: number;
  rule_failed?: number;
  pass_rate_pct?: Nullable<number>;
}

interface TrendWeek {
  week_start: string;
  standard: number;
  funded: number;
}

interface ActivityEvent {
  id: string;
  type: string;
  tone: "success" | "danger" | "neutral";
  title: string;
  detail?: string | null;
  value_pct?: number | null;
  href?: string | null;
  created_at: string;
}

interface DashboardSummary {
  generated_at?: string;
  features?: Nullable<{ brokers?: boolean; live_trading?: boolean; alerts?: boolean }>;
  portfolio: Nullable<{
    total_broker_accounts: number;
    connected_brokers: number;
    active_broker_accounts: number;
    accounts?: BrokerAccountItem[];
  }>;
  strategies: {
    total_strategies: Nullable<number>;
    my_strategies: Nullable<number>;
    published_strategies: Nullable<number>;
    deployed_strategies: Nullable<number>;
    running_strategies: Nullable<number>;
    paused_strategies: Nullable<number>;
  };
  backtests: {
    completed_backtests: Nullable<number>;
    failed_backtests: Nullable<number>;
    last_backtest_at: Nullable<string>;
    combined_completed_runs?: Nullable<number>;
    unique_strategies_tested?: Nullable<number>;
    standard?: Nullable<RunStats>;
    funded?: Nullable<RunStats>;
    activity_trend?: Nullable<TrendWeek[]>;
  };
  live_trading: Nullable<{
    total_deployments: number;
    running_deployments: number;
    paused_deployments: number;
    live_sync_enabled: boolean;
    approval_required: boolean;
    open_positions: number;
    today_orders: number;
    today_pnl: number;
    total_pnl: number;
  }>;
  billing: {
    credit_balance: Nullable<number>;
    wallet_credits?: Nullable<number>;
    subscription_credits?: Nullable<number>;
    credits_available?: boolean;
    active_subscription: Nullable<boolean>;
    subscription_plan: Nullable<string>;
    subscription_state?: Nullable<string>;
    billing_period?: Nullable<string>;
    subscription_end_at?: Nullable<string>;
    next_refill_at?: Nullable<string>;
    is_free_plan?: Nullable<boolean>;
  };
  recent: {
    activity?: ActivityEvent[];
    recent_orders?: RecentOrderItem[];
  };
}

/* -------------------------------------------------------------------------- */
/* Formatting                                                                 */
/* -------------------------------------------------------------------------- */

// Validated categorical pair for the dark dashboard surface (dataviz validator: all checks pass).
const SERIES = { standard: "#8b5cf6", funded: "#0fa596" } as const;

const isNum = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const DASH = "—";

const fmtInt = (v: Nullable<number>) => (isNum(v) ? new Intl.NumberFormat("en-IN").format(Math.round(v)) : DASH);
const fmtPct = (v: Nullable<number>, signed = false) =>
  isNum(v) ? `${signed && v > 0 ? "+" : ""}${v.toLocaleString("en-IN", { maximumFractionDigits: 2 })}%` : DASH;
const fmtRatio = (v: Nullable<number>) => (isNum(v) ? v.toLocaleString("en-IN", { maximumFractionDigits: 2 }) : DASH);
const fmtMoney = (v: Nullable<number>) =>
  isNum(v)
    ? `${v > 0 ? "+" : ""}${new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 2 }).format(v)}`
    : DASH;
const fmtDate = (v: Nullable<string>) => (v ? formatDateTimeIST(v) : DASH);
const titleCase = (v: Nullable<string>) =>
  String(v || "")
    .replace(/_/g, " ")
    .toLowerCase()
    .replace(/\b\w/g, (c) => c.toUpperCase());

function relativeTime(iso: string) {
  const diff = Date.now() - new Date(iso).getTime();
  if (!Number.isFinite(diff)) return "";
  const m = Math.round(diff / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m}m ago`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h}h ago`;
  const d = Math.round(h / 24);
  if (d < 30) return `${d}d ago`;
  return formatDateTimeIST(iso);
}

function statusBadgeClass(status?: string) {
  const normalized = String(status || "").toUpperCase();
  if (["CONNECTED", "ACTIVE", "RUNNING", "COMPLETED", "SUCCESS", "APPROVED", "READY", "FILLED"].includes(normalized)) {
    return "border-emerald-400/40 bg-emerald-500/15 text-emerald-200";
  }
  if (["PAUSED", "PENDING", "RECEIVED", "DRAFT"].includes(normalized)) {
    return "border-amber-400/40 bg-amber-500/15 text-amber-200";
  }
  if (["FAILED", "ERROR", "DISCONNECTED", "REJECTED", "CANCELLED"].includes(normalized)) {
    return "border-rose-400/40 bg-rose-500/15 text-rose-200";
  }
  return "border-white/20 bg-white/10 text-purple-100";
}

/* -------------------------------------------------------------------------- */
/* Building blocks                                                            */
/* -------------------------------------------------------------------------- */

function Panel({ children, className }: { children: React.ReactNode; className?: string }) {
  return (
    <GlassCard depth={2} hoverEffect={false} className={cn("min-w-0", className)}>
      <div className="p-5 sm:p-6">{children}</div>
    </GlassCard>
  );
}

function SectionTitle({ title, subtitle, action }: { title: string; subtitle?: string; action?: React.ReactNode }) {
  return (
    <div className="mb-5 flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0">
        <h2 className="text-base font-semibold tracking-tight text-white sm:text-lg">{title}</h2>
        {subtitle ? <p className="mt-1 text-sm text-ink-secondary">{subtitle}</p> : null}
      </div>
      {action}
    </div>
  );
}

function OverviewCard({
  label,
  value,
  helper,
  icon: Icon,
  href,
}: {
  label: string;
  value: React.ReactNode;
  helper?: React.ReactNode;
  icon: React.ElementType;
  href?: string;
}) {
  const body = (
    <div className="flex h-full min-h-[136px] flex-col justify-between gap-3 rounded-2xl border border-white/[0.08] bg-navy-800/80 p-4 shadow-card transition-colors sm:p-5 group-hover:border-brand-lavender/30 group-hover:bg-navy-700/70">
      <div className="flex min-h-[2.5rem] items-start justify-between gap-2">
        <p className="pt-0.5 text-xs font-semibold uppercase leading-4 tracking-wider text-ink-secondary">{label}</p>
        <span className="shrink-0 rounded-xl bg-brand-violet/15 p-2 text-violet-200 ring-1 ring-inset ring-brand-lavender/20">
          <Icon className="h-4 w-4" />
        </span>
      </div>
      <div>
        <div className="text-2xl font-bold tracking-tight text-white tabular-nums sm:text-3xl">{value}</div>
        {helper ? <div className="mt-1 text-xs leading-5 text-ink-muted sm:text-[13px]">{helper}</div> : null}
      </div>
    </div>
  );
  return href ? (
    <Link href={href} className="group block h-full rounded-2xl focus:outline-none focus-visible:ring-2 focus-visible:ring-purple-400">
      {body}
    </Link>
  ) : (
    <div className="h-full">{body}</div>
  );
}

function MetricTile({
  label,
  value,
  hint,
  tone = "default",
}: {
  label: string;
  value: React.ReactNode;
  hint?: React.ReactNode;
  tone?: "default" | "good" | "bad";
}) {
  return (
    <div className="min-w-0 rounded-xl border border-white/10 bg-white/[0.04] p-4">
      <p className="text-xs font-medium text-purple-100/65">{label}</p>
      <p
        className={cn(
          "mt-1.5 truncate text-xl font-bold tabular-nums",
          tone === "good" ? "text-emerald-300" : tone === "bad" ? "text-rose-300" : "text-white",
        )}
      >
        {value}
      </p>
      {hint ? <p className="mt-1 truncate text-xs text-purple-100/55">{hint}</p> : null}
    </div>
  );
}

function MetricRow({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-3 rounded-xl border border-white/10 bg-white/[0.04] px-4 py-3">
      <span className="text-sm text-purple-100/70">{label}</span>
      <span className="text-sm font-semibold tabular-nums text-white">{value}</span>
    </div>
  );
}

function EmptyState({ icon: Icon = BarChart3, title, message, action }: { icon?: React.ElementType; title: string; message?: string; action?: React.ReactNode }) {
  return (
    <div className="flex flex-col items-center rounded-xl border border-dashed border-white/15 bg-white/[0.03] px-5 py-8 text-center">
      <Icon className="h-6 w-6 text-purple-200/70" />
      <p className="mt-3 text-sm font-semibold text-white">{title}</p>
      {message ? <p className="mt-1 max-w-sm text-sm text-purple-100/60">{message}</p> : null}
      {action ? <div className="mt-4">{action}</div> : null}
    </div>
  );
}

function Unavailable({ what }: { what: string }) {
  return (
    <div className="flex items-center gap-3 rounded-xl border border-amber-400/20 bg-amber-500/[0.06] px-4 py-3 text-sm text-amber-100/90">
      <AlertTriangle className="h-4 w-4 shrink-0" />
      <span>{what} is temporarily unavailable. Please refresh in a moment.</span>
    </div>
  );
}

function AccessRestricted({ feature, verifyFailed }: { feature: string; verifyFailed?: boolean }) {
  return (
    <div className="flex flex-col items-center rounded-xl border border-white/10 bg-white/[0.03] px-5 py-8 text-center">
      <span className="rounded-2xl bg-white/[0.06] p-3 ring-1 ring-inset ring-white/10">
        <Lock className="h-5 w-5 text-purple-200" />
      </span>
      <p className="mt-3 text-sm font-semibold text-white">{verifyFailed ? "Access could not be verified" : "Access Restricted"}</p>
      <p className="mt-1 max-w-sm text-sm text-purple-100/60">
        {verifyFailed
          ? `We could not confirm your ${feature} access right now. Please refresh to try again.`
          : `${feature} is available only to accounts authorized by an administrator. Contact support if you need access.`}
      </p>
      {!verifyFailed ? (
        <Button asChild variant="outline" size="sm" className="mt-4 border-white/15 bg-white/[0.05] text-white hover:bg-white/10 hover:text-white">
          <Link href="/support-tickets">Contact Support</Link>
        </Button>
      ) : null}
    </div>
  );
}

function ActionCard({ href, title, subtitle, icon: Icon, locked }: { href: string; title: string; subtitle: string; icon: React.ElementType; locked?: boolean }) {
  const inner = (
    <div className="flex items-center justify-between gap-4">
      <div className="min-w-0">
        <h3 className="flex items-center gap-2 text-sm font-semibold text-white">
          {title}
          {locked ? <Lock className="h-3.5 w-3.5 text-purple-200/70" aria-label="Restricted" /> : null}
        </h3>
        <p className="mt-1 text-xs text-purple-100/65 sm:text-sm">{locked ? "Requires administrator authorization" : subtitle}</p>
      </div>
      <span className={cn("shrink-0 rounded-xl p-2.5 text-white", locked ? "bg-white/10" : "bg-gradient-to-br from-brand-purple to-brand-violet shadow-lg shadow-purple-500/20")}>
        <Icon className="h-4 w-4" />
      </span>
    </div>
  );
  if (locked) {
    return <div className="rounded-2xl border border-white/10 bg-white/[0.03] p-4 opacity-70 sm:p-5">{inner}</div>;
  }
  return (
    <Link
      href={href}
      className="group rounded-2xl border border-white/10 bg-white/[0.05] p-4 transition-colors hover:border-purple-300/40 hover:bg-white/[0.08] focus:outline-none focus-visible:ring-2 focus-visible:ring-purple-400 sm:p-5"
    >
      {inner}
    </Link>
  );
}

/* -------------------------------------------------------------------------- */
/* Activity trend chart: stacked weekly bars, legend, hover tooltip, table    */
/* -------------------------------------------------------------------------- */

function ActivityTrend({ weeks }: { weeks: TrendWeek[] }) {
  const [hover, setHover] = useState<number | null>(null);
  const max = Math.max(1, ...weeks.map((w) => w.standard + w.funded));
  const niceMax = max <= 4 ? max : Math.ceil(max / 2) * 2;
  const total = weeks.reduce((s, w) => s + w.standard + w.funded, 0);
  const label = (iso: string) => new Date(`${iso}T00:00:00Z`).toLocaleDateString("en-IN", { day: "numeric", month: "short", timeZone: "UTC" });

  if (total === 0) {
    return <EmptyState icon={Activity} title="No completed runs in the last 12 weeks" message="Your weekly backtest activity will appear here." />;
  }

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-4 text-xs text-purple-100/80" aria-label="Legend">
          <span className="flex items-center gap-1.5">
            <span className="h-2.5 w-2.5 rounded-sm" style={{ background: SERIES.standard }} /> Standard
          </span>
          <span className="flex items-center gap-1.5">
            <span className="h-2.5 w-2.5 rounded-sm" style={{ background: SERIES.funded }} /> Funded
          </span>
        </div>
        <p className="text-xs text-purple-100/60">Completed runs per week · last 12 weeks</p>
      </div>

      <div className="relative">
        {/* recessive grid */}
        <div className="pointer-events-none absolute inset-x-0 top-0 h-40">
          {[0, 0.5, 1].map((t) => (
            <div key={t} className="absolute inset-x-0 border-t border-white/[0.06]" style={{ top: `${t * 100}%` }} />
          ))}
          <span className="absolute -top-2 right-0 bg-transparent text-[10px] tabular-nums text-purple-100/45">{niceMax}</span>
        </div>

        <div className="relative flex h-40 items-end gap-1 pr-5 sm:gap-2" onMouseLeave={() => setHover(null)}>
          {weeks.map((w, i) => {
            const sum = w.standard + w.funded;
            const hStd = (w.standard / niceMax) * 100;
            const hFund = (w.funded / niceMax) * 100;
            return (
              <button
                type="button"
                key={w.week_start}
                onMouseEnter={() => setHover(i)}
                onFocus={() => setHover(i)}
                onBlur={() => setHover(null)}
                aria-label={`Week of ${label(w.week_start)}: ${w.standard} standard, ${w.funded} funded`}
                className={cn("relative flex h-full flex-1 flex-col justify-end rounded-md focus:outline-none focus-visible:ring-2 focus-visible:ring-purple-400", hover === i && "bg-white/[0.04]")}
              >
                {/* funded on top, 2px surface gap between segments, rounded data end only */}
                {w.funded > 0 ? (
                  <span className={"mx-auto block w-full max-w-[22px] rounded-t"} style={{ height: `${hFund}%`, background: SERIES.funded }} />
                ) : null}
                {w.funded > 0 && w.standard > 0 ? <span className="block h-[2px] shrink-0" /> : null}
                {w.standard > 0 ? (
                  <span className={cn("mx-auto block w-full max-w-[22px]", w.funded > 0 ? "" : "rounded-t")} style={{ height: `${hStd}%`, background: SERIES.standard }} />
                ) : null}
                {sum === 0 ? <span className="mx-auto block h-[2px] w-full max-w-[22px] rounded bg-white/10" /> : null}
              </button>
            );
          })}
        </div>

        {hover !== null ? (
          <div
            role="status"
            className="pointer-events-none absolute -top-2 z-10 w-40 -translate-x-1/2 -translate-y-full rounded-lg border border-white/15 bg-navy-800 px-3 py-2 text-xs shadow-xl"
            style={{ left: `min(max(${((hover + 0.5) / weeks.length) * 100}%, 80px), calc(100% - 80px))` }}
          >
            <p className="font-semibold text-white">Week of {label(weeks[hover].week_start)}</p>
            <p className="mt-1 flex items-center justify-between text-purple-100/80">
              <span className="flex items-center gap-1.5"><span className="h-2 w-2 rounded-sm" style={{ background: SERIES.standard }} />Standard</span>
              <span className="tabular-nums text-white">{weeks[hover].standard}</span>
            </p>
            <p className="flex items-center justify-between text-purple-100/80">
              <span className="flex items-center gap-1.5"><span className="h-2 w-2 rounded-sm" style={{ background: SERIES.funded }} />Funded</span>
              <span className="tabular-nums text-white">{weeks[hover].funded}</span>
            </p>
          </div>
        ) : null}

        <div className="mt-2 flex justify-between pr-5 text-[10px] text-purple-100/50">
          <span>{label(weeks[0].week_start)}</span>
          <span className="hidden sm:inline">{label(weeks[Math.floor(weeks.length / 2)].week_start)}</span>
          <span>{label(weeks[weeks.length - 1].week_start)}</span>
        </div>
      </div>

      <table className="sr-only">
        <caption>Completed backtest runs per week</caption>
        <thead>
          <tr><th>Week starting</th><th>Standard</th><th>Funded</th></tr>
        </thead>
        <tbody>
          {weeks.map((w) => (
            <tr key={w.week_start}><td>{w.week_start}</td><td>{w.standard}</td><td>{w.funded}</td></tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Backtest performance (Standard and Funded never blended)                   */
/* -------------------------------------------------------------------------- */

function BestBacktestCard({ best }: { best: BestBacktest | null }) {
  if (!best) return null;
  const href = best.kind === "FUNDED" ? `/funded-backtest-report/${best.id}` : `/backtest-report/${best.id}`;
  return (
    <Link href={href} className="group flex flex-wrap items-center justify-between gap-3 rounded-xl border border-purple-400/25 bg-purple-500/[0.08] p-4 transition-colors hover:bg-purple-500/[0.12]">
      <div className="flex min-w-0 items-center gap-3">
        <span className="rounded-xl bg-purple-500/20 p-2.5 text-purple-100"><Award className="h-5 w-5" /></span>
        <div className="min-w-0">
          <p className="text-xs font-semibold uppercase tracking-wider text-purple-100/70">Best Backtest</p>
          <p className="truncate font-semibold text-white">{best.strategy_name}</p>
          <p className="truncate text-xs text-purple-100/60">
            {[best.symbol, best.timeframe, best.created_at ? fmtDate(best.created_at) : null].filter(Boolean).join(" · ")}
          </p>
        </div>
      </div>
      <div className="flex items-center gap-2">
        <span className={cn("text-xl font-bold tabular-nums", best.return_pct >= 0 ? "text-emerald-300" : "text-rose-300")}>{fmtPct(best.return_pct, true)}</span>
        <ArrowRight className="h-4 w-4 text-purple-100/60 transition-transform group-hover:translate-x-0.5" />
      </div>
    </Link>
  );
}

function RunStatsGrid({ stats, kind }: { stats: RunStats; kind: "standard" | "funded" }) {
  const avg = stats.average_return_pct;
  return (
    <div className="space-y-4">
      <BestBacktestCard best={stats.best} />
      <div className="grid grid-cols-2 gap-3 md:grid-cols-3">
        <MetricTile label="Average Return" value={fmtPct(avg, true)} tone={isNum(avg) ? (avg >= 0 ? "good" : "bad") : "default"} hint="Mean per completed run" />
        <MetricTile label="Win Rate" value={fmtPct(stats.win_rate_pct)} hint="Winning trades / all trades" />
        <MetricTile label="Profit Factor" value={fmtRatio(stats.profit_factor)} hint="Median across runs" />
        <MetricTile label="Max Drawdown" value={isNum(stats.max_drawdown_pct) ? `-${fmtPct(stats.max_drawdown_pct)}` : DASH} tone={isNum(stats.max_drawdown_pct) ? "bad" : "default"} hint="Worst single run" />
        <MetricTile label="Total Trades" value={fmtInt(stats.total_trades)} hint={`${fmtInt(stats.completed)} completed run${stats.completed === 1 ? "" : "s"}`} />
        {kind === "funded" ? (
          <MetricTile label="Challenge Pass Rate" value={fmtPct(stats.pass_rate_pct)} hint={`${fmtInt(stats.passed)} passed · ${fmtInt(stats.rule_failed)} rule breaches`} />
        ) : (
          <MetricTile label="Failed Runs" value={fmtInt(stats.failed)} hint="Not included in metrics" />
        )}
      </div>
    </div>
  );
}

function BacktestPerformance({ backtests }: { backtests: DashboardSummary["backtests"] }) {
  const [tab, setTab] = useState<"standard" | "funded">("standard");
  const stats = tab === "standard" ? backtests.standard : backtests.funded;
  const emptyRuns = stats && stats.completed === 0;

  return (
    <Panel>
      <SectionTitle
        title="Backtest Performance"
        subtitle="Calculated from completed runs only. Standard and Funded results are shown separately."
        action={
          <div role="tablist" aria-label="Backtest type" className="inline-flex rounded-lg border border-white/10 bg-white/[0.04] p-1">
            {(["standard", "funded"] as const).map((key) => (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={tab === key}
                onClick={() => setTab(key)}
                className={cn(
                  "flex h-8 items-center gap-1.5 rounded-md px-3 text-xs font-semibold transition-colors sm:text-sm",
                  tab === key ? "bg-purple-500/80 text-white" : "text-purple-100/70 hover:text-white",
                )}
              >
                <span className="h-2 w-2 rounded-sm" style={{ background: SERIES[key] }} />
                {key === "standard" ? "Standard" : "Funded"}
                {backtests[key] ? <span className="tabular-nums opacity-80">({fmtInt(backtests[key]?.completed)})</span> : null}
              </button>
            ))}
          </div>
        }
      />

      {!stats ? (
        <Unavailable what={tab === "standard" ? "Standard backtest data" : "Funded backtest data"} />
      ) : emptyRuns ? (
        <EmptyState
          title={tab === "standard" ? "No completed backtests yet" : "No completed funded backtests yet"}
          message={tab === "standard" ? "Run your first backtest to see performance metrics here." : "Test a strategy against prop-firm challenge rules to see results here."}
          action={
            <Button asChild size="sm" className="bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-90">
              <Link href={tab === "standard" ? "/backtest" : "/funded-backtest"}>
                <PlayCircle className="mr-2 h-4 w-4" /> {tab === "standard" ? "Run Backtest" : "Run Funded Backtest"}
              </Link>
            </Button>
          }
        />
      ) : (
        <RunStatsGrid stats={stats} kind={tab} />
      )}

      <div className="mt-6 border-t border-white/10 pt-5">
        <h3 className="mb-4 text-sm font-semibold text-white">Backtest activity</h3>
        {backtests.activity_trend ? <ActivityTrend weeks={backtests.activity_trend} /> : <Unavailable what="Activity trend" />}
      </div>

      <div className="mt-5 flex flex-wrap gap-3">
        <Button asChild className="bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-90">
          <Link href="/backtest"><BarChart3 className="mr-2 h-4 w-4" /> Run Backtest</Link>
        </Button>
        <Button asChild variant="outline" className="border-white/15 bg-white/[0.05] text-white hover:bg-white/10 hover:text-white">
          <Link href={tab === "funded" ? "/funded-history" : "/backtest-history"}><History className="mr-2 h-4 w-4" /> View History</Link>
        </Button>
      </div>
    </Panel>
  );
}

/* -------------------------------------------------------------------------- */
/* Recent activity (user-facing events only)                                  */
/* -------------------------------------------------------------------------- */

function ActivityIcon({ event }: { event: ActivityEvent }) {
  const t = event.type;
  const Icon = t.startsWith("CREDITS")
    ? Coins
    : t.startsWith("SUBSCRIPTION")
      ? CreditCard
      : t.startsWith("STRATEGY_REQUEST")
        ? Bot
        : event.tone === "danger"
          ? XCircle
          : t.includes("CANCELLED")
            ? Clock
            : CheckCircle2;
  const tone =
    event.tone === "success" ? "bg-emerald-500/15 text-emerald-300" : event.tone === "danger" ? "bg-rose-500/15 text-rose-300" : "bg-white/10 text-purple-100";
  return (
    <span className={cn("flex h-9 w-9 shrink-0 items-center justify-center rounded-xl", tone)}>
      <Icon className="h-4 w-4" />
    </span>
  );
}

function RecentActivity({ events }: { events: ActivityEvent[] | undefined }) {
  return (
    <Panel>
      <SectionTitle title="Recent Activity" subtitle="Backtests, credits, subscription and strategy request updates" />
      {!events ? (
        <Unavailable what="Recent activity" />
      ) : events.length === 0 ? (
        <EmptyState icon={Activity} title="No activity yet" message="Completed backtests, credit usage and plan changes will appear here." />
      ) : (
        <ol className="space-y-1">
          {events.map((e) => {
            const content = (
              <div className="flex items-start gap-3 rounded-xl px-2 py-2.5 transition-colors group-hover:bg-white/[0.05] sm:px-3">
                <ActivityIcon event={e} />
                <div className="min-w-0 flex-1">
                  <div className="flex items-start justify-between gap-3">
                    <p className="min-w-0 truncate text-sm font-medium text-white">{e.title}</p>
                    {isNum(e.value_pct) ? (
                      <span className={cn("shrink-0 text-sm font-semibold tabular-nums", e.value_pct >= 0 ? "text-emerald-300" : "text-rose-300")}>{fmtPct(e.value_pct, true)}</span>
                    ) : null}
                  </div>
                  <p className="mt-0.5 truncate text-xs text-purple-100/55" title={fmtDate(e.created_at)}>
                    {[e.detail, relativeTime(e.created_at)].filter(Boolean).join(" · ")}
                  </p>
                </div>
              </div>
            );
            return (
              <li key={e.id}>
                {e.href ? (
                  <Link href={e.href} className="group block rounded-xl focus:outline-none focus-visible:ring-2 focus-visible:ring-purple-400">
                    {content}
                  </Link>
                ) : (
                  <div className="group">{content}</div>
                )}
              </li>
            );
          })}
        </ol>
      )}
    </Panel>
  );
}

/* -------------------------------------------------------------------------- */
/* Skeleton                                                                   */
/* -------------------------------------------------------------------------- */

function DashboardSkeleton() {
  return (
    <div className="space-y-6" aria-busy="true" aria-label="Loading dashboard">
      <div className="h-28 animate-pulse rounded-2xl border border-white/10 bg-white/[0.06]" />
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
        {Array.from({ length: 5 }).map((_, i) => (
          <div key={i} className={cn("h-32 animate-pulse rounded-2xl border border-white/10 bg-white/[0.06]", i === 0 && "col-span-2 lg:col-span-1")} />
        ))}
      </div>
      <div className="grid grid-cols-1 gap-6 xl:grid-cols-[1.6fr_1fr]">
        <div className="h-[480px] animate-pulse rounded-2xl border border-white/10 bg-white/[0.06]" />
        <div className="h-[480px] animate-pulse rounded-2xl border border-white/10 bg-white/[0.06]" />
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

export default function UserDashboardPage() {
  const { user } = useUser();
  const [summary, setSummary] = useState<DashboardSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const displayName = useMemo(() => {
    const raw = user?.displayName || user?.fullname || user?.username || user?.email || "Trader";
    return raw.includes("@") ? raw.split("@")[0] : raw;
  }, [user]);

  const fetchSummary = useCallback(async (mode: "initial" | "refresh" = "initial") => {
    if (mode === "initial") setLoading(true);
    else setRefreshing(true);
    try {
      const data = await apiGet<DashboardSummary>("/api/v1/dashboard/user-summary");
      setSummary(data);
      setError(null);
    } catch (err: any) {
      // Keep the last good data on a failed refresh; never substitute zeros.
      setError(err?.message || "Dashboard summary could not be loaded.");
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void fetchSummary("initial");
  }, [fetchSummary]);

  const header = (
    <PageHeader
      title={`Welcome back, ${displayName}`}
      subtitle="Your strategy research overview: credits, backtest results and recent activity in one place."
      actions={
        summary ? (
          <Button
            variant="outline"
            size="sm"
            onClick={() => void fetchSummary("refresh")}
            disabled={refreshing}
            className="border-white/15 bg-white/[0.05] text-white hover:bg-white/10 hover:text-white"
          >
            <RefreshCw className={cn("mr-2 h-4 w-4", refreshing && "animate-spin")} /> Refresh
          </Button>
        ) : null
      }
    />
  );

  if (loading) {
    return (
      <div className="space-y-5 sm:space-y-6">
        {header}
        <DashboardSkeleton />
      </div>
    );
  }

  if (!summary) {
    return (
      <div className="space-y-5 sm:space-y-6">
        {header}
        <Panel>
          <div className="flex flex-col items-start gap-4 md:flex-row md:items-center md:justify-between">
            <div className="flex items-start gap-4">
              <span className="rounded-2xl bg-rose-500/20 p-3 text-rose-200"><AlertTriangle className="h-6 w-6" /></span>
              <div>
                <h2 className="text-lg font-bold text-white">Unable to load your dashboard</h2>
                <p className="mt-1 text-sm text-purple-100/70">{error || "Please try again."}</p>
              </div>
            </div>
            <Button onClick={() => void fetchSummary("initial")} className="bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-90">
              <RefreshCw className="mr-2 h-4 w-4" /> Retry
            </Button>
          </div>
        </Panel>
      </div>
    );
  }

  const { billing, backtests, strategies } = summary;
  const featureCheckFailed = summary.features == null;
  const brokersEnabled = summary.features?.brokers === true;
  const liveEnabled = summary.features?.live_trading === true;
  const live = summary.live_trading;
  const portfolio = summary.portfolio;

  const subState = String(billing.subscription_state || "").toUpperCase();
  const subActive = subState === "ACTIVE" || subState === "TRIAL";
  const planLabel = billing.subscription_plan ? titleCase(billing.subscription_plan) : null;
  const subscriptionValue = planLabel ?? (billing.credits_available ? "No plan" : DASH);
  const subscriptionHelper = !billing.credits_available ? (
    "Subscription status unavailable"
  ) : subActive ? (
    <>
      {subState === "TRIAL" ? "Trial" : "Active"}
      {billing.billing_period && billing.billing_period !== "NONE" ? ` · ${titleCase(billing.billing_period)}` : ""}
      {billing.subscription_end_at && !billing.is_free_plan ? ` · until ${new Date(billing.subscription_end_at).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" })}` : ""}
    </>
  ) : planLabel ? (
    <span className="text-amber-200">{titleCase(subState) || "Inactive"} · Renew to restore plan credits</span>
  ) : (
    "Choose a plan to get monthly credits"
  );

  const std = backtests.standard;
  const fund = backtests.funded;

  return (
    <div className="space-y-5 sm:space-y-6">
      {header}

      <div className="space-y-5 sm:space-y-6">
        {error ? (
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-400/25 bg-amber-500/[0.08] px-4 py-3 text-sm text-amber-100">
            <span className="flex items-center gap-2"><AlertTriangle className="h-4 w-4" /> Showing the last loaded data. Refresh failed: {error}</span>
            <button type="button" className="font-semibold underline-offset-2 hover:underline" onClick={() => void fetchSummary("refresh")}>Retry</button>
          </div>
        ) : null}

        {/* Account overview */}
        <section aria-labelledby="overview-heading">
          <h2 id="overview-heading" className="sr-only">Account overview</h2>
          <div className="grid auto-rows-fr grid-cols-2 gap-3 sm:gap-4 lg:grid-cols-5">
            <div className="col-span-2 lg:col-span-1">
              <OverviewCard
                label="Available Credits"
                icon={Wallet}
                href="/credits"
                value={billing.credits_available ? fmtInt(billing.credit_balance) : DASH}
                helper={
                  billing.credits_available
                    ? `${fmtInt(billing.subscription_credits)} plan · ${fmtInt(billing.wallet_credits)} wallet`
                    : "Credit balance unavailable"
                }
              />
            </div>
            <OverviewCard label="Subscription" icon={CreditCard} href="/pricing" value={<span className="truncate">{subscriptionValue}</span>} helper={subscriptionHelper} />
            <OverviewCard
              label="Completed Backtests"
              icon={BarChart3}
              href="/backtest-history"
              value={fmtInt(backtests.combined_completed_runs ?? backtests.completed_backtests)}
              helper={std || fund ? `${std ? fmtInt(std.completed) : DASH} standard · ${fund ? fmtInt(fund.completed) : DASH} funded` : "Unavailable"}
            />
            <OverviewCard label="Strategies Tested" icon={Target} value={fmtInt(backtests.unique_strategies_tested)} helper="Unique strategies with completed runs" />
            <OverviewCard
              label="Strategies Available"
              icon={Layers}
              href="/strategies"
              value={fmtInt(strategies.total_strategies)}
              helper={isNum(strategies.total_strategies) ? `${fmtInt(strategies.published_strategies)} library · ${fmtInt(strategies.my_strategies)} yours` : "Unavailable"}
            />
          </div>
        </section>

        {/* Performance + activity */}
        <div className="grid grid-cols-1 gap-5 sm:gap-6 xl:grid-cols-[1.6fr_1fr]">
          <BacktestPerformance backtests={backtests} />
          <RecentActivity events={summary.recent?.activity} />
        </div>

        {/* Workspace, brokers, live */}
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2 xl:grid-cols-3">
          <Panel>
            <SectionTitle title="Strategy Workspace" subtitle="Your strategies and the shared library" />
            {isNum(strategies.total_strategies) ? (
              <div className="grid grid-cols-1 gap-2.5">
                <MetricRow label="Available to backtest" value={fmtInt(strategies.total_strategies)} />
                <MetricRow label="Library strategies" value={fmtInt(strategies.published_strategies)} />
                <MetricRow label="My strategies" value={fmtInt(strategies.my_strategies)} />
                {liveEnabled ? <MetricRow label="Deployed / running" value={`${fmtInt(strategies.deployed_strategies)} / ${fmtInt(strategies.running_strategies)}`} /> : null}
              </div>
            ) : (
              <Unavailable what="Strategy information" />
            )}
            <div className="mt-5 flex flex-wrap gap-3">
              <Button asChild className="bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-90">
                <Link href="/strategies"><Bot className="mr-2 h-4 w-4" /> View Strategies</Link>
              </Button>
              <Button asChild variant="outline" className="border-white/15 bg-white/[0.05] text-white hover:bg-white/10 hover:text-white">
                <Link href="/strategies">Request Strategy</Link>
              </Button>
            </div>
          </Panel>

          <Panel>
            <SectionTitle title="Broker Accounts" subtitle="Broker connections for your account" />
            {!brokersEnabled ? (
              <AccessRestricted feature="Broker integration" verifyFailed={featureCheckFailed} />
            ) : !portfolio ? (
              <Unavailable what="Broker information" />
            ) : (
              <>
                <div className="mb-3 grid grid-cols-2 gap-2.5">
                  <MetricTile label="Connected" value={fmtInt(portfolio.connected_brokers)} />
                  <MetricTile label="Total accounts" value={fmtInt(portfolio.total_broker_accounts)} />
                </div>
                <div className="space-y-2.5">
                  {(portfolio.accounts || []).length === 0 ? (
                    <EmptyState icon={PlugZap} title="No broker connected yet" message="Add a broker account to get started." />
                  ) : (
                    (portfolio.accounts || []).slice(0, 3).map((account) => (
                      <div key={account.id} className="flex items-center justify-between gap-3 rounded-xl border border-white/10 bg-white/[0.04] p-3">
                        <div className="min-w-0">
                          <p className="truncate text-sm font-semibold text-white">{account.broker_name} · {account.account_label}</p>
                          <p className="truncate text-xs text-purple-100/60">{titleCase(account.mode)} · Last sync {fmtDate(account.last_sync_at)}</p>
                        </div>
                        <Badge className={cn("shrink-0", statusBadgeClass(account.status))}>{titleCase(account.status)}</Badge>
                      </div>
                    ))
                  )}
                </div>
                <div className="mt-5 flex flex-wrap gap-3">
                  <Button asChild className="bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-90">
                    <Link href="/brokers"><PlugZap className="mr-2 h-4 w-4" /> Manage Brokers</Link>
                  </Button>
                </div>
              </>
            )}
          </Panel>

          <Panel className="lg:col-span-2 xl:col-span-1">
            <SectionTitle title="Live Trading Status" subtitle="Deployments and today's execution" />
            {!liveEnabled ? (
              <AccessRestricted feature="Live trading" verifyFailed={featureCheckFailed} />
            ) : !live ? (
              <Unavailable what="Live trading information" />
            ) : (
              <>
                <div className="grid grid-cols-2 gap-2.5">
                  <MetricTile label="Running" value={fmtInt(live.running_deployments)} hint={`${fmtInt(live.paused_deployments)} paused`} />
                  <MetricTile label="Open positions" value={fmtInt(live.open_positions)} />
                  <MetricTile label="Today's orders" value={fmtInt(live.today_orders)} />
                  <MetricTile
                    label="Today's P&L"
                    value={fmtMoney(live.today_pnl)}
                    tone={live.today_pnl > 0 ? "good" : live.today_pnl < 0 ? "bad" : "default"}
                    hint={`Total ${fmtMoney(live.total_pnl)}`}
                  />
                </div>
                <div className="mt-3 flex flex-wrap gap-2 text-xs">
                  <Badge className={live.live_sync_enabled ? statusBadgeClass("ACTIVE") : statusBadgeClass("PAUSED")}>Live sync {live.live_sync_enabled ? "on" : "off"}</Badge>
                  <Badge className={live.approval_required ? statusBadgeClass("PENDING") : statusBadgeClass("APPROVED")}>{live.approval_required ? "Approval required" : "Approved"}</Badge>
                </div>
                {(summary.recent?.recent_orders || []).length > 0 ? (
                  <div className="mt-4 space-y-2">
                    <p className="text-xs font-semibold uppercase tracking-wider text-purple-100/60">Recent orders</p>
                    {(summary.recent?.recent_orders || []).slice(0, 3).map((o) => (
                      <div key={o.id} className="flex items-center justify-between gap-3 rounded-lg border border-white/10 bg-white/[0.03] px-3 py-2 text-sm">
                        <span className="min-w-0 truncate text-white"><Briefcase className="mr-1.5 inline h-3.5 w-3.5 text-purple-200" />{o.symbol} · {o.side} · {fmtInt(o.qty)}</span>
                        <Badge className={cn("shrink-0", statusBadgeClass(o.status))}>{titleCase(o.status)}</Badge>
                      </div>
                    ))}
                  </div>
                ) : null}
                <div className="mt-5">
                  <Button asChild className="bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-90">
                    <Link href="/live-trading"><PlayCircle className="mr-2 h-4 w-4" /> Go to Live Trading</Link>
                  </Button>
                </div>
              </>
            )}
          </Panel>
        </div>

        {/* Quick actions */}
        <Panel>
          <SectionTitle title="Quick Actions" subtitle="Continue your workflow" />
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
            <ActionCard href="/backtest" title="Run Backtest" subtitle="Validate strategy performance" icon={BarChart3} />
            <ActionCard href="/funded-backtest" title="Funded Backtest" subtitle="Test against challenge rules" icon={TrendingUp} />
            <ActionCard href="/reports" title="View Reports" subtitle="Open analytics and summaries" icon={FileText} />
            <ActionCard href="/backtest-history" title="Backtest History" subtitle="Review past runs and reports" icon={History} />
            <ActionCard href="/pricing" title="Buy Credits / Pricing" subtitle="Upgrade plan or recharge credits" icon={CreditCard} />
            <ActionCard href="/brokers" title="Connect Broker" subtitle="Add or test broker accounts" icon={PlugZap} locked={!brokersEnabled} />
            <ActionCard href="/live-trading" title="Deploy Strategy" subtitle="Manage live/paper deployments" icon={Rocket} locked={!liveEnabled} />
            <ActionCard href="/support-tickets" title="Support Ticket" subtitle="Ask support for help" icon={LifeBuoy} />
          </div>
        </Panel>
      </div>
    </div>
  );
}

"use client";

import { Suspense, useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { AlertTriangle, ArrowLeft, ChevronDown, Info, Layers } from "lucide-react";
import { Button } from "@/components/ui/button";
import { PageShell } from "@/components/ui/PageShell";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import DailyPnlMonthCalendar from "@/components/backtest-report/DailyPnlMonthCalendar";
import { compactMoney } from "@/components/backtest-history/calendar-utils";
import { AccountCharts } from "@/components/brokers/AccountCharts";
import { AccountStatCards } from "@/components/brokers/AccountStatCards";
import { AccountStatistics } from "@/components/brokers/AccountStatistics";
import { AccountTrades, ClosedTradesTable } from "@/components/brokers/AccountTrades";
import { FilterPopover } from "@/components/brokers/FilterPopover";
import { formatAmount, providerShortName } from "@/components/brokers/broker-utils";
import { readFilters, resolveFilters, writeFilters, type OverviewFilterState } from "@/components/brokers/overview-filters";
import { brokerAnalyticsApi, type AccountTrade, type CombinedAnalytics, type CombinedScope } from "@/lib/api/broker-analytics";
import { formatDateTimeIST } from "@/lib/timezone";

const tone = (value: unknown) => {
  const v = value == null ? null : Number(value);
  return v == null ? "text-white" : v > 0 ? "text-emerald-300" : v < 0 ? "text-rose-300" : "text-white";
};
const num = (value: unknown) => (value === null || value === undefined || value === "" ? null : Number(value));

function Notice({ tone: kind, children }: { tone: "info" | "warn" | "error"; children: React.ReactNode }) {
  const cls = kind === "error" ? "border-rose-400/30 bg-rose-500/10 text-rose-100" : kind === "warn" ? "border-amber-400/30 bg-amber-400/10 text-amber-100" : "border-white/10 bg-white/5 text-purple-100";
  const Icon = kind === "info" ? Info : AlertTriangle;
  return <div className={`flex items-start gap-2 rounded-xl border px-4 py-3 text-sm ${cls}`}><Icon className="mt-0.5 h-4 w-4 shrink-0" /><div className="min-w-0">{children}</div></div>;
}

/** Scope (currency + chosen accounts) lives in the URL next to the filters. */
function readScope(params: URLSearchParams): CombinedScope {
  const accounts = (params.get("accounts") || "").split(",").map((x) => x.trim()).filter(Boolean);
  return { currency: (params.get("currency") || "").toUpperCase() || null, accounts: accounts.length ? accounts : null };
}

function scopeQuery(filters: OverviewFilterState, scope: CombinedScope) {
  const params = new URLSearchParams(writeFilters(filters).replace(/^\?/, ""));
  if (scope.currency) params.set("currency", scope.currency);
  if (scope.accounts?.length) params.set("accounts", scope.accounts.join(","));
  const text = params.toString();
  return text ? `?${text}` : "";
}

function AccountsPicker({ options, selected, onApply }: { options: { id: string; account_label: string }[]; selected: string[] | null; onApply: (ids: string[] | null) => void }) {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<Set<string>>(new Set());
  useEffect(() => { if (open) setDraft(new Set(selected?.length ? selected : options.map((o) => o.id))); }, [open, selected, options]);
  const count = selected?.length ? options.filter((o) => selected.includes(o.id)).length : options.length;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="outline" className="gap-2 border-white/15 bg-white/5 text-white">Accounts ({count}/{options.length}) <ChevronDown className="h-4 w-4" /></Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-72 space-y-2">
        <div className="max-h-64 space-y-1 overflow-y-auto">
          {options.map((o) => (
            <label key={o.id} className="flex cursor-pointer items-center gap-2 rounded-md px-2 py-1.5 text-sm text-white hover:bg-white/5">
              <input type="checkbox" checked={draft.has(o.id)} onChange={(e) => { const next = new Set(draft); if (e.target.checked) next.add(o.id); else next.delete(o.id); setDraft(next); }} />
              <span className="truncate">{o.account_label}</span>
            </label>
          ))}
        </div>
        <div className="flex justify-between gap-2">
          <Button type="button" size="sm" variant="ghost" onClick={() => { onApply(null); setOpen(false); }}>All</Button>
          <Button type="button" size="sm" className="bg-brand-purple text-white" disabled={!draft.size} onClick={() => { onApply(draft.size === options.length ? null : Array.from(draft)); setOpen(false); }}>Apply</Button>
        </div>
      </PopoverContent>
    </Popover>
  );
}

function CombinedOverview() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const search = searchParams?.toString() || "";
  const filters = useMemo(() => readFilters(new URLSearchParams(search)), [search]);
  const scope = useMemo(() => readScope(new URLSearchParams(search)), [search]);
  const apiFilters = useMemo(() => resolveFilters(filters), [filters]);

  const [data, setData] = useState<CombinedAnalytics | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [dayView, setDayView] = useState<{ day: string; rows: AccountTrade[]; loading: boolean } | null>(null);

  // Database read only: never contacts a broker. Each account is synced from its own page.
  const load = useCallback(async () => {
    try {
      setLoading(true);
      setData(await brokerAnalyticsApi.getCombinedAnalytics(apiFilters, scope));
      setError(null);
    } catch (err: any) {
      setError(err?.message || "Could not load the combined statistics");
    } finally {
      setLoading(false);
    }
  }, [apiFilters, scope]);
  useEffect(() => { void load(); }, [load]);

  const go = (nextFilters: OverviewFilterState, nextScope: CombinedScope) => router.replace(`/brokers/all${scopeQuery(nextFilters, nextScope)}`, { scroll: false });
  const effectiveScope: CombinedScope = { currency: data?.currency || scope.currency, accounts: scope.accounts };
  const currency = data?.currency && data.currency !== "UNKNOWN" ? data.currency : "";
  const symbol = currency === "USD" ? "$" : currency === "EUR" ? "€" : currency === "GBP" ? "£" : currency === "INR" ? "₹" : "";
  const stats = data?.statistics;
  const calendarDays = useMemo(() => (stats?.calendar.days || []).map((d) => ({ key: d.date, pnl: Number(d.pnl), trades: d.trades, wins: d.wins, losses: d.losses })), [stats]);

  const openDay = async (day: string) => {
    setDayView({ day, rows: [], loading: true });
    try {
      const result = await brokerAnalyticsApi.getCombinedTrades({ ...apiFilters, from: day, to: day }, effectiveScope, 1, 100);
      setDayView({ day, rows: result.rows, loading: false });
    } catch {
      setDayView({ day, rows: [], loading: false });
    }
  };

  const neverSynced = (data?.accounts || []).filter((a) => !a.last_synced_at);

  return (
    <PageShell>
      <div className="rounded-2xl border border-white/[0.08] bg-gradient-to-br from-navy-800/90 to-navy-900/80 px-4 py-4 shadow-card sm:px-6">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <Link href="/brokers" className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-sm text-purple-200 hover:bg-white/10 hover:text-white"><ArrowLeft className="h-4 w-4" /> Brokers</Link>
            <h1 className="flex items-center gap-2 text-lg font-semibold text-white"><Layers className="h-5 w-5 text-purple-200" /> All accounts</h1>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {data && data.currencies.length > 1 ? (
              <select value={data.currency || ""} onChange={(e) => go(filters, { currency: e.target.value, accounts: null })} className="rounded-lg border border-white/15 bg-navy-800 px-3 py-2 text-sm text-white" aria-label="Currency">
                {data.currencies.map((c) => <option key={c} value={c}>{c}</option>)}
              </select>
            ) : null}
            {data && data.accounts_in_currency.length > 1 ? (
              <AccountsPicker options={data.accounts_in_currency} selected={scope.accounts || null} onApply={(ids) => go(filters, { ...effectiveScope, accounts: ids })} />
            ) : null}
            <FilterPopover
              filters={filters}
              symbols={data?.symbols || []}
              tags={data?.tags || []}
              onFilters={(next) => go(next, effectiveScope)}
              note="Filters change closed-trade statistics only. Balance, equity and today P&L are the sum of the latest saved values."
            />
          </div>
        </div>
        <p className="mt-2 text-sm text-purple-200">
          TradeLocker and MT5 accounts{currency ? ` in ${currency}` : ""} · {data ? `${data.accounts.length} account${data.accounts.length === 1 ? "" : "s"}` : "..."}
          {data?.last_synced_at ? ` · latest sync ${formatDateTimeIST(data.last_synced_at)}` : ""}
        </p>
      </div>

      {error ? <Notice tone="error">{error}</Notice> : null}
      {data?.excluded_accounts.length ? (
        <Notice tone="info">
          Accounts in another currency are not added in, because totals in different currencies cannot be summed without exchange rates:{" "}
          {data.excluded_accounts.map((a) => `${a.account_label} (${a.currency})`).join(", ")}. Choose the currency above to see them.
        </Notice>
      ) : null}
      {neverSynced.length ? <Notice tone="info">Not synced yet: {neverSynced.map((a) => a.account_label).join(", ")}. Open the account and click Sync to include its trades.</Notice> : null}
      {data && !data.accounts.length ? <Notice tone="info">No TradeLocker or MT5 accounts yet. <Link href="/brokers" className="font-semibold underline">Add a broker</Link>.</Notice> : null}

      {data ? <AccountStatCards data={data} /> : loading ? <div className="h-40 animate-pulse rounded-2xl border border-white/10 bg-white/[0.04]" /> : null}

      {data && data.accounts.length ? (
        <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
          <h2 className="mb-2 font-semibold text-white">Accounts</h2>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[760px] text-sm">
              <thead>
                <tr className="text-left text-xs uppercase tracking-wide text-purple-200/70">
                  <th className="py-2 pr-3 font-medium">Account</th><th className="py-2 pr-3 text-right font-medium">Balance</th><th className="py-2 pr-3 text-right font-medium">Equity</th>
                  <th className="py-2 pr-3 text-right font-medium">Net P&amp;L</th><th className="py-2 pr-3 text-right font-medium">Trades</th><th className="py-2 pr-3 text-right font-medium">Win %</th>
                  <th className="py-2 pr-3 text-right font-medium">PF</th><th className="py-2 pr-3 text-right font-medium">Max DD</th><th className="py-2 font-medium">Last sync</th>
                </tr>
              </thead>
              <tbody>
                {data.accounts.map((a) => (
                  <tr key={a.id} className="border-t border-white/5">
                    <td className="py-2 pr-3">
                      <Link href={`/brokers/${a.id}${writeFilters(filters)}`} className="font-medium text-white hover:underline">{a.account_label}</Link>
                      <span className="ml-2 text-xs text-purple-200/70">{providerShortName(a.provider)}</span>
                    </td>
                    <td className="py-2 pr-3 text-right text-purple-100">{formatAmount(num(a.balance), currency)}</td>
                    <td className="py-2 pr-3 text-right text-purple-100">{formatAmount(num(a.equity), currency)}</td>
                    <td className={`py-2 pr-3 text-right font-semibold ${tone(a.net_pnl)}`}>{a.total_trades ? formatAmount(num(a.net_pnl), currency, true) : "—"}</td>
                    <td className="py-2 pr-3 text-right text-purple-100">{a.total_trades}</td>
                    <td className="py-2 pr-3 text-right text-purple-100">{a.win_rate == null ? "—" : `${Number(a.win_rate).toFixed(1)}%`}</td>
                    <td className="py-2 pr-3 text-right text-purple-100">{a.profit_factor == null ? "—" : Number(a.profit_factor).toFixed(2)}</td>
                    <td className="py-2 pr-3 text-right text-purple-100">{a.max_drawdown == null || !a.total_trades ? "—" : formatAmount(-Math.abs(Number(a.max_drawdown)), currency)}</td>
                    <td className="whitespace-nowrap py-2 text-purple-200/80">{a.last_synced_at ? formatDateTimeIST(a.last_synced_at) : "Never"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="mt-2 text-xs text-purple-200/70">Per-account figures use the same filters. Max drawdown of the combined curve (cards above) is not the sum of the accounts&apos; drawdowns.</p>
        </div>
      ) : null}

      {data && stats ? (
        <>
          <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
            <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
              <h2 className="font-semibold text-white">Calendar</h2>
              <span className="text-xs text-purple-200/70">Each trade uses its own account&apos;s day (MT5: broker server date) · weeks Monday to Sunday</span>
            </div>
            <DailyPnlMonthCalendar
              days={calendarDays}
              startAt="latest"
              weekTotals
              formatMoney={(v) => formatAmount(v, currency, true)}
              formatCompact={(v) => compactMoney(v, symbol, currency)}
              onDayClick={(key) => void openDay(key)}
              emptyTitle={data.has_trades ? "No closed trades for these filters" : "No closed trades yet"}
              emptyHint={data.has_trades ? "Change the filters to see more days." : "Sync your accounts from their own pages to load trade history."}
            />
          </div>
          {stats.summary.total_trades ? (
            <>
              <AccountCharts stats={stats} currency={currency} />
              <AccountStatistics stats={stats} currency={currency} />
            </>
          ) : null}
          <AccountTrades accountId="all" filters={apiFilters} currency={currency} refreshKey={0} combined={effectiveScope} onJournalSaved={() => { void load(); }} />
        </>
      ) : null}

      <Dialog open={dayView !== null} onOpenChange={(open) => { if (!open) setDayView(null); }}>
        <DialogContent className="max-w-5xl">
          <DialogHeader>
            <DialogTitle className="text-white">Trades closed on {dayView?.day}</DialogTitle>
            <DialogDescription>{dayView?.loading ? "Loading..." : `${dayView?.rows.length || 0} trade${dayView?.rows.length === 1 ? "" : "s"}`}</DialogDescription>
          </DialogHeader>
          {dayView && !dayView.loading ? (dayView.rows.length ? <ClosedTradesTable rows={dayView.rows} currency={currency} showAccount /> : <p className="text-sm text-purple-200">No trades.</p>) : null}
        </DialogContent>
      </Dialog>
    </PageShell>
  );
}

export default function CombinedAccountsPage() {
  return (
    <Suspense fallback={<PageShell><div className="h-32 animate-pulse rounded-2xl border border-white/10 bg-white/[0.04]" /></PageShell>}>
      <CombinedOverview />
    </Suspense>
  );
}

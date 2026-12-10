"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { Eye, RefreshCcw, Search, Code2, WalletCards } from "lucide-react";
import { toast } from "sonner";

import { adminApi, type AdminBacktest, type AdminBacktestSummary } from "@/lib/api/admin";
import { fundedReportingApi, type FundedHistoryItem, type FundedListSummary } from "@/lib/api/funded-backtests";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { PageHeader } from "@/components/ui/PageHeader";
import { formatDateTimeIST } from "@/lib/timezone";

const fieldClass =
  "w-full rounded-xl border border-border/60 bg-card/25 px-4 py-3 text-sm text-foreground outline-none transition-colors placeholder:text-muted-foreground focus:border-primary/50 focus:ring-2 focus:ring-primary/35";

/** Amounts are shown in their own currency only; nothing is converted or summed across currencies. */
const formatMoney = (value: number | string | null | undefined, currency?: string | null) => {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const code = String(currency || "").toUpperCase();
  if (/^[A-Z]{3}$/.test(code)) {
    try {
      return new Intl.NumberFormat("en-US", { style: "currency", currency: code, maximumFractionDigits: 2 }).format(n);
    } catch {
      /* unknown ISO code: fall through */
    }
  }
  return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
};

const formatPercent = (value: number | string | null | undefined) =>
  value === null || value === undefined || value === "" || !Number.isFinite(Number(value)) ? "—" : `${Number(value).toFixed(2)}%`;

type Tab = "standard" | "funded";
const FUNDED_STATUSES = ["PASSED", "FAILED_DAILY_DD", "FAILED_MAX_DD", "FAILED_OTHER_RULE", "RUNNING", "PENDING", "SIMULATION_ERROR"];

function StatCards({ cards }: { cards: Array<[string, string, string?]> }) {
  return (
    <section className="grid grid-cols-1 gap-4 md:grid-cols-4">
      {cards.map(([label, value, hint]) => (
        <Card key={label} className="rounded-xl border border-border/50 bg-card/30 shadow-xl backdrop-blur-xl">
          <CardHeader className="pb-2">
            <CardDescription>{label}</CardDescription>
            <CardTitle className="text-2xl">{value}</CardTitle>
            {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
          </CardHeader>
        </Card>
      ))}
    </section>
  );
}

function Breakdown({ statuses, pnl, unknown }: { statuses: Record<string, number>; pnl: Array<{ currency: string; runs: number; net_profit: number | null }>; unknown: number }) {
  return (
    <Card className="rounded-xl border border-border/50 bg-card/30 shadow-xl backdrop-blur-xl">
      <CardContent className="grid gap-4 pt-6 md:grid-cols-2">
        <div>
          <p className="mb-2 text-sm font-medium text-foreground">Status breakdown (all filtered runs)</p>
          <div className="flex flex-wrap gap-2">
            {Object.entries(statuses).length === 0 ? <span className="text-sm text-muted-foreground">—</span> : Object.entries(statuses).map(([status, count]) => (
              <span key={status} className="rounded-lg border border-border/50 bg-card/20 px-2 py-1 text-xs text-foreground">{status}: {count}</span>
            ))}
          </div>
        </div>
        <div>
          <p className="mb-2 text-sm font-medium text-foreground">Net PnL by currency</p>
          <div className="flex flex-wrap gap-2">
            {pnl.length === 0 ? <span className="text-sm text-muted-foreground">—</span> : pnl.map((row) => (
              <span key={row.currency} className="rounded-lg border border-border/50 bg-card/20 px-2 py-1 text-xs text-foreground">{row.currency}: {formatMoney(row.net_profit, row.currency)} ({row.runs} runs)</span>
            ))}
          </div>
          {unknown > 0 && <p className="mt-2 text-xs text-muted-foreground">{unknown} run(s) with unknown currency are not included in any PnL total.</p>}
        </div>
      </CardContent>
    </Card>
  );
}

export default function AdminBacktestsPage() {
  const [tab, setTab] = useState<Tab>("standard");
  const [items, setItems] = useState<AdminBacktest[]>([]);
  const [summary, setSummary] = useState<AdminBacktestSummary | null>(null);
  const [fundedItems, setFundedItems] = useState<FundedHistoryItem[]>([]);
  const [fundedSummary, setFundedSummary] = useState<FundedListSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [page, setPage] = useState(1);
  const [pageSize] = useState(20);
  const [total, setTotal] = useState(0);
  const [filters, setFilters] = useState({ search: "", from_date: "", to_date: "", status: "" });
  const [fundedFilters, setFundedFilters] = useState({ status: "", start_date_from: "", start_date_to: "" });

  const load = async () => {
    setLoading(true);
    try {
      if (tab === "standard") {
        const res = await adminApi.getBacktests({ page, page_size: pageSize, ...filters, status: filters.status || undefined });
        setItems(res.items || []);
        setTotal(res.total || 0);
        setSummary(res.summary || null);
      } else {
        // Reuses the existing funded list API; the server grants DB-verified admins every run.
        const res = await fundedReportingApi.listRuns({
          page,
          page_size: pageSize,
          status: fundedFilters.status || undefined,
          start_date_from: fundedFilters.start_date_from || undefined,
          start_date_to: fundedFilters.start_date_to || undefined,
        });
        setFundedItems(res.items || []);
        setTotal(Number(res.total || 0));
        setFundedSummary(res.summary || null);
      }
    } catch (error: any) {
      toast.error(error?.message || "Failed to load backtests");
    } finally {
      setLoading(false);
    }
  };

  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { void load(); }, [page, tab]);

  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const switchTab = (next: Tab) => {
    if (next === tab) return;
    setPage(1);
    setTotal(0);
    setTab(next);
  };

  const standardCards: Array<[string, string, string?]> = [
    ["Total Runs", String(summary?.total_runs ?? total), "All runs matching the filters"],
    ["Profitable Runs", String(summary?.profitable_runs ?? "—"), summary ? `${summary.losing_runs} losing` : undefined],
    ["Avg Return", formatPercent(summary?.avg_return_pct), "Runs with starting capital"],
    ["Avg Max Drawdown", formatPercent(summary?.avg_max_drawdown), summary ? `${summary.total_trades.toLocaleString()} trades` : undefined],
  ];
  const fundedCards: Array<[string, string, string?]> = [
    ["Total Runs", String(fundedSummary?.total_runs ?? total), "All runs matching the filters"],
    ["Passed", String(fundedSummary?.passed_runs ?? "—")],
    ["Avg Return", formatPercent(fundedSummary?.avg_return_pct)],
    ["Avg Max Drawdown", formatPercent(fundedSummary?.avg_max_drawdown_pct)],
  ];

  return (
    <div className="space-y-6">
      <PageHeader
        title="Backtests Management"
        subtitle="Review all system backtests, monitor results, and jump into detailed reports."
        actions={<div className="flex gap-2"><Button variant="outline" className="rounded-xl" asChild><Link href="/admin/backtest-engine"><Code2 className="mr-2 h-4 w-4" />Engine Workspace</Link></Button><Button variant="outline" onClick={() => void load()} className="rounded-xl"><RefreshCcw className="mr-2 h-4 w-4" />Refresh</Button></div>}
      />

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex gap-2" role="tablist">
          {(["standard", "funded"] as Tab[]).map((key) => (
            <Button key={key} role="tab" aria-selected={tab === key} variant={tab === key ? "default" : "outline"} className="rounded-xl" onClick={() => switchTab(key)}>
              {key === "standard" ? "Standard" : "Funded"}
            </Button>
          ))}
        </div>
        {tab === "funded" && (
          <Button variant="ghost" size="sm" className="rounded-xl text-cyan-200 hover:text-cyan-100" asChild>
            <Link href="/admin/funded-profiles" data-testid="manage-funded-profiles"><WalletCards className="mr-2 h-4 w-4" />Manage Funded Profiles</Link>
          </Button>
        )}
      </div>

      <StatCards cards={tab === "standard" ? standardCards : fundedCards} />
      {tab === "standard" && summary && <Breakdown statuses={summary.status_breakdown} pnl={summary.pnl_by_currency} unknown={summary.unknown_currency_runs} />}
      {tab === "funded" && fundedSummary && <Breakdown statuses={fundedSummary.status_breakdown} pnl={fundedSummary.pnl_by_currency} unknown={fundedSummary.unknown_currency_runs} />}

      <Card className="rounded-xl border border-border/50 bg-card/30 shadow-xl backdrop-blur-xl">
        <CardHeader><CardTitle>Filters</CardTitle></CardHeader>
        {tab === "standard" ? (
          <CardContent className="grid grid-cols-1 gap-4 lg:grid-cols-4">
            <div className="relative lg:col-span-1">
              <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
              <input className={`${fieldClass} pl-10`} value={filters.search} onChange={(e)=>setFilters((p)=>({...p,search:e.target.value}))} placeholder="Search by strategy, user, or ID" />
            </div>
            <input className={fieldClass} type="date" value={filters.from_date} onChange={(e)=>setFilters((p)=>({...p,from_date:e.target.value}))} />
            <input className={fieldClass} type="date" value={filters.to_date} onChange={(e)=>setFilters((p)=>({...p,to_date:e.target.value}))} />
            <div className="flex gap-2">
              <select className={fieldClass} value={filters.status} onChange={(e)=>setFilters((p)=>({...p,status:e.target.value}))}>
                <option value="">All statuses</option><option value="completed">Completed</option><option value="failed">Failed</option>
              </select>
              <Button className="rounded-xl bg-primary text-primary-foreground" onClick={() => { setPage(1); void load(); }}>Apply</Button>
            </div>
          </CardContent>
        ) : (
          <CardContent className="grid grid-cols-1 gap-4 lg:grid-cols-4">
            <label className="text-xs text-muted-foreground">Test period starts on/after
              <input className={`${fieldClass} mt-1`} type="date" value={fundedFilters.start_date_from} onChange={(e)=>setFundedFilters((p)=>({...p,start_date_from:e.target.value}))} />
            </label>
            <label className="text-xs text-muted-foreground">Test period ends on/before
              <input className={`${fieldClass} mt-1`} type="date" value={fundedFilters.start_date_to} onChange={(e)=>setFundedFilters((p)=>({...p,start_date_to:e.target.value}))} />
            </label>
            <label className="text-xs text-muted-foreground">Status
              <select className={`${fieldClass} mt-1`} value={fundedFilters.status} onChange={(e)=>setFundedFilters((p)=>({...p,status:e.target.value}))}>
                <option value="">All statuses</option>
                {FUNDED_STATUSES.map((s) => <option key={s} value={s}>{s}</option>)}
              </select>
            </label>
            <div className="flex items-end">
              <Button className="rounded-xl bg-primary text-primary-foreground" onClick={() => { setPage(1); void load(); }}>Apply</Button>
            </div>
          </CardContent>
        )}
      </Card>

      <Card className="rounded-xl border border-border/50 bg-card/30 shadow-xl backdrop-blur-xl">
        <CardHeader><CardTitle>{tab === "standard" ? "Backtest Results" : "Funded Backtest Runs"}</CardTitle></CardHeader>
        <CardContent>
          {loading ? <div className="h-40 animate-pulse rounded-xl bg-card/20" /> : (tab === "standard" ? items.length === 0 : fundedItems.length === 0) ? (
            <div className="flex h-40 items-center justify-center text-muted-foreground">No backtests found</div>
          ) : tab === "standard" ? (
            <div className="admin-table-scroll overflow-x-auto">
              <table className="admin-data-table min-w-full text-sm">
                <thead>
                  <tr className="border-b border-border/40 text-left text-muted-foreground">
                    {['Strategy','User','Instrument','TF','PnL','Return','Win Rate','Trades','Created','Actions'].map((h)=><th key={h} className="px-3 py-3 font-medium">{h}</th>)}
                  </tr>
                </thead>
                <tbody>
                  {items.map((row) => (
                    <tr key={row.id} className="border-b border-border/20">
                      <td className="px-3 py-3">{row.strategy_name || row.strategy_id || '—'}</td>
                      <td className="px-3 py-3">{row.user_email || row.user_name || '—'}</td>
                      <td className="px-3 py-3">{row.instrument_symbol || '—'}</td>
                      <td className="px-3 py-3">{row.timeframe || '—'}</td>
                      <td className="px-3 py-3">{formatMoney(row.net_profit)}</td>
                      <td className="px-3 py-3">{formatPercent(row.total_return)}</td>
                      <td className="px-3 py-3">{formatPercent(row.win_rate)}</td>
                      <td className="px-3 py-3">{row.total_trades || 0}</td>
                      <td className="px-3 py-3">{formatDateTimeIST(row.created_at)}</td>
                      <td className="px-3 py-3">
                        <Button size="sm" variant="outline" className="rounded-xl" asChild>
                          <Link href={`/admin/backtest-report/${row.id}`}><Eye className="mr-2 h-4 w-4" />View</Link>
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="admin-table-scroll overflow-x-auto">
              <table className="admin-data-table min-w-full text-sm">
                <thead>
                  <tr className="border-b border-border/40 text-left text-muted-foreground">
                    {['Account','Strategy','Instrument','TF','Status','Final Balance','Return','Max DD','Created','Actions'].map((h)=><th key={h} className="px-3 py-3 font-medium">{h}</th>)}
                  </tr>
                </thead>
                <tbody>
                  {fundedItems.map((row) => (
                    <tr key={row.id} className="border-b border-border/20">
                      <td className="px-3 py-3">{row.account_name || '—'}{row.provider_name ? <span className="block text-xs text-muted-foreground">{row.provider_name}</span> : null}</td>
                      <td className="px-3 py-3">{row.strategy_name || row.strategy_id || '—'}</td>
                      <td className="px-3 py-3">{row.instrument_symbol || '—'}</td>
                      <td className="px-3 py-3">{row.timeframe || '—'}</td>
                      <td className="px-3 py-3">{row.status}</td>
                      <td className="px-3 py-3">{formatMoney(row.final_balance, row.account_currency)}</td>
                      <td className="px-3 py-3">{formatPercent(row.return_pct)}</td>
                      <td className="px-3 py-3">{formatPercent(row.max_drawdown_pct)}</td>
                      <td className="px-3 py-3">{row.created_at ? formatDateTimeIST(row.created_at) : '—'}</td>
                      <td className="px-3 py-3">
                        <Button size="sm" variant="outline" className="rounded-xl" asChild>
                          <Link href={`/funded-backtest-report/${row.id}`}><Eye className="mr-2 h-4 w-4" />View</Link>
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {total > pageSize && (
            <div className="mt-4 flex items-center justify-between text-sm text-muted-foreground">
              <span>Page {page} of {totalPages} · {total} runs</span>
              <div className="flex gap-2">
                <Button variant="outline" size="sm" className="rounded-xl" disabled={page <= 1 || loading} onClick={() => setPage((p) => Math.max(1, p - 1))}>Previous</Button>
                <Button variant="outline" size="sm" className="rounded-xl" disabled={page >= totalPages || loading} onClick={() => setPage((p) => p + 1)}>Next</Button>
              </div>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

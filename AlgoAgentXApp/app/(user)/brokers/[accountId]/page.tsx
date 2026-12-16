"use client";

import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { AlertTriangle, Info, WifiOff } from "lucide-react";
import { PageShell } from "@/components/ui/PageShell";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useToast } from "@/components/shared/toast";
import DailyPnlMonthCalendar from "@/components/backtest-report/DailyPnlMonthCalendar";
import { compactMoney } from "@/components/backtest-history/calendar-utils";
import { AddBrokerDialog } from "@/components/brokers/AddBrokerDialog";
import { AccountCharts } from "@/components/brokers/AccountCharts";
import { AccountStatCards } from "@/components/brokers/AccountStatCards";
import { AccountStatistics } from "@/components/brokers/AccountStatistics";
import { AccountTopBar } from "@/components/brokers/AccountTopBar";
import { AccountTrades, ClosedTradesTable } from "@/components/brokers/AccountTrades";
import { FundedLimits } from "@/components/brokers/FundedLimits";
import { FundedProgress } from "@/components/brokers/FundedProgress";
import { ManageBrokerMenu } from "@/components/brokers/ManageBrokerMenu";
import { ANALYTICS_PROVIDERS, brokerCodeOf, formatAmount, statusOf } from "@/components/brokers/broker-utils";
import { readFilters, resolveFilters, writeFilters, type OverviewFilterState } from "@/components/brokers/overview-filters";
import { useBrokerAccounts } from "@/components/brokers/useBrokerAccounts";
import { brokerAnalyticsApi, type AccountAnalytics, type AccountTrade, type BrokerSyncStatus } from "@/lib/api/broker-analytics";
import { formatDateIST, formatDateTimeIST } from "@/lib/timezone";
import type { BrokerAccount } from "@/types/live-trading";

const SYNC_POLL_MS = 3000;

function Notice({ tone, icon, children }: { tone: "info" | "warn" | "error"; icon?: React.ReactNode; children: React.ReactNode }) {
  const cls = tone === "error" ? "border-rose-400/30 bg-rose-500/10 text-rose-100" : tone === "warn" ? "border-amber-400/30 bg-amber-400/10 text-amber-100" : "border-white/10 bg-white/5 text-purple-100";
  return <div className={`flex items-start gap-2 rounded-xl border px-4 py-3 text-sm ${cls}`}>{icon}<div className="min-w-0">{children}</div></div>;
}

function AccountOverview() {
  const params = useParams<{ accountId: string }>();
  const accountId = String(params?.accountId || "");
  const router = useRouter();
  const searchParams = useSearchParams();
  const { showToast } = useToast();
  const { providers, brokers, agentStatuses, usage, loading: brokersLoading, reload } = useBrokerAccounts();

  const search = searchParams?.toString() || "";
  const filters = useMemo(() => readFilters(new URLSearchParams(search)), [search]);
  const apiFilters = useMemo(() => resolveFilters(filters), [filters]);

  const [data, setData] = useState<AccountAnalytics | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [sync, setSync] = useState<BrokerSyncStatus | null>(null);
  const [starting, setStarting] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [dialog, setDialog] = useState<{ editing: BrokerAccount; token: string } | null>(null);
  const [dayView, setDayView] = useState<{ day: string; rows: AccountTrade[]; loading: boolean } | null>(null);
  const wasActive = useRef(false);

  const broker = brokers.find((b) => b.id === accountId) || null;
  const provider = broker ? brokerCodeOf(broker) : data?.account.provider || "";
  const syncSupported = ANALYTICS_PROVIDERS.has(provider);
  const currency = String(data?.account.financial?.currency || "");

  // Database read only: never contacts the broker.
  const loadAnalytics = useCallback(async () => {
    if (!accountId) return;
    try {
      setLoading(true);
      const result = await brokerAnalyticsApi.getAnalytics(accountId, apiFilters);
      setData(result);
      setSync(result.sync);
      setError(null);
    } catch (err: any) {
      setError(err?.response?.status === 404 ? "Broker account not found" : err?.message || "Could not load account statistics");
    } finally {
      setLoading(false);
    }
  }, [accountId, apiFilters]);

  useEffect(() => { void loadAnalytics(); }, [loadAnalytics]);

  // While a sync runs, check its progress in our database (not at the broker).
  useEffect(() => {
    if (!sync?.active) return;
    wasActive.current = true;
    const timer = window.setInterval(async () => {
      try {
        setSync(await brokerAnalyticsApi.getSyncStatus(accountId));
      } catch {
        // keep polling; the next tick retries
      }
    }, SYNC_POLL_MS);
    return () => window.clearInterval(timer);
  }, [sync?.active, accountId]);

  useEffect(() => {
    if (!sync || sync.active || !wasActive.current) return;
    wasActive.current = false;
    if (sync.status === "SUCCESS") showToast("Sync finished. Statistics updated.", "success");
    else if (sync.status === "FAILED" || sync.status === "SKIPPED") showToast(sync.last_error || "Sync failed. Previous data kept.", "error");
    void loadAnalytics();
    void reload();
    setRefreshKey((value) => value + 1);
  }, [sync, loadAnalytics, reload, showToast]);

  const startSync = async () => {
    try {
      setStarting(true);
      const result = await brokerAnalyticsApi.startSync(accountId);
      setSync(result);
      if (!result.active) await loadAnalytics();
    } catch (err: any) {
      showToast(err?.message || "Could not start the sync", "error");
      await loadAnalytics();
    } finally {
      setStarting(false);
    }
  };

  const setFilters = (next: OverviewFilterState) => router.replace(`/brokers/${accountId}${writeFilters(next)}`, { scroll: false });
  const selectAccount = (id: string) => { if (id !== accountId) router.push(`/brokers/${id}${writeFilters(filters)}`); };

  const openDay = async (day: string) => {
    setDayView({ day, rows: [], loading: true });
    try {
      const result = await brokerAnalyticsApi.getTrades(accountId, { ...apiFilters, from: day, to: day }, 1, 100);
      setDayView({ day, rows: result.rows, loading: false });
    } catch {
      setDayView({ day, rows: [], loading: false });
    }
  };

  const calendarDays = useMemo(() => (data?.statistics?.calendar.days || []).map((d) => ({ key: d.date, pnl: Number(d.pnl), trades: d.trades, wins: d.wins, losses: d.losses })), [data]);
  const symbol = currency === "USD" ? "$" : currency === "EUR" ? "€" : currency === "GBP" ? "£" : currency === "INR" ? "₹" : "";

  if (!brokersLoading && !broker && (error || !loading)) {
    return (
      <PageShell>
        <Notice tone="error" icon={<AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />}>
          {error || "Broker account not found"}. <Link href="/brokers" className="font-semibold underline">Back to Brokers</Link>
        </Notice>
      </PageShell>
    );
  }
  if (!broker) {
    return <PageShell><div className="h-32 animate-pulse rounded-2xl border border-white/10 bg-white/[0.04]" /></PageShell>;
  }

  const status = statusOf(broker, agentStatuses[broker.id]);
  const stats = data?.statistics;
  const syncing = starting || Boolean(sync?.active);
  const neverSynced = syncSupported && !sync?.last_synced_at;
  const agentOffline = provider === "MT5" && (status === "AGENT_OFFLINE" || sync?.error_code === "AGENT_OFFLINE");

  return (
    <PageShell>
      <AccountTopBar
        account={broker}
        accounts={brokers}
        status={status}
        sync={sync}
        syncSupported={syncSupported}
        syncing={syncing}
        onSync={() => void startSync()}
        filters={filters}
        symbols={data?.symbols || []}
        tags={data?.tags || []}
        onFilters={setFilters}
        onSelectAccount={selectAccount}
        manage={<ManageBrokerMenu broker={broker} onChanged={reload} onEdit={(b) => setDialog({ editing: b, token: "" })} onTokenGenerated={(b, token) => setDialog({ editing: b, token })} onDeleted={() => router.push("/brokers")} />}
      />

      {error ? <Notice tone="error" icon={<AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />}>{error}</Notice> : null}

      {!syncSupported ? (
        <>
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4"><p className="text-xs uppercase tracking-wide text-purple-200/80">Balance</p><p className="mt-1 text-2xl font-bold text-white">{formatAmount(data?.account.financial?.balance == null ? null : Number(data.account.financial.balance), currency)}</p></div>
            <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4"><p className="text-xs uppercase tracking-wide text-purple-200/80">Equity</p><p className="mt-1 text-2xl font-bold text-white">{formatAmount(data?.account.financial?.equity == null ? null : Number(data.account.financial.equity), currency)}</p></div>
          </div>
          <Notice tone="info" icon={<Info className="mt-0.5 h-4 w-4 shrink-0" />}>Detailed statistics are not available for this broker yet. Use Manage for connection actions.</Notice>
        </>
      ) : (
        <>
          {syncing ? <Notice tone="info" icon={<Info className="mt-0.5 h-4 w-4 shrink-0" />}>Syncing with the broker. The statistics below stay visible and update when the sync finishes.</Notice> : null}
          {!syncing && agentOffline ? (
            <Notice tone="warn" icon={<WifiOff className="mt-0.5 h-4 w-4 shrink-0" />}>Agent offline{sync?.last_synced_at ? `, last synced at ${formatDateTimeIST(sync.last_synced_at)}` : ""}. Start the AlgoAgentX MT5 Agent, then click Sync.</Notice>
          ) : !syncing && (sync?.status === "FAILED" || sync?.status === "SKIPPED") ? (
            <Notice tone="warn" icon={<AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />}>Last sync {sync.status === "SKIPPED" ? "was skipped" : "failed"}: {sync.last_error || "unknown error"}. The last saved statistics are shown{sync.cooldown_seconds ? "; Sync is available again shortly" : "; you can click Sync again"}.</Notice>
          ) : null}
          {neverSynced && !syncing ? <Notice tone="info" icon={<Info className="mt-0.5 h-4 w-4 shrink-0" />}>Click Sync to load your trade history. This page never contacts the broker on its own.</Notice> : null}
          {data?.history && !data.history.complete ? <Notice tone="warn" icon={<AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />}>Incomplete history: the broker report returned only the most recent closes{data.history.from ? ` (from ${formatDateIST(data.history.from)})` : ""}. Older trades are not included in these statistics.</Notice> : null}

          {data ? <AccountStatCards data={data} /> : <div className="h-40 animate-pulse rounded-2xl border border-white/10 bg-white/[0.04]" />}
        </>
      )}

      {data?.funded?.progress ? <FundedProgress progress={data.funded.progress} currency={currency} /> : null}
      {data?.funded ? <FundedLimits daily={data.funded} currency={currency} /> : null}

      {syncSupported && data && stats ? (
        <>
          <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
            <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
              <h2 className="font-semibold text-white">Calendar</h2>
              <span className="text-xs text-purple-200/70">{provider === "MT5" ? "Days by broker server date" : "Days by account timezone (UTC unless set)"} · weeks Monday to Sunday{data.history?.from ? ` · history from ${formatDateIST(data.history.from)}` : ""}</span>
            </div>
            <DailyPnlMonthCalendar
              days={calendarDays}
              startAt="latest"
              weekTotals
              formatMoney={(v) => formatAmount(v, currency, true)}
              formatCompact={(v) => compactMoney(v, symbol, currency)}
              onDayClick={(key) => void openDay(key)}
              emptyTitle={data.has_trades ? "No closed trades for these filters" : "No closed trades yet"}
              emptyHint={data.has_trades ? "Change the filters to see more days." : neverSynced ? "Click Sync to load your trade history." : "Closed trades appear here after the next sync."}
            />
          </div>
          {stats.summary.total_trades ? (
            <>
              <AccountCharts stats={stats} currency={currency} />
              <AccountStatistics stats={stats} currency={currency} />
            </>
          ) : null}
          <AccountTrades
            accountId={accountId}
            filters={apiFilters}
            currency={currency}
            openPositions={data.open_positions?.rows || []}
            openAsOf={data.open_positions?.as_of || null}
            timeBasis={data.history?.time_basis}
            refreshKey={refreshKey}
            onJournalSaved={() => void loadAnalytics()}
          />
        </>
      ) : null}

      <Dialog open={dayView !== null} onOpenChange={(open) => { if (!open) setDayView(null); }}>
        <DialogContent className="max-w-4xl">
          <DialogHeader>
            <DialogTitle className="text-white">Trades closed on {dayView?.day}</DialogTitle>
            <DialogDescription>{dayView?.loading ? "Loading..." : `${dayView?.rows.length || 0} trade${dayView?.rows.length === 1 ? "" : "s"}`}</DialogDescription>
          </DialogHeader>
          {dayView && !dayView.loading ? (dayView.rows.length ? <ClosedTradesTable rows={dayView.rows} currency={currency} timeBasis={data?.history?.time_basis} /> : <p className="text-sm text-purple-200">No trades.</p>) : null}
        </DialogContent>
      </Dialog>

      <AddBrokerDialog
        open={dialog !== null}
        onOpenChange={(open) => { if (!open) setDialog(null); }}
        providers={providers}
        editing={dialog?.editing || null}
        agentStatus={dialog ? agentStatuses[dialog.editing.id] : null}
        initialToken={dialog?.token || ""}
        usage={usage}
        onChanged={async () => { await reload(); await loadAnalytics(); }}
      />
    </PageShell>
  );
}

export default function AccountOverviewPage() {
  return (
    <Suspense fallback={<PageShell><div className="h-32 animate-pulse rounded-2xl border border-white/10 bg-white/[0.04]" /></PageShell>}>
      <AccountOverview />
    </Suspense>
  );
}

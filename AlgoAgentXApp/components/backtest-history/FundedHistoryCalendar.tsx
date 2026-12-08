"use client";

import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { AlertTriangle, CalendarDays, CheckCircle2, ExternalLink, Info, Loader2, RefreshCcw, ShieldCheck, XCircle } from "lucide-react";

import {
  CalendarRangeBar,
  MonthNavigator,
  WEEKDAYS,
  cellBackground,
  compactMoney,
  currentMonthRange,
  monthGrid,
  monthLabel,
  monthOf,
  pnlTone,
  todayKeyIST,
  useMonthNavigation,
  type CalendarRange,
} from "@/components/backtest-history/calendar-utils";
import { money, percent, statusClass, statusLabel } from "@/components/funded-backtest/report-utils";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { formatErrorMessage, parseApiError } from "@/lib/api/error";
import {
  fundedReportingApi,
  type FundedCalendar,
  type FundedCalendarDay,
  type FundedCalendarDayStatus,
  type FundedHistoryCalendarDay,
  type FundedHistoryCalendarResponse,
  type FundedHistoryFilterQuery,
} from "@/lib/api/funded-backtests";
import { currencySymbolForCode, formatNumber } from "@/lib/formatters";
import { formatDateIST } from "@/lib/timezone";

const STATUS_META: Record<FundedCalendarDayStatus, { label: string; className: string }> = {
  QUALIFYING: { label: "Qualifying", className: "bg-emerald-400" },
  PARTIAL: { label: "Partly qualifying", className: "bg-amber-300" },
  NOT_QUALIFYING: { label: "Not qualifying", className: "bg-slate-400" },
  FAILED: { label: "Rule failure", className: "bg-rose-500" },
  NO_TRADES: { label: "No trades", className: "bg-transparent border border-slate-500" },
};

type Props = {
  /** Funded history filters (account profile, strategy, instrument, status, run dates). */
  filters?: FundedHistoryFilterQuery;
  activeFilterCount?: number;
};

export default function FundedHistoryCalendar({ filters, activeFilterCount = 0 }: Props) {
  const query = useMemo(() => filters ?? {}, [filters]);
  const [range, setRange] = useState<CalendarRange>(currentMonthRange);
  const [data, setData] = useState<FundedHistoryCalendarResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [currency, setCurrency] = useState<string | null>(null);

  const [selectedDay, setSelectedDay] = useState<string | null>(null);
  const [detail, setDetail] = useState<FundedHistoryCalendarDay | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const { from, to } = range;
  useEffect(() => {
    let current = true;
    setLoading(true);
    setError(null);
    fundedReportingApi
      .getHistoryCalendar({ ...query, calendar_from: from, calendar_to: to })
      .then((res) => current && setData(res))
      .catch((err) => current && setError(formatErrorMessage(parseApiError(err))))
      .finally(() => current && setLoading(false));
    return () => {
      current = false;
    };
  }, [query, from, to, reloadKey]);

  const calendars = useMemo(() => data?.calendars ?? [], [data]);
  useEffect(() => {
    setCurrency((prev) => {
      if (!calendars.length) return null;
      if (prev && calendars.some((c) => c.currency === prev)) return prev;
      return (calendars.find((c) => c.days.length) ?? calendars[0]).currency;
    });
  }, [calendars]);

  const calendar: FundedCalendar | null = calendars.find((c) => c.currency === currency) ?? null;
  const code = calendar?.currency || "USD";
  const symbol = currencySymbolForCode(code);
  const { viewMonth, canPrev, canNext, go } = useMonthNavigation(range, setRange);

  const dayMap = useMemo(() => new Map((calendar?.days ?? []).map((d) => [d.date, d])), [calendar]);
  const grid = useMemo(() => monthGrid(viewMonth), [viewMonth]);
  const maxAbs = useMemo(
    () => grid.flat().reduce((max, key) => Math.max(max, key ? Math.abs(dayMap.get(key)?.pnl ?? 0) : 0), 0),
    [grid, dayMap],
  );
  const today = todayKeyIST();
  const inRange = (key: string) => key >= range.from && key <= range.to;

  const openDay = async (key: string) => {
    if (!calendar) return;
    setSelectedDay(key);
    setDetail(null);
    setDetailError(null);
    setDetailLoading(true);
    try {
      setDetail(await fundedReportingApi.getHistoryCalendarDay({ ...query, date: key, currency: calendar.currency }));
    } catch (err) {
      setDetailError(formatErrorMessage(parseApiError(err)));
    } finally {
      setDetailLoading(false);
    }
  };

  const s = calendar?.summary;
  const rangeLabel = range.mode === "month" ? monthLabel(monthOf(range.from)) : `${formatDateIST(range.from)} – ${formatDateIST(range.to)}`;
  const stats = [
    { label: "Total PnL", value: s ? money(s.total_pnl, code) : "—", tone: s ? pnlTone(s.total_pnl) : "", hint: s ? `${s.total_trades} trades · ${s.winning_trades}W / ${s.losing_trades}L` : "" },
    { label: "Trading Days", value: s ? formatNumber(s.trading_days, 0) : "—", tone: "", hint: s ? `${s.calendar_days} recorded · ${s.qualifying_days} qualifying` : "" },
    { label: "Profitable Days", value: s ? formatNumber(s.profitable_days, 0) : "—", tone: "text-emerald-300", hint: s ? `${s.losing_days} losing days` : "" },
    { label: "Failed Days", value: s ? formatNumber(s.failed_days, 0) : "—", tone: s?.failed_days ? "text-rose-300" : "", hint: s?.worst_daily_drawdown_pct != null ? `Worst daily DD ${percent(s.worst_daily_drawdown_pct)}` : "Days with a rule breach" },
    { label: "Best Day", value: s?.best_day ? money(s.best_day.pnl, code) : "—", tone: "text-emerald-300", hint: s?.best_day ? `${formatDateIST(s.best_day.date)} · ${percent(s.best_day.return_pct)}` : "No profitable day" },
    { label: "Worst Day", value: s?.worst_day ? money(s.worst_day.pnl, code) : "—", tone: "text-rose-300", hint: s?.worst_day ? `${formatDateIST(s.worst_day.date)} · ${percent(s.worst_day.return_pct)}` : "No losing day" },
  ];

  return (
    <Card className="rounded-xl border border-border/50 bg-card/30 shadow-xl backdrop-blur-xl">
      <CardHeader className="space-y-4">
        <div className="flex flex-col gap-3 xl:flex-row xl:items-start xl:justify-between">
          <div>
            <CardTitle className="flex items-center gap-2 text-foreground">
              <ShieldCheck className="h-5 w-5 text-emerald-300" />
              Funded Account Calendar
            </CardTitle>
            <CardDescription>
              Daily funded-account snapshots ({rangeLabel})
              {activeFilterCount > 0 ? ` · ${activeFilterCount} filter${activeFilterCount === 1 ? "" : "s"} applied` : ""}.
            </CardDescription>
          </div>
          <CalendarRangeBar range={range} onRangeChange={setRange} />
        </div>
        <div className="flex items-start gap-2 rounded-xl border border-sky-400/30 bg-sky-500/10 px-3 py-2 text-xs text-sky-100">
          <Info className="mt-0.5 h-4 w-4 shrink-0" />
          <p>
            <span className="font-semibold">Simulated funded-account balances — not live profit and not Standard backtest PnL.</span>{" "}
            Each day sums the persisted daily snapshots of your funded runs on that account trading day (per each profile&apos;s rule
            timezone). Daily return is weighted by account balance; drawdown shows the worst single account. Currencies are never
            combined, and overlapping runs on the same day are added together.
          </p>
        </div>
      </CardHeader>

      <CardContent className="space-y-4">
        {error && !loading && (
          <div className="flex items-start justify-between gap-3 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
            <p>{error}</p>
            <Button size="sm" variant="outline" onClick={() => setReloadKey((k) => k + 1)} className="rounded-lg border-rose-400/50 bg-rose-500/10 text-rose-200 hover:bg-rose-500/20">
              <RefreshCcw className="mr-1 h-3.5 w-3.5" /> Retry
            </Button>
          </div>
        )}

        {calendars.length > 1 && (
          <div className="flex flex-wrap items-center gap-2" role="tablist" aria-label="Account currency">
            <span className="text-xs text-muted-foreground">Account currency:</span>
            {calendars.map((c) => (
              <button key={c.currency} type="button" role="tab" aria-selected={c.currency === currency} onClick={() => setCurrency(c.currency)}
                className={`rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${c.currency === currency ? "border-emerald-300/50 bg-emerald-300/10 text-emerald-100" : "border-border/50 bg-card/20 text-muted-foreground hover:text-foreground"}`}>
                {currencySymbolForCode(c.currency)} {c.currency}
                <span className="ml-1.5 font-normal opacity-70">{c.runs} runs</span>
              </button>
            ))}
          </div>
        )}

        {calendar && calendar.profiles.length > 0 && (
          <div className="flex flex-wrap gap-1.5 text-[11px]">
            <span className="text-muted-foreground">Accounts:</span>
            {calendar.profiles.map((p) => (
              <span key={p.profile_id ?? p.name} className="rounded-full border border-border/50 bg-card/20 px-2 py-0.5 text-foreground"
                title={[p.provider_name, p.challenge_type].filter(Boolean).join(" · ")}>
                {p.name}
                {p.account_size != null ? ` · ${money(p.account_size, code)}` : ""} · {p.runs} run{p.runs === 1 ? "" : "s"}
              </span>
            ))}
          </div>
        )}

        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
          {stats.map((stat) => (
            <div key={stat.label} className="rounded-xl border border-border/50 bg-card/20 p-3">
              <p className="text-xs text-muted-foreground">{stat.label}</p>
              <p className={`mt-1 truncate text-lg font-semibold ${loading ? "animate-pulse text-muted-foreground" : stat.tone || "text-foreground"}`}>{stat.value}</p>
              {stat.hint && <p className="mt-0.5 truncate text-[11px] text-muted-foreground">{stat.hint}</p>}
            </div>
          ))}
        </div>

        {!!s?.overlapping_days && (
          <div className="flex items-start gap-2 rounded-xl border border-amber-400/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-100">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <p>
              {s.overlapping_days} day{s.overlapping_days === 1 ? "" : "s"} combine more than one funded run. Filter by a single account
              profile, strategy and market for one account&apos;s exact daily path.
            </p>
          </div>
        )}

        <div className="rounded-xl border border-border/50 bg-card/20 p-3">
          <MonthNavigator month={viewMonth} canPrev={canPrev} canNext={canNext} loading={loading} onGo={go} />
          <div className="grid grid-cols-7 gap-1 md:gap-1.5">
            {WEEKDAYS.map((name) => (
              <div key={name} className="pb-1 text-center text-[10px] font-semibold uppercase tracking-wide text-muted-foreground sm:text-xs">{name}</div>
            ))}
            {grid.flat().map((key, index) => {
              if (!key) return <div key={`blank-${index}`} className="min-h-[60px] sm:min-h-[96px]" />;
              const day = dayMap.get(key);
              const active = inRange(key);
              const clickable = active && !!day;
              return (
                <button key={key} type="button" disabled={!clickable} onClick={() => clickable && void openDay(key)}
                  title={day ? dayTitle(key, day, code) : formatDateIST(key)}
                  style={active && day ? { backgroundColor: cellBackground(day.pnl, maxAbs) } : undefined}
                  className={[
                    "relative flex min-h-[60px] flex-col rounded-lg border p-1 text-left transition sm:min-h-[96px] sm:p-2",
                    active ? "border-border/50" : "border-transparent opacity-35",
                    day?.status === "FAILED" && active ? "border-rose-500/70" : "",
                    clickable ? "cursor-pointer hover:border-violet-300/60 hover:ring-1 hover:ring-violet-300/40" : "cursor-default",
                    key === today ? "ring-1 ring-violet-400/60" : "",
                  ].join(" ")}>
                  <span className="flex items-center justify-between text-[10px] text-muted-foreground sm:text-xs">
                    {Number(key.slice(8))}
                    {active && day && <span className={`h-2 w-2 rounded-full ${STATUS_META[day.status].className}`} aria-label={STATUS_META[day.status].label} />}
                  </span>
                  {active && day && (
                    <>
                      <span className={`mt-auto truncate text-[10px] font-semibold sm:text-sm ${pnlTone(day.pnl)}`}>{compactMoney(day.pnl, symbol, code)}</span>
                      <span className={`hidden truncate text-[10px] sm:block ${pnlTone(day.pnl)}`}>{percent(day.return_pct)}</span>
                      <span className="hidden truncate text-[10px] text-muted-foreground sm:block">
                        <span className="text-emerald-300">{day.winning_trades}W</span>/<span className="text-rose-300">{day.losing_trades}L</span>
                        {day.worst_daily_drawdown_pct != null ? ` · DD ${percent(day.worst_daily_drawdown_pct, 1)}` : ""}
                      </span>
                    </>
                  )}
                </button>
              );
            })}
          </div>
          <div className="mt-3 flex flex-wrap gap-3 text-[11px] text-muted-foreground">
            {(Object.keys(STATUS_META) as FundedCalendarDayStatus[]).map((k) => (
              <span key={k} className="inline-flex items-center gap-1.5"><span className={`h-2 w-2 rounded-full ${STATUS_META[k].className}`} />{STATUS_META[k].label}</span>
            ))}
          </div>
          {!loading && !error && (!calendar || !calendar.days.length) && (
            <p className="mt-3 text-center text-xs text-muted-foreground">
              No funded daily snapshots in this range{activeFilterCount ? " for the current filters" : ""}.
            </p>
          )}
        </div>
      </CardContent>

      <Dialog open={!!selectedDay} onOpenChange={(open) => !open && setSelectedDay(null)}>
        <DialogContent className="max-h-[90vh] max-w-6xl overflow-y-auto border-border/50 bg-background/95 backdrop-blur-xl">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-foreground">
              <CalendarDays className="h-5 w-5 text-emerald-300" />
              {selectedDay ? formatDateIST(selectedDay) : ""} · {code} funded accounts
            </DialogTitle>
            <DialogDescription>Persisted daily snapshots of each funded run on this trading day. Simulated, not live account activity.</DialogDescription>
          </DialogHeader>
          {detailLoading ? (
            <div className="flex items-center justify-center gap-2 py-10 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" /> Loading accounts…</div>
          ) : detailError ? (
            <div className="flex items-start justify-between gap-3 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
              <p>{detailError}</p>
              {selectedDay && <Button size="sm" variant="outline" onClick={() => void openDay(selectedDay)}>Retry</Button>}
            </div>
          ) : detail ? (
            <FundedDayDetail detail={detail} />
          ) : null}
        </DialogContent>
      </Dialog>
    </Card>
  );
}

const dayTitle = (key: string, day: FundedCalendarDay, code: string) =>
  [
    `${formatDateIST(key)}: ${money(day.pnl, code)} (${percent(day.return_pct)})`,
    `${day.trades} trades (${day.winning_trades}W/${day.losing_trades}L)`,
    day.worst_daily_drawdown_pct != null ? `worst daily DD ${percent(day.worst_daily_drawdown_pct)}` : null,
    `${day.qualifying_accounts}/${day.trading_accounts} trading accounts qualifying`,
    day.failed_accounts ? `${day.failed_accounts} rule failure(s)` : null,
    day.accounts > 1 ? `${day.accounts} runs combined` : null,
  ].filter(Boolean).join(" · ");

function FundedDayDetail({ detail }: { detail: FundedHistoryCalendarDay }) {
  const code = detail.currency;
  const s = detail.summary;
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
        {[
          { label: "Day PnL", value: money(s.pnl, code), tone: pnlTone(s.pnl) },
          { label: "Daily Return", value: percent(s.return_pct), tone: pnlTone(s.pnl) },
          { label: "Trades", value: `${s.trades} (${s.winning_trades}W / ${s.losing_trades}L)`, tone: "text-foreground" },
          { label: "Qualifying", value: `${s.qualifying_accounts} / ${s.accounts}`, tone: "text-foreground" },
          { label: "Rule Failures", value: String(s.failed_accounts), tone: s.failed_accounts ? "text-rose-300" : "text-foreground" },
        ].map((item) => (
          <div key={item.label} className="rounded-xl border border-border/50 bg-card/20 p-3">
            <p className="text-xs text-muted-foreground">{item.label}</p>
            <p className={`mt-1 text-base font-semibold ${item.tone}`}>{item.value}</p>
          </div>
        ))}
      </div>
      <div className="responsive-table-wrapper overflow-x-auto rounded-xl border border-border/50">
        <Table className="min-w-[1050px]">
          <TableHeader>
            <TableRow className="border-border/50 hover:bg-transparent">
              <TableHead>Account</TableHead>
              <TableHead>Strategy · Market</TableHead>
              <TableHead>Phase</TableHead>
              <TableHead className="text-right">Start Balance</TableHead>
              <TableHead className="text-right">Day PnL</TableHead>
              <TableHead className="text-right">Return</TableHead>
              <TableHead className="text-right">Daily DD</TableHead>
              <TableHead className="text-right">Trades</TableHead>
              <TableHead>Qualifying</TableHead>
              <TableHead>Run Status</TableHead>
              <TableHead />
            </TableRow>
          </TableHeader>
          <TableBody>
            {detail.accounts.map((a) => {
              const snap = a.snapshot;
              const pnl = Number(snap.day_pnl) || 0;
              return (
                <TableRow key={a.funded_backtest_id} className="border-border/30 text-foreground">
                  <TableCell>
                    <p className="text-sm font-medium">{a.account_name || "Funded Account"}</p>
                    <p className="text-[11px] text-muted-foreground">{[a.provider_name, a.challenge_type, a.account_size != null ? money(a.account_size, a.account_currency) : null].filter(Boolean).join(" · ") || "—"}</p>
                  </TableCell>
                  <TableCell className="max-w-[200px]">
                    <p className="truncate text-xs font-medium">{a.strategy_name || a.strategy_id || "—"}</p>
                    <p className="text-[11px] text-muted-foreground">{a.instrument_symbol || a.instrument_id || "—"} · {a.timeframe || "—"}</p>
                  </TableCell>
                  <TableCell className="text-xs">{a.phase_name || "—"}</TableCell>
                  <TableCell className="text-right text-xs">{money(snap.start_balance, a.account_currency)}</TableCell>
                  <TableCell className={`text-right text-xs font-semibold ${pnlTone(pnl)}`}>{money(snap.day_pnl, a.account_currency)}</TableCell>
                  <TableCell className={`text-right text-xs ${pnlTone(pnl)}`}>{percent(snap.day_return_pct)}</TableCell>
                  <TableCell className="text-right text-xs">{percent(snap.daily_drawdown_pct)}</TableCell>
                  <TableCell className="text-right text-xs">{snap.trades_count ?? 0} ({snap.winning_trades ?? 0}W/{snap.losing_trades ?? 0}L)</TableCell>
                  <TableCell className="text-xs">
                    {snap.failure_reason ? (
                      <span className="inline-flex items-center gap-1 text-rose-300" title={String(snap.failure_reason)}><XCircle className="h-3.5 w-3.5" />Failed</span>
                    ) : snap.qualifying_day ? (
                      <span className="inline-flex items-center gap-1 text-emerald-300"><CheckCircle2 className="h-3.5 w-3.5" />Yes</span>
                    ) : (
                      <span className="text-muted-foreground">No</span>
                    )}
                  </TableCell>
                  <TableCell><span className={`inline-flex rounded-full border px-2 py-0.5 text-[11px] font-semibold ${statusClass(a.run_status)}`}>{statusLabel(a.run_status)}</span></TableCell>
                  <TableCell>
                    <Button variant="outline" size="sm" asChild>
                      <Link href={`/funded-backtest-report/${a.funded_backtest_id}`}><ExternalLink className="mr-1 h-3.5 w-3.5" />Report</Link>
                    </Button>
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </div>
      {detail.accounts.some((a) => a.snapshot.failure_reason) && (
        <div className="space-y-1 rounded-xl border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-100">
          {detail.accounts.filter((a) => a.snapshot.failure_reason).map((a) => (
            <p key={a.funded_backtest_id}><span className="font-semibold">{a.account_name || "Funded Account"}:</span> {String(a.snapshot.failure_reason)}</p>
          ))}
        </div>
      )}
    </div>
  );
}

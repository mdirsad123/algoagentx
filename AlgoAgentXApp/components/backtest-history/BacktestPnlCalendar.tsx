"use client";

import { useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import {
  AlertTriangle,
  CalendarDays,
  ChevronLeft,
  ChevronRight,
  ExternalLink,
  Info,
  Loader2,
  RefreshCcw,
  TrendingDown,
  TrendingUp,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  backtestsApi,
  type BacktestHistoryAnalyticsResponse,
  type BacktestHistoryDayBreakdown,
  type BacktestHistoryFilterQuery,
  type BacktestPnlCalendar as CalendarData,
  type BacktestPnlCalendarDay,
} from "@/lib/api/backtests";
import { formatErrorMessage, parseApiError } from "@/lib/api/error";
import { formatCurrency, formatNumber } from "@/lib/formatters";
import { dateKeyIST, formatDateIST, formatDateTimeIST } from "@/lib/timezone";

import {
  DAY_MS,
  WEEKDAYS,
  addDays,
  cellBackground,
  compactMoney,
  monthEndKey,
  monthLabel,
  monthOf,
  monthRange,
  monthStartKey,
  parseKey,
  pnlTone,
  presetRange,
  shiftMonth,
  todayKeyIST,
  type CalendarRange,
  type CalendarRangeMode,
} from "@/components/backtest-history/calendar-utils";

export { monthRange, todayKeyIST };
export type { CalendarRange, CalendarRangeMode };

// ---------------------------------------------------------------- component

type Props = {
  analytics: BacktestHistoryAnalyticsResponse | null;
  loading: boolean;
  error: string | null;
  onRetry: () => void;
  range: CalendarRange;
  onRangeChange: (range: CalendarRange) => void;
  /** Existing Standard history filters (already in API form); applied to the day breakdown too. */
  filterQuery: BacktestHistoryFilterQuery;
  activeFilterCount: number;
};

export default function BacktestPnlCalendar({
  analytics,
  loading,
  error,
  onRetry,
  range,
  onRangeChange,
  filterQuery,
  activeFilterCount,
}: Props) {
  const router = useRouter();
  const [viewMonth, setViewMonth] = useState(monthOf(range.to));
  const [currency, setCurrency] = useState<string | null>(null);
  const [customFrom, setCustomFrom] = useState(range.from);
  const [customTo, setCustomTo] = useState(range.to);
  const [customError, setCustomError] = useState<string | null>(null);

  const [selectedDay, setSelectedDay] = useState<string | null>(null);
  const [breakdown, setBreakdown] = useState<BacktestHistoryDayBreakdown | null>(null);
  const [breakdownLoading, setBreakdownLoading] = useState(false);
  const [breakdownError, setBreakdownError] = useState<string | null>(null);

  // Keep the visible month inside the selected range.
  useEffect(() => {
    if (range.mode === "month") {
      setViewMonth(monthOf(range.from));
      return;
    }
    setViewMonth((current) => (current < monthOf(range.from) || current > monthOf(range.to) ? monthOf(range.to) : current));
  }, [range]);

  const calendars = useMemo(() => analytics?.calendars ?? [], [analytics]);
  useEffect(() => {
    if (!calendars.length) {
      setCurrency(null);
      return;
    }
    setCurrency((current) => {
      if (current && calendars.some((c) => c.currency === current)) return current;
      return (calendars.find((c) => c.days.length) ?? calendars[0]).currency;
    });
  }, [calendars]);

  const calendar: CalendarData | null = calendars.find((c) => c.currency === currency) ?? null;
  const symbol = calendar?.currency_symbol || "₹";

  const dayMap = useMemo(() => {
    const map = new Map<string, BacktestPnlCalendarDay>();
    (calendar?.days ?? []).forEach((day) => map.set(day.date, day));
    return map;
  }, [calendar]);

  const grid = useMemo(() => {
    const first = parseKey(monthStartKey(viewMonth));
    const lead = (first.getUTCDay() + 6) % 7; // Monday-first
    const last = monthEndKey(viewMonth);
    const cells: Array<string | null> = Array.from({ length: lead }, () => null);
    for (let key = monthStartKey(viewMonth); key <= last; key = addDays(key, 1)) cells.push(key);
    while (cells.length % 7) cells.push(null);
    const weeks: Array<Array<string | null>> = [];
    for (let i = 0; i < cells.length; i += 7) weeks.push(cells.slice(i, i + 7));
    return weeks;
  }, [viewMonth]);

  const monthMaxAbs = useMemo(() => {
    let max = 0;
    grid.flat().forEach((key) => {
      const day = key ? dayMap.get(key) : undefined;
      if (day) max = Math.max(max, Math.abs(day.pnl));
    });
    return max;
  }, [grid, dayMap]);

  const today = todayKeyIST();
  const inRange = (key: string) => key >= range.from && key <= range.to;
  const canPrev = range.mode === "month" || viewMonth > monthOf(range.from);
  const canNext = range.mode === "month" || viewMonth < monthOf(range.to);

  const goMonth = (delta: number) => {
    const next = shiftMonth(viewMonth, delta);
    if (range.mode === "month") onRangeChange(monthRange(next));
    else setViewMonth(next);
  };

  const applyCustom = () => {
    if (!customFrom || !customTo) {
      setCustomError("Choose both dates.");
      return;
    }
    if (customFrom > customTo) {
      setCustomError("Start date must be on or before end date.");
      return;
    }
    if ((parseKey(customTo).getTime() - parseKey(customFrom).getTime()) / DAY_MS > 3660) {
      setCustomError("Range is limited to 10 years.");
      return;
    }
    setCustomError(null);
    onRangeChange({ mode: "custom", from: customFrom, to: customTo });
  };

  const openDay = async (key: string) => {
    if (!calendar) return;
    setSelectedDay(key);
    setBreakdown(null);
    setBreakdownError(null);
    setBreakdownLoading(true);
    try {
      const data = await backtestsApi.getHistoryDayBreakdown({ ...filterQuery, date: key, currency: calendar.currency });
      setBreakdown(data ?? null);
    } catch (err) {
      setBreakdownError(formatErrorMessage(parseApiError(err)));
    } finally {
      setBreakdownLoading(false);
    }
  };

  const summary = calendar?.summary;
  const rangeLabel =
    range.mode === "month" ? monthLabel(monthOf(range.from)) : `${formatDateIST(range.from)} – ${formatDateIST(range.to)}`;

  const rangeButton = (mode: CalendarRangeMode, label: string, onClick: () => void) => (
    <Button
      key={mode}
      type="button"
      size="sm"
      variant="outline"
      onClick={onClick}
      aria-pressed={range.mode === mode}
      className={`rounded-lg border-border/60 bg-card/20 text-foreground hover:bg-card/40 ${
        range.mode === mode ? "border-primary/50 bg-primary/15 text-violet-300" : ""
      }`}
    >
      {label}
    </Button>
  );

  return (
    <Card className="rounded-xl border border-border/50 bg-card/30 shadow-xl backdrop-blur-xl">
      <CardHeader className="space-y-4">
        <div className="flex flex-col gap-3 xl:flex-row xl:items-start xl:justify-between">
          <div>
            <CardTitle className="flex items-center gap-2 text-foreground">
              <CalendarDays className="h-5 w-5 text-violet-300" />
              Backtest PnL Calendar
            </CardTitle>
            <CardDescription>
              Daily results of completed backtests, grouped by IST trading day ({rangeLabel})
              {activeFilterCount > 0 ? ` · ${activeFilterCount} history filter${activeFilterCount === 1 ? "" : "s"} applied` : ""}.
            </CardDescription>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {rangeButton("month", "Month", () => onRangeChange(monthRange(monthOf(todayKeyIST()))))}
            {rangeButton("last7", "Last 7 Days", () => onRangeChange(presetRange("last7")))}
            {rangeButton("last30", "Last 30 Days", () => onRangeChange(presetRange("last30")))}
            {rangeButton("last90", "Last 90 Days", () => onRangeChange(presetRange("last90")))}
            {rangeButton("custom", "Custom", () => {
              setCustomFrom(range.from);
              setCustomTo(range.to);
              onRangeChange({ ...range, mode: "custom" });
            })}
          </div>
        </div>

        {range.mode === "custom" && (
          <div className="flex flex-col gap-2 rounded-xl border border-border/50 bg-card/20 p-3 sm:flex-row sm:items-end">
            <label className="flex flex-1 flex-col gap-1 text-xs text-muted-foreground">
              From (IST)
              <Input type="date" value={customFrom} max={customTo || undefined} onChange={(e) => setCustomFrom(e.target.value)}
                className="rounded-xl border-border/50 bg-card/20 text-foreground" />
            </label>
            <label className="flex flex-1 flex-col gap-1 text-xs text-muted-foreground">
              To (IST)
              <Input type="date" value={customTo} min={customFrom || undefined} onChange={(e) => setCustomTo(e.target.value)}
                className="rounded-xl border-border/50 bg-card/20 text-foreground" />
            </label>
            <Button type="button" onClick={applyCustom} className="rounded-xl bg-primary text-primary-foreground hover:bg-primary/90">
              Apply Range
            </Button>
            {customError && <p className="text-xs text-rose-300 sm:self-center">{customError}</p>}
          </div>
        )}

        <div className="flex items-start gap-2 rounded-xl border border-sky-400/30 bg-sky-500/10 px-3 py-2 text-xs text-sky-100">
          <Info className="mt-0.5 h-4 w-4 shrink-0" />
          <p>
            <span className="font-semibold">Aggregated backtest results — not live account profit.</span>{" "}
            Each day sums the simulated trades of every completed run in scope (by exit time, Asia/Kolkata). Runs that cover the
            same market period are added together, so overlapping runs can count the same market day more than once.
            Currencies are never combined.
          </p>
        </div>
      </CardHeader>

      <CardContent className="space-y-4">
        {error && !loading && (
          <div className="flex items-start justify-between gap-3 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
            <p>{error}</p>
            <Button size="sm" variant="outline" onClick={onRetry}
              className="rounded-lg border-rose-400/50 bg-rose-500/10 text-rose-200 hover:bg-rose-500/20">
              <RefreshCcw className="mr-1 h-3.5 w-3.5" />
              Retry
            </Button>
          </div>
        )}

        {calendars.length > 1 && (
          <div className="flex flex-wrap items-center gap-2" role="tablist" aria-label="Calendar currency">
            <span className="text-xs text-muted-foreground">Currency:</span>
            {calendars.map((c) => (
              <button
                key={c.currency}
                type="button"
                role="tab"
                aria-selected={c.currency === currency}
                onClick={() => setCurrency(c.currency)}
                className={`rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${
                  c.currency === currency
                    ? "border-emerald-300/50 bg-emerald-300/10 text-emerald-100"
                    : "border-border/50 bg-card/20 text-muted-foreground hover:text-foreground"
                }`}
              >
                {c.currency_symbol} {c.currency}
                <span className="ml-1.5 font-normal opacity-70">{c.completed_runs} runs</span>
              </button>
            ))}
          </div>
        )}

        {/* Range summary for the selected currency */}
        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
          {[
            {
              label: "Total PnL",
              value: summary ? formatCurrency(summary.total_pnl, symbol) : "—",
              tone: summary ? pnlTone(summary.total_pnl) : "",
              hint: summary ? `${formatNumber(summary.total_trades, 0)} trades · ${summary.winning_trades}W / ${summary.losing_trades}L` : "",
            },
            {
              label: "Profitable Days",
              value: summary ? formatNumber(summary.profitable_days, 0) : "—",
              tone: "text-emerald-300",
              hint: summary ? `of ${formatNumber(summary.trading_days, 0)} trading days` : "",
            },
            {
              label: "Losing Days",
              value: summary ? formatNumber(summary.losing_days, 0) : "—",
              tone: "text-rose-300",
              hint: summary && summary.flat_days ? `${summary.flat_days} flat` : "",
            },
            {
              label: "Avg Daily PnL",
              value: summary?.avg_daily_pnl != null ? formatCurrency(summary.avg_daily_pnl, symbol) : "—",
              tone: summary?.avg_daily_pnl != null ? pnlTone(summary.avg_daily_pnl) : "",
              hint: "Per trading day with trades",
            },
            {
              label: "Best Day",
              value: summary?.best_day ? formatCurrency(summary.best_day.pnl, symbol) : "—",
              tone: "text-emerald-300",
              hint: summary?.best_day ? formatDateIST(summary.best_day.date) : "No profitable day",
              icon: <TrendingUp className="h-3.5 w-3.5" />,
            },
            {
              label: "Worst Day",
              value: summary?.worst_day ? formatCurrency(summary.worst_day.pnl, symbol) : "—",
              tone: "text-rose-300",
              hint: summary?.worst_day ? formatDateIST(summary.worst_day.date) : "No losing day",
              icon: <TrendingDown className="h-3.5 w-3.5" />,
            },
          ].map((stat) => (
            <div key={stat.label} className="rounded-xl border border-border/50 bg-card/20 p-3">
              <p className="flex items-center gap-1 text-xs text-muted-foreground">
                {stat.icon}
                {stat.label}
              </p>
              <p className={`mt-1 truncate text-lg font-semibold ${loading ? "animate-pulse text-muted-foreground" : stat.tone || "text-foreground"}`}>
                {stat.value}
              </p>
              {stat.hint && <p className="mt-0.5 truncate text-[11px] text-muted-foreground">{stat.hint}</p>}
            </div>
          ))}
        </div>

        {!!summary?.overlapping_days && (
          <div className="flex items-start gap-2 rounded-xl border border-amber-400/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-100">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <p>
              {summary.overlapping_days} day{summary.overlapping_days === 1 ? "" : "s"} in this range include trades from more than one
              backtest. Their PnL is summed, which may double-count the same market moves. Narrow the history filters (for example,
              a single strategy and instrument) for a non-overlapping view.
            </p>
          </div>
        )}

        {/* Month grid */}
        <div className="rounded-xl border border-border/50 bg-card/20 p-3">
          <div className="mb-3 flex items-center justify-between gap-2">
            <Button size="sm" variant="outline" onClick={() => goMonth(-1)} disabled={!canPrev || loading} aria-label="Previous month"
              className="rounded-lg border-border/60 bg-card/20 text-foreground hover:bg-card/40">
              <ChevronLeft className="h-4 w-4" />
            </Button>
            <div className="flex items-center gap-2 text-sm font-semibold text-foreground">
              {monthLabel(viewMonth)}
              {loading && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />}
            </div>
            <Button size="sm" variant="outline" onClick={() => goMonth(1)} disabled={!canNext || loading} aria-label="Next month"
              className="rounded-lg border-border/60 bg-card/20 text-foreground hover:bg-card/40">
              <ChevronRight className="h-4 w-4" />
            </Button>
          </div>

          <div className="grid grid-cols-7 gap-1 md:grid-cols-8 md:gap-1.5">
            {WEEKDAYS.map((name) => (
              <div key={name} className="pb-1 text-center text-[10px] font-semibold uppercase tracking-wide text-muted-foreground sm:text-xs">
                {name}
              </div>
            ))}
            <div className="hidden pb-1 text-center text-xs font-semibold uppercase tracking-wide text-muted-foreground md:block">Week</div>

            {grid.map((week, weekIndex) => {
              const weekDays = week.filter((key): key is string => !!key && inRange(key)).map((key) => dayMap.get(key)).filter(Boolean) as BacktestPnlCalendarDay[];
              const weekPnl = weekDays.reduce((sum, d) => sum + d.pnl, 0);
              const weekTrades = weekDays.reduce((sum, d) => sum + d.trades, 0);
              return [
                ...week.map((key, i) => {
                  if (!key) return <div key={`blank-${weekIndex}-${i}`} className="min-h-[56px] sm:min-h-[84px]" />;
                  const day = dayMap.get(key);
                  const active = inRange(key);
                  const clickable = active && !!day;
                  const isToday = key === today;
                  return (
                    <button
                      key={key}
                      type="button"
                      disabled={!clickable}
                      onClick={() => clickable && void openDay(key)}
                      title={
                        day
                          ? `${formatDateIST(key)}: ${formatCurrency(day.pnl, symbol)} · ${day.trades} trades (${day.winning_trades}W/${day.losing_trades}L)${day.backtests > 1 ? ` · ${day.backtests} overlapping runs` : ""}`
                          : formatDateIST(key)
                      }
                      style={active && day ? { backgroundColor: cellBackground(day.pnl, monthMaxAbs) } : undefined}
                      className={[
                        "relative flex min-h-[56px] flex-col rounded-lg border p-1 text-left transition sm:min-h-[84px] sm:p-2",
                        active ? "border-border/50" : "border-transparent opacity-35",
                        clickable ? "cursor-pointer hover:border-violet-300/60 hover:ring-1 hover:ring-violet-300/40" : "cursor-default",
                        !day && active ? "bg-card/10" : "",
                        isToday ? "ring-1 ring-violet-400/60" : "",
                      ].join(" ")}
                    >
                      <span className="flex items-center justify-between text-[10px] text-muted-foreground sm:text-xs">
                        {Number(key.slice(8))}
                        {day && day.backtests > 1 && (
                          <span className="hidden rounded bg-amber-500/20 px-1 text-[9px] text-amber-200 sm:inline" title="Overlapping runs">
                            ×{day.backtests}
                          </span>
                        )}
                      </span>
                      {active && day && (
                        <>
                          <span className={`mt-auto truncate text-[10px] font-semibold sm:text-sm ${pnlTone(day.pnl)}`}>
                            {compactMoney(day.pnl, symbol, calendar?.currency || "INR")}
                          </span>
                          <span className="hidden truncate text-[10px] text-muted-foreground sm:block">
                            {day.trades} tr · <span className="text-emerald-300">{day.winning_trades}W</span>/
                            <span className="text-rose-300">{day.losing_trades}L</span>
                          </span>
                        </>
                      )}
                    </button>
                  );
                }),
                <div
                  key={`week-${weekIndex}`}
                  className="hidden min-h-[84px] flex-col justify-center rounded-lg border border-border/40 bg-card/10 p-2 text-right md:flex"
                >
                  {weekTrades ? (
                    <>
                      <span className={`truncate text-sm font-semibold ${pnlTone(weekPnl)}`}>
                        {compactMoney(weekPnl, symbol, calendar?.currency || "INR")}
                      </span>
                      <span className="text-[10px] text-muted-foreground">{weekTrades} trades</span>
                    </>
                  ) : (
                    <span className="text-[10px] text-muted-foreground">—</span>
                  )}
                </div>,
              ];
            })}
          </div>

          {!loading && !error && (!calendar || !calendar.days.length) && (
            <p className="mt-3 text-center text-xs text-muted-foreground">
              No completed backtest trades in this range{activeFilterCount ? " for the current filters" : ""}. The calendar only includes
              completed runs.
            </p>
          )}
          <p className="mt-3 text-[11px] text-muted-foreground">
            Click a day to see its trades. Days outside the selected range are dimmed. Times shown in IST (Asia/Kolkata).
          </p>
        </div>
      </CardContent>

      <Dialog open={!!selectedDay} onOpenChange={(open) => !open && setSelectedDay(null)}>
        <DialogContent className="max-h-[90vh] max-w-5xl overflow-y-auto border-border/50 bg-background/95 backdrop-blur-xl">
          <DialogHeader>
            <DialogTitle className="text-foreground">
              {selectedDay ? formatDateIST(selectedDay) : ""} · {calendar?.currency_symbol} {calendar?.currency}
            </DialogTitle>
            <DialogDescription>
              Simulated trades from completed backtests that closed on this IST trading day. Not live account activity.
            </DialogDescription>
          </DialogHeader>

          {breakdownLoading ? (
            <div className="flex items-center justify-center gap-2 py-10 text-sm text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" /> Loading trades…
            </div>
          ) : breakdownError ? (
            <div className="flex items-start justify-between gap-3 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
              <p>{breakdownError}</p>
              {selectedDay && (
                <Button size="sm" variant="outline" onClick={() => void openDay(selectedDay)}
                  className="rounded-lg border-rose-400/50 bg-rose-500/10 text-rose-200 hover:bg-rose-500/20">
                  Retry
                </Button>
              )}
            </div>
          ) : breakdown ? (
            <DayBreakdown breakdown={breakdown} onOpenReport={(id) => router.push(`/backtest-report/${id}`)} />
          ) : null}
        </DialogContent>
      </Dialog>
    </Card>
  );
}

function DayBreakdown({ breakdown, onOpenReport }: { breakdown: BacktestHistoryDayBreakdown; onOpenReport: (id: string) => void }) {
  const symbol = breakdown.currency_symbol || "₹";
  const s = breakdown.summary;
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        {[
          { label: "Day PnL", value: formatCurrency(s.pnl, symbol), tone: pnlTone(s.pnl) },
          { label: "Trades", value: formatNumber(s.trades, 0), tone: "text-foreground" },
          { label: "Winning / Losing", value: `${s.winning_trades} / ${s.losing_trades}`, tone: "text-foreground" },
          { label: "Backtests", value: formatNumber(s.backtests, 0), tone: s.backtests > 1 ? "text-amber-200" : "text-foreground" },
        ].map((item) => (
          <div key={item.label} className="rounded-xl border border-border/50 bg-card/20 p-3">
            <p className="text-xs text-muted-foreground">{item.label}</p>
            <p className={`mt-1 text-base font-semibold ${item.tone}`}>{item.value}</p>
          </div>
        ))}
      </div>

      {s.backtests > 1 && (
        <p className="rounded-lg border border-amber-400/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-100">
          This day combines {s.backtests} backtests. If they test the same market, the total counts those moves more than once.
        </p>
      )}

      <div>
        <h4 className="mb-2 text-sm font-semibold text-foreground">By backtest</h4>
        <div className="space-y-2">
          {breakdown.backtests.map((bt) => (
            <div key={bt.backtest_id}
              className="flex flex-col gap-2 rounded-xl border border-border/50 bg-card/20 p-3 sm:flex-row sm:items-center sm:justify-between">
              <div className="min-w-0">
                <p className="truncate text-sm font-medium text-foreground">{bt.strategy_name || "Strategy"}</p>
                <p className="text-xs text-muted-foreground">
                  {bt.instrument_symbol || "—"} · {bt.timeframe || "—"} · {bt.trades} trades ({bt.winning_trades}W/{bt.losing_trades}L)
                </p>
              </div>
              <div className="flex items-center gap-3">
                <span className={`text-sm font-semibold ${pnlTone(bt.pnl)}`}>{formatCurrency(bt.pnl, symbol)}</span>
                <Button size="sm" variant="outline" onClick={() => onOpenReport(bt.backtest_id)}
                  className="rounded-lg border-border/60 bg-card/20 text-foreground hover:bg-card/40">
                  <ExternalLink className="mr-1.5 h-3.5 w-3.5" />
                  Report
                </Button>
              </div>
            </div>
          ))}
        </div>
      </div>

      <div>
        <h4 className="mb-2 text-sm font-semibold text-foreground">Trades</h4>
        <div className="responsive-table-wrapper overflow-x-auto rounded-xl border border-border/50">
          <Table className="min-w-[760px]">
            <TableHeader>
              <TableRow className="border-border/50 hover:bg-transparent">
                <TableHead>Exit (IST)</TableHead>
                <TableHead>Strategy</TableHead>
                <TableHead>Side</TableHead>
                <TableHead className="text-right">Entry</TableHead>
                <TableHead className="text-right">Exit</TableHead>
                <TableHead className="text-right">PnL</TableHead>
                <TableHead>Exit Reason</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {breakdown.trades.map((trade, index) => (
                <TableRow key={`${trade.backtest_id}-${trade.id ?? index}`} className="border-border/30 text-foreground">
                  <TableCell className="whitespace-nowrap text-xs">{formatDateTimeIST(trade.exit_time || trade.entry_time)}</TableCell>
                  <TableCell className="max-w-[200px]">
                    <div className="truncate text-xs font-medium">{trade.strategy_name || "—"}</div>
                    <div className="text-[11px] text-muted-foreground">{trade.instrument_symbol || "—"} · {trade.timeframe || "—"}</div>
                  </TableCell>
                  <TableCell className="text-xs">{trade.side || "—"}</TableCell>
                  <TableCell className="text-right text-xs">{formatNumber(trade.entry_price, 2)}</TableCell>
                  <TableCell className="text-right text-xs">{formatNumber(trade.exit_price, 2)}</TableCell>
                  <TableCell className={`text-right text-xs font-semibold ${pnlTone(trade.pnl)}`}>{formatCurrency(trade.pnl, symbol)}</TableCell>
                  <TableCell className="text-xs text-muted-foreground">{trade.exit_reason || "—"}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
        {breakdown.truncated && (
          <p className="mt-2 text-xs text-muted-foreground">
            Showing the first {breakdown.trades.length} trades. Totals above include every trade on this day.
          </p>
        )}
      </div>
    </div>
  );
}

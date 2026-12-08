"use client";

import { useMemo, useState, type ReactNode } from "react";

import {
  MonthNavigator,
  WEEKDAYS,
  monthGrid,
  monthOf,
  shiftMonth,
} from "@/components/backtest-history/calendar-utils";

/** One trading day of a single report (Standard or Funded); never aggregated across runs. */
export type DailyPnlCalendarDay = {
  /** Trading date, yyyy-mm-dd. */
  key: string;
  pnl: number;
  trades: number;
  wins: number;
  losses: number;
  /** Optional small status marker (e.g. funded qualifying / breach). */
  badge?: ReactNode;
  /** Optional tooltip text appended to the default one. */
  note?: string;
};

type Props = {
  days: DailyPnlCalendarDay[];
  /** Full-precision money formatter for tooltips and the month summary. */
  formatMoney: (value: number) => string;
  /** Short money formatter for calendar cells. */
  formatCompact: (value: number) => string;
  onDayClick?: (key: string) => void;
};

const DATE_KEY = /^\d{4}-\d{2}-\d{2}$/;

const toneClass = (pnl: number) =>
  pnl > 0
    ? "border-emerald-500/35 bg-emerald-500/15 hover:bg-emerald-500/25"
    : pnl < 0
      ? "border-rose-500/35 bg-rose-500/15 hover:bg-rose-500/25"
      : "border-border/50 bg-background/30 hover:bg-background/40";

const pnlText = (pnl: number) => (pnl > 0 ? "text-emerald-300" : pnl < 0 ? "text-rose-300" : "text-muted-foreground");

/** Monthly grid of one report's daily PnL, with previous/next month navigation. */
export default function DailyPnlMonthCalendar({ days, formatMoney, formatCompact, onDayClick }: Props) {
  const dayMap = useMemo(() => {
    const map = new Map<string, DailyPnlCalendarDay>();
    days.forEach((day) => {
      if (DATE_KEY.test(day.key)) map.set(day.key, day);
    });
    return map;
  }, [days]);

  const keys = useMemo(() => Array.from(dayMap.keys()).sort(), [dayMap]);
  const firstMonth = keys.length ? monthOf(keys[0]) : null;
  const lastMonth = keys.length ? monthOf(keys[keys.length - 1]) : null;

  const [month, setMonth] = useState<string | null>(null);
  const viewMonth = month && firstMonth && lastMonth && month >= firstMonth && month <= lastMonth ? month : firstMonth;

  const monthSummary = useMemo(() => {
    let pnl = 0;
    let active = 0;
    let green = 0;
    let red = 0;
    if (viewMonth) {
      keys.forEach((key) => {
        if (monthOf(key) !== viewMonth) return;
        const day = dayMap.get(key)!;
        pnl += day.pnl;
        active += 1;
        if (day.pnl > 0) green += 1;
        else if (day.pnl < 0) red += 1;
      });
    }
    return { pnl, active, green, red };
  }, [dayMap, keys, viewMonth]);

  if (!viewMonth || !firstMonth || !lastMonth) {
    return (
      <div className="rounded-xl border border-dashed border-border/50 bg-background/20 px-4 py-10 text-center">
        <p className="font-semibold text-foreground">No daily PnL data available</p>
        <p className="mt-1 text-sm text-muted-foreground">This report has no daily records to show in the calendar.</p>
      </div>
    );
  }

  const go = (delta: number) => setMonth(shiftMonth(viewMonth, delta));

  return (
    <div className="space-y-3">
      <MonthNavigator
        month={viewMonth}
        canPrev={viewMonth > firstMonth}
        canNext={viewMonth < lastMonth}
        loading={false}
        onGo={go}
      />

      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <span>
          Month PnL <strong className={pnlText(monthSummary.pnl)}>{formatMoney(monthSummary.pnl)}</strong>
        </span>
        <span>
          Trading days <strong className="text-foreground">{monthSummary.active}</strong>
        </span>
        <span>
          <strong className="text-emerald-300">{monthSummary.green}</strong> green ·{" "}
          <strong className="text-rose-300">{monthSummary.red}</strong> red
        </span>
      </div>

      <div className="grid grid-cols-7 gap-1 sm:gap-1.5" role="grid" aria-label="Daily PnL calendar">
        {WEEKDAYS.map((weekday) => (
          <div key={weekday} className="pb-1 text-center text-[10px] font-semibold uppercase tracking-wide text-muted-foreground sm:text-xs">
            {weekday}
          </div>
        ))}
        {monthGrid(viewMonth).flat().map((key, index) => {
          if (!key) return <div key={`pad-${index}`} className="min-h-[56px] sm:min-h-[84px]" />;
          const day = dayMap.get(key);
          const dayNumber = Number(key.slice(8));
          if (!day) {
            return (
              <div key={key} className="min-h-[56px] rounded-lg border border-border/20 bg-background/10 p-1 text-[10px] text-muted-foreground/60 sm:min-h-[84px] sm:p-2 sm:text-xs">
                {dayNumber}
              </div>
            );
          }
          const title = [
            key,
            `PnL ${formatMoney(day.pnl)}`,
            `${day.trades} trade${day.trades === 1 ? "" : "s"} · W ${day.wins} / L ${day.losses}`,
            day.note,
          ].filter(Boolean).join("\n");
          const content = (
            <>
              <div className="flex items-start justify-between gap-1">
                <span className="text-[10px] font-semibold text-foreground sm:text-xs">{dayNumber}</span>
                {day.badge}
              </div>
              <p className={`mt-1 truncate text-[10px] font-bold sm:text-sm ${pnlText(day.pnl)}`}>{formatCompact(day.pnl)}</p>
              <p className="mt-0.5 hidden truncate text-[11px] text-muted-foreground sm:block">
                {day.trades} trade{day.trades === 1 ? "" : "s"}
              </p>
              <p className="hidden truncate text-[11px] sm:block">
                <span className="text-emerald-300">{day.wins}W</span>
                <span className="text-muted-foreground"> / </span>
                <span className="text-rose-300">{day.losses}L</span>
              </p>
            </>
          );
          const className = `min-h-[56px] min-w-0 rounded-lg border p-1 text-left transition sm:min-h-[84px] sm:p-2 ${toneClass(day.pnl)}`;
          return onDayClick ? (
            <button key={key} type="button" title={title} onClick={() => onDayClick(key)} className={`${className} cursor-pointer`}>
              {content}
            </button>
          ) : (
            <div key={key} title={title} className={className}>
              {content}
            </div>
          );
        })}
      </div>

      <div className="flex flex-wrap items-center gap-3 text-[11px] text-muted-foreground">
        <span className="inline-flex items-center gap-1.5"><span className="h-2.5 w-2.5 rounded-sm border border-emerald-500/40 bg-emerald-500/30" />Profitable</span>
        <span className="inline-flex items-center gap-1.5"><span className="h-2.5 w-2.5 rounded-sm border border-rose-500/40 bg-rose-500/30" />Losing</span>
        <span className="inline-flex items-center gap-1.5"><span className="h-2.5 w-2.5 rounded-sm border border-border/60 bg-background/40" />Flat</span>
        {onDayClick ? <span>Click a day for details.</span> : null}
      </div>
    </div>
  );
}

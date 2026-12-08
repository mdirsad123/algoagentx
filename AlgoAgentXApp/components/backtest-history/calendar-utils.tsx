"use client";

import { useState } from "react";
import { ChevronLeft, ChevronRight, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { dateKeyIST } from "@/lib/timezone";

// ---------------------------------------------------------------- date keys (yyyy-mm-dd)

export const DAY_MS = 86_400_000;
export const parseKey = (key: string) => {
  const [y, m, d] = key.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d));
};
export const toKey = (value: Date) => value.toISOString().slice(0, 10);
export const addDays = (key: string, days: number) => toKey(new Date(parseKey(key).getTime() + days * DAY_MS));
export const monthOf = (key: string) => key.slice(0, 7);
export const monthStartKey = (month: string) => `${month}-01`;
export const monthEndKey = (month: string) => {
  const [y, m] = month.split("-").map(Number);
  return toKey(new Date(Date.UTC(y, m, 0)));
};
export const shiftMonth = (month: string, delta: number) => {
  const [y, m] = month.split("-").map(Number);
  return toKey(new Date(Date.UTC(y, m - 1 + delta, 1))).slice(0, 7);
};
export const monthLabel = (month: string) =>
  new Intl.DateTimeFormat("en-IN", { month: "long", year: "numeric", timeZone: "UTC" }).format(parseKey(monthStartKey(month)));
export const todayKeyIST = () => dateKeyIST(new Date());

export type CalendarRangeMode = "month" | "last7" | "last30" | "last90" | "custom";
export type CalendarRange = { mode: CalendarRangeMode; from: string; to: string };

export const monthRange = (month: string): CalendarRange => ({ mode: "month", from: monthStartKey(month), to: monthEndKey(month) });
export const currentMonthRange = () => monthRange(monthOf(todayKeyIST()));

export const presetRange = (mode: "last7" | "last30" | "last90"): CalendarRange => {
  const days = mode === "last7" ? 7 : mode === "last30" ? 30 : 90;
  const to = todayKeyIST();
  return { mode, from: addDays(to, -(days - 1)), to };
};

export const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

/** Monday-first weeks of a month; null pads the leading/trailing cells. */
export const monthGrid = (month: string): Array<Array<string | null>> => {
  const lead = (parseKey(monthStartKey(month)).getUTCDay() + 6) % 7;
  const last = monthEndKey(month);
  const cells: Array<string | null> = Array.from({ length: lead }, () => null);
  for (let key = monthStartKey(month); key <= last; key = addDays(key, 1)) cells.push(key);
  while (cells.length % 7) cells.push(null);
  const weeks: Array<Array<string | null>> = [];
  for (let i = 0; i < cells.length; i += 7) weeks.push(cells.slice(i, i + 7));
  return weeks;
};

// ---------------------------------------------------------------- formatting

export const compactMoney = (value: number, symbol: string, currency: string) => {
  const formatted = new Intl.NumberFormat(currency === "INR" ? "en-IN" : "en-US", {
    notation: "compact",
    maximumFractionDigits: Math.abs(value) < 1000 ? 2 : 1,
  }).format(Math.abs(value));
  return `${value < 0 ? "-" : value > 0 ? "+" : ""}${symbol}${formatted}`;
};

export const pnlTone = (value: number) => (value > 0 ? "text-emerald-300" : value < 0 ? "text-rose-300" : "text-muted-foreground");

export const cellBackground = (pnl: number, maxAbs: number) => {
  if (!maxAbs || pnl === 0) return undefined;
  const alpha = 0.08 + 0.32 * Math.min(Math.abs(pnl) / maxAbs, 1);
  return pnl > 0 ? `rgba(16, 185, 129, ${alpha.toFixed(3)})` : `rgba(244, 63, 94, ${alpha.toFixed(3)})`;
};

// ---------------------------------------------------------------- range controls

export function CalendarRangeBar({ range, onRangeChange }: { range: CalendarRange; onRangeChange: (range: CalendarRange) => void }) {
  const [customFrom, setCustomFrom] = useState(range.from);
  const [customTo, setCustomTo] = useState(range.to);
  const [customError, setCustomError] = useState<string | null>(null);

  const button = (mode: CalendarRangeMode, label: string, onClick: () => void) => (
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

  const applyCustom = () => {
    if (!customFrom || !customTo) return setCustomError("Choose both dates.");
    if (customFrom > customTo) return setCustomError("Start date must be on or before end date.");
    if ((parseKey(customTo).getTime() - parseKey(customFrom).getTime()) / DAY_MS > 3660) return setCustomError("Range is limited to 10 years.");
    setCustomError(null);
    onRangeChange({ mode: "custom", from: customFrom, to: customTo });
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        {button("month", "Month", () => onRangeChange(currentMonthRange()))}
        {button("last7", "Last 7 Days", () => onRangeChange(presetRange("last7")))}
        {button("last30", "Last 30 Days", () => onRangeChange(presetRange("last30")))}
        {button("last90", "Last 90 Days", () => onRangeChange(presetRange("last90")))}
        {button("custom", "Custom", () => {
          setCustomFrom(range.from);
          setCustomTo(range.to);
          onRangeChange({ ...range, mode: "custom" });
        })}
      </div>
      {range.mode === "custom" && (
        <div className="flex flex-col gap-2 rounded-xl border border-border/50 bg-card/20 p-3 sm:flex-row sm:items-end">
          <label className="flex flex-1 flex-col gap-1 text-xs text-muted-foreground">
            From
            <Input type="date" value={customFrom} max={customTo || undefined} onChange={(e) => setCustomFrom(e.target.value)}
              className="rounded-xl border-border/50 bg-card/20 text-foreground" />
          </label>
          <label className="flex flex-1 flex-col gap-1 text-xs text-muted-foreground">
            To
            <Input type="date" value={customTo} min={customFrom || undefined} onChange={(e) => setCustomTo(e.target.value)}
              className="rounded-xl border-border/50 bg-card/20 text-foreground" />
          </label>
          <Button type="button" onClick={applyCustom} className="rounded-xl bg-primary text-primary-foreground hover:bg-primary/90">
            Apply Range
          </Button>
          {customError && <p className="text-xs text-rose-300 sm:self-center">{customError}</p>}
        </div>
      )}
    </div>
  );
}

/** Month navigation: in Month mode it moves the range; otherwise it pages within the range. */
export function useMonthNavigation(range: CalendarRange, onRangeChange: (range: CalendarRange) => void) {
  const [viewMonth, setViewMonth] = useState(monthOf(range.to));
  const [lastRange, setLastRange] = useState(range);
  if (lastRange !== range) {
    // Keep the visible month inside a newly selected range (render-phase state sync).
    setLastRange(range);
    const next = range.mode === "month" ? monthOf(range.from) : viewMonth < monthOf(range.from) || viewMonth > monthOf(range.to) ? monthOf(range.to) : viewMonth;
    if (next !== viewMonth) setViewMonth(next);
  }
  const canPrev = range.mode === "month" || viewMonth > monthOf(range.from);
  const canNext = range.mode === "month" || viewMonth < monthOf(range.to);
  const go = (delta: number) => {
    const next = shiftMonth(viewMonth, delta);
    if (range.mode === "month") onRangeChange(monthRange(next));
    else setViewMonth(next);
  };
  return { viewMonth, canPrev, canNext, go };
}

export function MonthNavigator({ month, canPrev, canNext, loading, onGo }: {
  month: string; canPrev: boolean; canNext: boolean; loading: boolean; onGo: (delta: number) => void;
}) {
  return (
    <div className="mb-3 flex items-center justify-between gap-2">
      <Button size="sm" variant="outline" onClick={() => onGo(-1)} disabled={!canPrev || loading} aria-label="Previous month"
        className="rounded-lg border-border/60 bg-card/20 text-foreground hover:bg-card/40">
        <ChevronLeft className="h-4 w-4" />
      </Button>
      <div className="flex items-center gap-2 text-sm font-semibold text-foreground">
        {monthLabel(month)}
        {loading && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />}
      </div>
      <Button size="sm" variant="outline" onClick={() => onGo(1)} disabled={!canNext || loading} aria-label="Next month"
        className="rounded-lg border-border/60 bg-card/20 text-foreground hover:bg-card/40">
        <ChevronRight className="h-4 w-4" />
      </Button>
    </div>
  );
}

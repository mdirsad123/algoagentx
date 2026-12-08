"use client";

import { useCallback, useEffect, useState } from "react";

import BacktestPnlCalendar from "@/components/backtest-history/BacktestPnlCalendar";
import { currentMonthRange, type CalendarRange } from "@/components/backtest-history/calendar-utils";
import {
  backtestsApi,
  type BacktestHistoryAnalyticsResponse,
  type BacktestHistoryFilterQuery,
} from "@/lib/api/backtests";
import { formatErrorMessage, parseApiError } from "@/lib/api/error";

/** Standard full-history analytics + calendar for a set of history filters (one aggregate request). */
export function useStandardHistoryAnalytics(filterQuery: BacktestHistoryFilterQuery) {
  const [range, setRange] = useState<CalendarRange>(currentMonthRange);
  const [analytics, setAnalytics] = useState<BacktestHistoryAnalyticsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);

  // Depend on the dates only: switching the range mode (e.g. opening "Custom") must not refetch.
  const { from, to } = range;
  useEffect(() => {
    let current = true;
    setLoading(true);
    setError(null);
    backtestsApi
      .getHistoryAnalytics({ ...filterQuery, calendar_from: from, calendar_to: to })
      .then((data) => current && setAnalytics(data ?? null))
      .catch((err) => current && setError(formatErrorMessage(parseApiError(err))))
      .finally(() => current && setLoading(false));
    return () => {
      current = false;
    };
  }, [filterQuery, from, to, reloadKey]);

  const reload = useCallback(() => setReloadKey((key) => key + 1), []);
  return { analytics, loading, error, range, setRange, reload };
}

const NO_FILTERS: BacktestHistoryFilterQuery = {};

/** Standalone Standard PnL calendar (unfiltered), used by the All tab's source selector. */
export default function StandardPnlCalendarPanel() {
  const { analytics, loading, error, range, setRange, reload } = useStandardHistoryAnalytics(NO_FILTERS);
  return (
    <BacktestPnlCalendar
      analytics={analytics}
      loading={loading}
      error={error}
      onRetry={reload}
      range={range}
      onRangeChange={setRange}
      filterQuery={NO_FILTERS}
      activeFilterCount={0}
    />
  );
}

import type { AnalyticsFilters } from "@/lib/api/broker-analytics";

/** Overview filters live in the URL (?range=&from=&to=&symbol=&side=&tag=) so reload and Back keep them. */

export type DateRange = "all" | "month" | "7d" | "30d" | "90d" | "custom";
export type OverviewFilterState = { range: DateRange; from: string; to: string; symbol: string; side: "" | "LONG" | "SHORT"; tag: string };

export const EMPTY_FILTERS: OverviewFilterState = { range: "all", from: "", to: "", symbol: "", side: "", tag: "" };

export const RANGE_LABELS: Record<DateRange, string> = {
  all: "All time",
  month: "This month",
  "7d": "Last 7 days",
  "30d": "Last 30 days",
  "90d": "Last 90 days",
  custom: "Custom",
};

const DATE_KEY = /^\d{4}-\d{2}-\d{2}$/;
const pad = (n: number) => String(n).padStart(2, "0");
const keyOf = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;

export function readFilters(params: URLSearchParams | null): OverviewFilterState {
  const get = (name: string) => params?.get(name) || "";
  const range = (Object.keys(RANGE_LABELS) as DateRange[]).includes(get("range") as DateRange) ? (get("range") as DateRange) : "all";
  const side = get("side").toUpperCase();
  return {
    range,
    from: DATE_KEY.test(get("from")) ? get("from") : "",
    to: DATE_KEY.test(get("to")) ? get("to") : "",
    symbol: get("symbol"),
    side: side === "LONG" || side === "SHORT" ? side : "",
    tag: get("tag").slice(0, 30),
  };
}

export function writeFilters(state: OverviewFilterState): string {
  const params = new URLSearchParams();
  if (state.range !== "all") params.set("range", state.range);
  if (state.range === "custom") {
    if (state.from) params.set("from", state.from);
    if (state.to) params.set("to", state.to);
  }
  if (state.symbol) params.set("symbol", state.symbol);
  if (state.side) params.set("side", state.side);
  if (state.tag) params.set("tag", state.tag);
  const text = params.toString();
  return text ? `?${text}` : "";
}

/** Date range -> API filters. Relative ranges use the browser's local date. */
export function resolveFilters(state: OverviewFilterState, now = new Date()): AnalyticsFilters {
  const today = keyOf(now);
  const back = (days: number) => keyOf(new Date(now.getFullYear(), now.getMonth(), now.getDate() - (days - 1)));
  let from: string | null = null;
  let to: string | null = null;
  if (state.range === "month") { from = `${today.slice(0, 7)}-01`; to = today; }
  else if (state.range === "7d") { from = back(7); to = today; }
  else if (state.range === "30d") { from = back(30); to = today; }
  else if (state.range === "90d") { from = back(90); to = today; }
  else if (state.range === "custom") { from = state.from || null; to = state.to || null; }
  return { from, to, symbol: state.symbol || null, side: state.side || null, tag: state.tag || null };
}

export function activeFilterCount(state: OverviewFilterState) {
  return (state.range !== "all" ? 1 : 0) + (state.symbol ? 1 : 0) + (state.side ? 1 : 0) + (state.tag ? 1 : 0);
}

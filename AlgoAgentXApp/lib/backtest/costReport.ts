/**
 * Read-only helpers for showing stored trading-cost results in history and reports.
 *
 * Values are displayed exactly as the backend stored them. Nothing is derived or
 * reconstructed: a run that predates the cost model has no gross PnL or costs, and
 * is reported as unavailable instead of as zero.
 */
import type { CostModelSnapshot, RunCostSummaryFields, TradeCostFields } from "@/lib/api/backtests";

export const COST_UNAVAILABLE_MESSAGE = "Cost breakdown unavailable for this historical run.";
export const COST_NOT_APPLIED_MESSAGE = "Trading costs were not applied to this run.";

/** applied: totals stored · not_applied: run recorded costs as off · unavailable: no cost metadata. */
export type RunCostStatus = "applied" | "not_applied" | "unavailable";

export const costNumber = (value: unknown): number | null => {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
};

const asRecord = (value: unknown): Record<string, unknown> | null => {
  if (!value) return null;
  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value);
      return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
    } catch {
      return null;
    }
  }
  return typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
};

/** The `costs` section stored in a run's runtime snapshot, if any. */
export const runtimeCostsSnapshot = (runtimeSnapshot: unknown): CostModelSnapshot | null => {
  const costs = asRecord(asRecord(runtimeSnapshot)?.costs);
  return costs ? (costs as CostModelSnapshot) : null;
};

export function runCostStatus(summary?: RunCostSummaryFields | null, runtimeCosts?: CostModelSnapshot | null): RunCostStatus {
  if (summary && costNumber(summary.total_costs) !== null) return "applied";
  const model = asRecord(summary?.cost_model) as CostModelSnapshot | null;
  if (model?.enabled === false || runtimeCosts?.enabled === false) return "not_applied";
  return "unavailable";
}

/** Cost settings the run executed with: summary.cost_model first, then the runtime snapshot. */
export function runCostModel(summary?: RunCostSummaryFields | null, runtimeCosts?: CostModelSnapshot | null): CostModelSnapshot | null {
  const model = asRecord(summary?.cost_model) as CostModelSnapshot | null;
  if (model?.enabled) return model;
  return runtimeCosts?.enabled ? runtimeCosts : model;
}

export const costStatusMessage = (status: RunCostStatus): string | null =>
  status === "applied" ? null : status === "not_applied" ? COST_NOT_APPLIED_MESSAGE : COST_UNAVAILABLE_MESSAGE;

/** True when a trade row carries any stored cost field. */
export const tradeHasCosts = (trade?: Partial<TradeCostFields> | null): boolean =>
  Boolean(trade) && [trade!.total_cost, trade!.gross_pnl, trade!.spread_cost, trade!.commission_cost, trade!.slippage_cost].some((value) => costNumber(value) !== null);

const blank = (value: unknown): string | number => {
  const num = costNumber(value);
  return num === null ? "" : num;
};

export const RUN_COST_CSV_HEADERS = [
  "Gross PnL",
  "Spread Cost",
  "Commission Cost",
  "Slippage Cost",
  "Total Trading Costs",
  "Avg Cost / Trade",
  "Costs % of Gross Profit",
  "Price Basis",
  "Cost Status",
];

/** Empty cells (never 0) when costs were not applied or are unavailable. */
export function runCostCsvValues(summary?: RunCostSummaryFields | null, runtimeCosts?: CostModelSnapshot | null): Array<string | number> {
  const status = runCostStatus(summary, runtimeCosts);
  const statusLabel = status === "applied" ? "Applied" : status === "not_applied" ? "Not applied" : "Unavailable";
  if (status !== "applied") return ["", "", "", "", "", "", "", "", statusLabel];
  return [
    blank(summary?.gross_pnl),
    blank(summary?.total_spread_cost),
    blank(summary?.total_commission_cost),
    blank(summary?.total_slippage_cost),
    blank(summary?.total_costs),
    blank(summary?.avg_cost_per_trade),
    blank(summary?.costs_pct_of_gross_profit),
    String(runCostModel(summary, runtimeCosts)?.price_basis || ""),
    statusLabel,
  ];
}

export const TRADE_COST_CSV_HEADERS = [
  "Intended Entry",
  "Fill Entry",
  "Intended Exit",
  "Fill Exit",
  "Gross PnL",
  "Spread Cost",
  "Commission Cost",
  "Slippage Cost",
  "Total Cost",
];

export function tradeCostCsvValues(trade?: Partial<TradeCostFields> | null): Array<string | number> {
  return [
    blank(trade?.intended_entry_price),
    blank(trade?.fill_entry_price),
    blank(trade?.intended_exit_price),
    blank(trade?.fill_exit_price),
    blank(trade?.gross_pnl),
    blank(trade?.spread_cost),
    blank(trade?.commission_cost),
    blank(trade?.slippage_cost),
    blank(trade?.total_cost),
  ];
}

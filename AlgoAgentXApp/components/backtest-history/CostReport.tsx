"use client";

import { Info, Receipt } from "lucide-react";

import type { CostModelSnapshot, RunCostSummaryFields } from "@/lib/api/backtests";
import { costNumber, costStatusMessage, runCostModel, runCostStatus } from "@/lib/backtest/costReport";
import { formatCurrency } from "@/lib/formatters";

const SOURCE_LABEL: Record<string, string> = {
  USER: "user override",
  INSTRUMENT_DEFAULT: "instrument default",
  NOT_CONFIGURED: "not configured (0)",
};

const money = (value: unknown, symbol: string) => {
  const num = costNumber(value);
  return num === null ? "—" : formatCurrency(num, symbol);
};

/** Compact history cell: gross / costs for completed runs, or an honest status. */
export function HistoryCostCell({
  summary,
  currencySymbol,
  completed,
  runtimeCosts,
}: {
  summary: RunCostSummaryFields;
  currencySymbol: string;
  completed: boolean;
  runtimeCosts?: CostModelSnapshot | null;
}) {
  if (!completed) return <span className="text-muted-foreground">—</span>;
  const status = runCostStatus(summary, runtimeCosts);
  if (status !== "applied") {
    return (
      <span className="text-[11px] text-muted-foreground" title={costStatusMessage(status) || undefined}>
        {status === "not_applied" ? "Costs off" : "No breakdown"}
      </span>
    );
  }
  const breakdown = `Spread ${money(summary.total_spread_cost, currencySymbol)} · Commission ${money(summary.total_commission_cost, currencySymbol)} · Slippage ${money(summary.total_slippage_cost, currencySymbol)}`;
  return (
    <div className="space-y-0.5 text-right text-xs" title={breakdown} data-testid="history-cost-cell">
      <div className="text-muted-foreground">Gross {money(summary.gross_pnl, currencySymbol)}</div>
      <div className="text-amber-200">Costs −{money(summary.total_costs, currencySymbol)}</div>
    </div>
  );
}

/** Report panel: stored cost totals and the historical cost-model settings and price basis. */
export function CostBreakdownPanel({
  summary,
  currencySymbol,
  runtimeCosts,
  netPnl,
  title = "Trading costs",
  note,
}: {
  summary?: RunCostSummaryFields | null;
  currencySymbol: string;
  runtimeCosts?: CostModelSnapshot | null;
  netPnl?: number | null;
  title?: string;
  note?: string;
}) {
  const status = runCostStatus(summary, runtimeCosts);
  const message = costStatusMessage(status);
  if (status !== "applied") {
    return (
      <div className="flex items-start gap-2 rounded-xl border border-white/10 bg-white/[0.03] p-4 text-sm text-muted-foreground" data-testid="cost-breakdown-panel">
        <Info className="mt-0.5 h-4 w-4 shrink-0" />
        <span>{message}</span>
      </div>
    );
  }
  const model = runCostModel(summary, runtimeCosts);
  const pct = costNumber(summary?.costs_pct_of_gross_profit);
  const metrics: Array<[string, string, string?]> = [
    ["Net PnL", money(netPnl, currencySymbol), "after costs"],
    ["Gross PnL", money(summary?.gross_pnl, currencySymbol), "before costs"],
    ["Total costs", money(summary?.total_costs, currencySymbol)],
    ["Spread", money(summary?.total_spread_cost, currencySymbol)],
    ["Commission", money(summary?.total_commission_cost, currencySymbol)],
    ["Slippage", money(summary?.total_slippage_cost, currencySymbol)],
    ["Costs % of gross profit", pct === null ? "—" : `${pct.toFixed(2)}%`],
    ["Avg cost / trade", money(summary?.avg_cost_per_trade, currencySymbol)],
  ];
  const settings: Array<[string, string]> = model
    ? [
        ["Price basis", String(model.price_basis || "—")],
        ["Spread", `${model.spread_price ?? "—"} price units${model.sources?.spread_price ? ` · ${SOURCE_LABEL[model.sources.spread_price] || model.sources.spread_price}` : ""}`],
        ["Commission", `${model.commission_per_lot_round_turn ?? "—"} per lot round turn${model.sources?.commission_per_lot_round_turn ? ` · ${SOURCE_LABEL[model.sources.commission_per_lot_round_turn] || model.sources.commission_per_lot_round_turn}` : ""}`],
        ["Slippage", `${model.slippage_price ?? "—"} price units${model.sources?.slippage_price ? ` · ${SOURCE_LABEL[model.sources.slippage_price] || model.sources.slippage_price}` : ""}`],
        ["Slippage applies to", model.slippage_on === "NONE" ? "No slippage" : "Entries, stops and market exits"],
        ["Cost model", String(model.model_version || "—")],
      ]
    : [];
  return (
    <div className="space-y-3 rounded-xl border border-white/10 bg-white/[0.03] p-4" data-testid="cost-breakdown-panel">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="flex items-center gap-2 text-sm font-semibold"><Receipt className="h-4 w-4 text-purple-300" />{title}</h3>
        <span className="text-[11px] text-muted-foreground">Deducted from P&amp;L · not credits</span>
      </div>
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        {metrics.map(([label, value, hint]) => (
          <div key={label} className="rounded-lg border border-white/10 bg-black/10 px-3 py-2">
            <p className="text-[11px] text-muted-foreground">{label}{hint ? <span className="text-white/40"> · {hint}</span> : null}</p>
            <p className="mt-0.5 text-sm font-semibold">{value}</p>
          </div>
        ))}
      </div>
      {settings.length ? (
        <div className="grid gap-x-6 gap-y-1 border-t border-white/10 pt-3 text-xs sm:grid-cols-2" data-testid="cost-model-settings">
          {settings.map(([label, value]) => (
            <div key={label} className="flex justify-between gap-3">
              <span className="text-muted-foreground">{label}</span>
              <span className="text-right font-medium [overflow-wrap:anywhere]">{value}</span>
            </div>
          ))}
        </div>
      ) : null}
      {note ? <p className="text-[11px] text-muted-foreground">{note}</p> : null}
    </div>
  );
}

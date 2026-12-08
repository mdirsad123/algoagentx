"use client";

import { AlertTriangle, Info, Receipt } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import type { InstrumentOption } from "@/lib/api/backtests";
import {
  type CostFieldKey,
  type RunCostSummary,
  type SlippageOn,
  type TradingCostsEvaluation,
  type TradingCostsState,
  runUsedTradingCosts,
} from "@/lib/backtest/tradingCosts";
import { currencySymbolForCode, formatCurrency } from "@/lib/formatters";

const basisTone: Record<string, string> = {
  BID: "border-emerald-400/30 bg-emerald-500/10 text-emerald-100",
  MID: "border-amber-400/30 bg-amber-500/10 text-amber-100",
  ASK: "border-amber-400/30 bg-amber-500/10 text-amber-100",
  UNKNOWN: "border-rose-400/30 bg-rose-500/10 text-rose-100",
};

interface TradingCostsSectionProps {
  instrument: InstrumentOption | null | undefined;
  state: TradingCostsState;
  evaluation: TradingCostsEvaluation;
  onChange: (next: TradingCostsState) => void;
  disabled?: boolean;
}

/** Trading Costs form shared by the Standard and Funded workspaces. No cost math happens here. */
export function TradingCostsSection({ instrument, state, evaluation, onChange, disabled }: TradingCostsSectionProps) {
  const currency = instrument?.account_currency || "USD";
  const set = (patch: Partial<TradingCostsState>) => onChange({ ...state, ...patch });

  if (!instrument) {
    return <p className="text-sm text-muted-foreground">Select an instrument to see its trading-cost defaults.</p>;
  }
  if (!evaluation.applicable) {
    return (
      <div className="flex items-start gap-2 rounded-xl border border-white/10 bg-white/[0.03] p-3 text-sm text-muted-foreground">
        <Info className="mt-0.5 h-4 w-4 shrink-0" />
        <span>Trading costs apply to lot-based Forex/CFD instruments only. {instrument.symbol} runs without spread, commission or slippage.</span>
      </div>
    );
  }

  const fieldState: Record<CostFieldKey, string> = { spread: state.spread, commission: state.commission, slippage: state.slippage };

  return (
    <div className="space-y-4" data-testid="trading-costs-section">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <label className="flex items-center gap-2 text-sm font-medium">
          <Checkbox
            checked={evaluation.enabled}
            disabled={disabled}
            onCheckedChange={(checked) => set({ toggle: checked ? "on" : "off" })}
            aria-label="Apply trading costs"
          />
          Apply trading costs
        </label>
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <span>{evaluation.basisSource === "preview" ? "Candle price basis (verified)" : "Declared price basis"}</span>
          <Badge className={basisTone[evaluation.basis] || basisTone.UNKNOWN} data-testid="trading-costs-basis">
            {evaluation.basisSource === "preview" || evaluation.basisDeclared ? evaluation.basis : "Not declared"}
          </Badge>
        </div>
      </div>

      {evaluation.resolutionHint && (evaluation.enabled || evaluation.basisSource === "preview") ? (
        <div className="flex items-start gap-2 rounded-xl border border-amber-400/30 bg-amber-500/10 p-3 text-xs text-amber-100" data-testid="trading-costs-resolution">
          <Info className="mt-0.5 h-4 w-4 shrink-0" />
          <span>{evaluation.resolutionHint}</span>
        </div>
      ) : null}

      {evaluation.canOfferDefaults ? (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-400/30 bg-emerald-500/10 p-3 text-xs text-emerald-100" data-testid="trading-costs-offer">
          <span>Preview verified BID candles for this range. Apply this instrument&apos;s default spread, commission and slippage?</span>
          <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={() => set({ toggle: "on" })}>
            Apply instrument defaults
          </Button>
        </div>
      ) : null}

      {evaluation.enabled ? (
        <>
          <div className="grid gap-3 sm:grid-cols-3">
            {evaluation.fields.map((field) => {
              const unitLabel = field.unit === "price" ? "price units" : `${currency} / lot`;
              const placeholder = field.defaultValue !== null ? String(field.defaultValue) : "0";
              return (
                <div key={field.key} className="min-w-0 space-y-1.5">
                  <Label className="flex flex-wrap items-center gap-1.5 text-xs">
                    {field.label}
                    {field.usingDefault && field.defaultValue !== null && <Badge variant="outline" className="px-1.5 py-0 text-[10px]">Instrument default</Badge>}
                    {field.usingDefault && field.defaultValue === null && <Badge variant="outline" className="border-amber-400/30 px-1.5 py-0 text-[10px] text-amber-200">Not configured</Badge>}
                  </Label>
                  <Input
                    inputMode="decimal"
                    value={fieldState[field.key]}
                    placeholder={placeholder}
                    disabled={disabled || (field.key === "slippage" && state.slippageOn === "NONE")}
                    onChange={(event) => set({ [field.key]: event.target.value } as Partial<TradingCostsState>)}
                    aria-invalid={Boolean(field.error)}
                    className={field.error ? "border-rose-400/70" : undefined}
                  />
                  <p className={`text-[11px] ${field.error ? "text-rose-300" : field.warning ? "text-amber-200" : "text-muted-foreground"}`}>
                    {field.error || field.warning || `${unitLabel}${field.usingDefault ? (field.defaultValue !== null ? " · from Market Master" : " · 0 will be used") : " · your override"}`}
                  </p>
                </div>
              );
            })}
          </div>

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label className="text-xs">Slippage applies to</Label>
              <Select value={state.slippageOn} onValueChange={(value) => set({ slippageOn: value as SlippageOn })} disabled={disabled}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent className="border-white/20 bg-navy-800 text-white shadow-2xl">
                  <SelectItem value="ENTRY_AND_STOP">Entries, stop-loss and market exits</SelectItem>
                  <SelectItem value="NONE">No slippage</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="rounded-xl border border-white/10 bg-white/[0.03] p-3 text-[11px] leading-relaxed text-muted-foreground">
              Execution: buys fill at the ask (bid + spread), sells at the bid. Take-profit fills at the limit price without slippage. Leave a field empty to use the instrument default.
            </div>
          </div>

          {evaluation.blockReason ? (
            <div role="alert" className="flex items-start gap-2 rounded-xl border border-rose-400/30 bg-rose-500/10 p-3 text-sm text-rose-100" data-testid="trading-costs-error">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
              <span>{evaluation.blockReason} Set all costs to 0 or turn costs off to run.</span>
            </div>
          ) : evaluation.basisNote ? (
            <div className="flex items-start gap-2 rounded-xl border border-amber-400/30 bg-amber-500/10 p-3 text-xs text-amber-100" data-testid="trading-costs-basis-note">
              <Info className="mt-0.5 h-4 w-4 shrink-0" />
              <span>{evaluation.basisNote}</span>
            </div>
          ) : null}
        </>
      ) : (
        <p className="text-xs text-muted-foreground">
          {state.toggle === "off"
            ? "Costs are off: results use the candle price for fills and ignore spread, commission and slippage."
            : !evaluation.fields.some((field) => field.defaultValue !== null)
              ? "Costs are off: no cost defaults are configured for this instrument. Turn costs on to enter your own values."
              : evaluation.basisSource === "preview"
                ? evaluation.basis === "BID"
                  ? "Costs are off until you apply them."
                  : "Costs are off because the stored candles are not verified BID."
                : "Costs are off until you choose. Preview verifies the candle price basis for this range, then offers the instrument defaults when the data is BID."}
        </p>
      )}

      <p className="flex items-start gap-1.5 text-[11px] text-muted-foreground">
        <Receipt className="mt-0.5 h-3.5 w-3.5 shrink-0" />
        Trading costs reduce simulated P&amp;L and are calculated by the backend during the run; totals appear in the results. They are separate from the credits charged for running the backtest.
      </p>
    </div>
  );
}

/** Compact label for summary panels. */
export function tradingCostsSummaryLabel(evaluation: TradingCostsEvaluation): string {
  if (!evaluation.applicable) return "Not applicable";
  if (!evaluation.enabled) return "Off";
  if (evaluation.blocked) return "Fix trading costs";
  const parts = evaluation.fields.map((field) => {
    const value = field.override ?? field.defaultValue;
    return `${field.key === "commission" ? "Comm" : field.label} ${value === null ? "0" : value}${field.usingDefault && field.defaultValue !== null ? "*" : ""}`;
  });
  return parts.join(" · ");
}

/** Backend-reported cost totals for a finished run. Renders nothing for zero-cost/legacy runs. */
export function TradingCostsResult({ summary, currency }: { summary?: RunCostSummary | null; currency?: string | null }) {
  if (!runUsedTradingCosts(summary)) return null;
  const symbol = currencySymbolForCode(currency || "USD");
  const money = (value?: number | null) => (value === null || value === undefined ? "—" : formatCurrency(Number(value), symbol));
  const rows: Array<[string, string]> = [
    ["Gross P&L (before costs)", money(summary?.gross_pnl)],
    ["Spread", money(summary?.total_spread_cost)],
    ["Commission", money(summary?.total_commission_cost)],
    ["Slippage", money(summary?.total_slippage_cost)],
    ["Total trading costs", money(summary?.total_costs)],
    ["Avg cost / trade", money(summary?.avg_cost_per_trade)],
    ["Costs % of gross profit", summary?.costs_pct_of_gross_profit === null || summary?.costs_pct_of_gross_profit === undefined ? "—" : `${Number(summary.costs_pct_of_gross_profit).toFixed(2)}%`],
  ];
  return (
    <div className="rounded-xl border border-white/10 bg-white/[0.03] p-4" data-testid="trading-costs-result">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">Trading costs</h3>
        <span className="text-[11px] text-muted-foreground">
          Deducted from P&amp;L · price basis {String(summary?.cost_model?.price_basis || "—")} · not credits
        </span>
      </div>
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        {rows.map(([label, value]) => (
          <div key={label} className="rounded-lg border border-white/10 bg-black/10 px-3 py-2">
            <p className="text-[11px] text-muted-foreground">{label}</p>
            <p className="mt-0.5 text-sm font-semibold">{value}</p>
          </div>
        ))}
      </div>
    </div>
  );
}

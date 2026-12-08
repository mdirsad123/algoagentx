"use client";

import { useMemo, useState } from "react";
import { AlertCircle, AlertTriangle, Check, Copy, PencilLine, Plus, Trash2 } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import {
  builderIssues,
  computeWarmupBars,
  createIndicator,
  describeCondition,
  describeGroup,
  generateBuilderPython,
} from "@/lib/strategy-authoring/builder";
import {
  INDICATOR_CATALOG,
  INDICATOR_ORDER,
  PRICE_FIELDS,
  indicatorDisplayName,
  indicatorWarmup,
} from "@/lib/strategy-authoring/indicators";
import type {
  ConditionGroup,
  ExitConfig,
  IndicatorBuilderConfig,
  IndicatorConfig,
  IndicatorType,
  PriceField,
  RiskConfig,
  StopLossMode,
  StrategyCondition,
  StrategyMetadata,
  TrailingMode,
} from "@/types/strategy-authoring";
import { ConditionGroupEditor } from "./ConditionGroupEditor";
import { NumberField, RemoveButton, SectionCard, SelectField, Toggle } from "./fields";
import { PythonCodeEditor } from "./PythonCodeEditor";

interface IndicatorBuilderProps {
  config: IndicatorBuilderConfig;
  metadata: StrategyMetadata;
  onChange: (config: IndicatorBuilderConfig) => void;
  /** Hand the generated Python to the code editor method. */
  onOpenInEditor: (code: string) => void;
}

const SL_MODES: { value: StopLossMode; label: string }[] = [
  { value: "ATR", label: "ATR distance" },
  { value: "SWING", label: "Recent swing high / low" },
  { value: "FIXED_PERCENT", label: "Fixed % of entry price" },
];

const TRAILING_MODES: { value: TrailingMode; label: string }[] = [
  { value: "ATR_TRAIL", label: "ATR trail" },
  { value: "EMA20_TRAIL", label: "EMA(20) trail" },
  { value: "SWING_TRAIL", label: "Swing trail" },
];

/** Fraction <-> percent without float noise (0.007 * 100 → 0.7). */
const toPct = (fraction: number) => (Number.isNaN(fraction) ? Number.NaN : Number((fraction * 100).toFixed(6)));
const fromPct = (pct: number) => (Number.isNaN(pct) ? Number.NaN : Number((pct / 100).toFixed(8)));

const usesIndicator = (condition: StrategyCondition, id: string) =>
  [condition.left, condition.right].some((operand) => operand.kind === "indicator" && operand.indicatorId === id);

/** Entry conditions (long + short) that read the given indicator, labelled for the confirmation dialog. */
function dependentConditions(config: IndicatorBuilderConfig, id: string) {
  const sides: [string, ConditionGroup][] = [["Long entry", config.longEntry], ["Short entry", config.shortEntry]];
  return sides.flatMap(([side, group]) =>
    group.conditions
      .map((condition, index) => ({ condition, index }))
      .filter(({ condition }) => usesIndicator(condition, id))
      .map(({ condition, index }) => ({ key: condition.id, label: `${side} #${index + 1}`, text: describeCondition(condition, config.indicators) })),
  );
}

/** Remove an indicator and every condition that reads it, so no stale reference survives. */
function withoutIndicator(config: IndicatorBuilderConfig, id: string): IndicatorBuilderConfig {
  const strip = (group: ConditionGroup): ConditionGroup => ({ ...group, conditions: group.conditions.filter((c) => !usesIndicator(c, id)) });
  return {
    ...config,
    indicators: config.indicators.filter((indicator) => indicator.id !== id),
    longEntry: strip(config.longEntry),
    shortEntry: strip(config.shortEntry),
  };
}

/** Indicator ids still referenced by conditions (including stale ones from an older draft). */
function referencedIndicatorIds(config: IndicatorBuilderConfig): string[] {
  return [config.longEntry, config.shortEntry].flatMap((group) =>
    group.conditions.flatMap((c) => [c.left, c.right].flatMap((o) => (o.kind === "indicator" ? [o.indicatorId] : []))),
  );
}

export function IndicatorBuilder({ config, metadata, onChange, onOpenInEditor }: IndicatorBuilderProps) {
  const [copied, setCopied] = useState(false);
  const [pendingRemoval, setPendingRemoval] = useState<IndicatorConfig | null>(null);
  const issues = useMemo(() => builderIssues(config, metadata), [config, metadata]);
  const valid = issues.length === 0;
  const python = useMemo(() => (valid ? generateBuilderPython(config, metadata) : ""), [config, metadata, valid]);
  const warmup = useMemo(() => computeWarmupBars(config), [config]);

  const setIndicators = (indicators: IndicatorConfig[]) => onChange({ ...config, indicators });
  const setExits = (patch: Partial<ExitConfig>) => onChange({ ...config, exits: { ...config.exits, ...patch } });
  const setRisk = (patch: Partial<RiskConfig>) => onChange({ ...config, risk: { ...config.risk, ...patch } });

  // Never hand out an id that a (stale) condition still references, or that condition
  // would silently re-bind to the new indicator. Only .id is read by createIndicator.
  const addIndicator = (type: IndicatorType) => {
    const reserved = referencedIndicatorIds(config).map((id) => ({ id }) as IndicatorConfig);
    setIndicators([...config.indicators, createIndicator(type, [...config.indicators, ...reserved])]);
  };

  const updateIndicator = (id: string, patch: Partial<IndicatorConfig>) =>
    setIndicators(config.indicators.map((indicator) => (indicator.id === id ? { ...indicator, ...patch } : indicator)));

  // Unused indicators go immediately; used ones ask first and list what will be removed.
  const requestRemoveIndicator = (indicator: IndicatorConfig) => {
    if (dependentConditions(config, indicator.id).length === 0) onChange(withoutIndicator(config, indicator.id));
    else setPendingRemoval(indicator);
  };
  const confirmRemoveIndicator = () => {
    if (pendingRemoval) onChange(withoutIndicator(config, pendingRemoval.id));
    setPendingRemoval(null);
  };
  const pendingDependents = pendingRemoval ? dependentConditions(config, pendingRemoval.id) : [];

  const copyPython = async () => {
    try {
      await navigator.clipboard.writeText(python);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      /* clipboard blocked: the preview is selectable */
    }
  };

  const { exits, risk } = config;

  const exitSummary = [
    exits.slMode === "ATR"
      ? `Stop: ${exits.atrMultiplier} × ATR(${exits.atrPeriod})`
      : exits.slMode === "SWING"
        ? `Stop: swing ${exits.swingLookback}-bar low/high`
        : `Stop: ${toPct(exits.fixedPriceRiskPct)}% from entry`,
    `Target: ${exits.rrRatio}R`,
    exits.breakEvenEnabled ? `Break-even at ${exits.breakEvenTriggerR}R` : null,
    exits.trailingEnabled ? `${TRAILING_MODES.find((m) => m.value === exits.trailingMode)?.label} from ${exits.trailStartR}R` : null,
    exits.exitOnOppositeSignal ? "Exit on opposite signal" : null,
  ].filter(Boolean);

  return (
    <div className="grid grid-cols-1 gap-6 2xl:grid-cols-[minmax(0,1fr)_460px]">
      <div className="space-y-5">
        {/* Indicators */}
        <SectionCard
          title="1 · Indicators"
          description="Computed inside your strategy with pandas/numpy — the same libraries the strategy sandbox allows."
        >
          <div className="flex flex-wrap gap-2">
            {INDICATOR_ORDER.map((type) => (
              <Button
                key={type}
                type="button"
                variant="outline"
                onClick={() => addIndicator(type)}
                title={INDICATOR_CATALOG[type].description}
                className="h-8 rounded-lg border-border/60 bg-card/30 px-3 text-xs text-foreground hover:border-primary/40 hover:bg-primary/10"
              >
                <Plus className="mr-1 h-3.5 w-3.5" /> {INDICATOR_CATALOG[type].label}
              </Button>
            ))}
          </div>

          <div className="mt-4 grid grid-cols-1 gap-3 lg:grid-cols-2">
            {config.indicators.map((indicator) => {
              const def = INDICATOR_CATALOG[indicator.type];
              return (
                <div key={indicator.id} className="rounded-xl border border-border/50 bg-card/25 p-4">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="truncate text-sm font-semibold text-foreground">{indicatorDisplayName(indicator)}</p>
                      <p className="text-[11px] text-muted-foreground">
                        <code className="text-sky-300">{indicator.id}</code> · {def.description} · warm-up ≈ {indicatorWarmup(indicator)} bars
                      </p>
                    </div>
                    <RemoveButton
                      label={`Remove indicator ${indicatorDisplayName(indicator)} (${indicator.id})`}
                      tooltip="Remove indicator"
                      onClick={() => requestRemoveIndicator(indicator)}
                    />
                  </div>
                  <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-3">
                    {def.acceptsSource ? (
                      <SelectField<PriceField>
                        label="Source"
                        value={indicator.source ?? "Close"}
                        options={PRICE_FIELDS.map((field) => ({ value: field, label: field }))}
                        onChange={(source) => updateIndicator(indicator.id, { source })}
                      />
                    ) : null}
                    {def.params.map((param) => (
                      <NumberField
                        key={param.key}
                        label={param.label}
                        value={indicator.params[param.key]}
                        min={param.min}
                        max={param.max}
                        step={param.step}
                        onChange={(value) => updateIndicator(indicator.id, { params: { ...indicator.params, [param.key]: value } })}
                      />
                    ))}
                  </div>
                  {def.caveat ? (
                    <p className="mt-3 flex items-start gap-1.5 text-[11px] leading-5 text-amber-200/90">
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" /> {def.caveat}
                    </p>
                  ) : null}
                </div>
              );
            })}
          </div>
          {!config.indicators.length ? <p className="mt-3 text-xs text-muted-foreground">Add an indicator, or build conditions from raw price columns.</p> : null}
        </SectionCard>

        {/* Entries */}
        <SectionCard
          title="2 · Entry conditions"
          description="Evaluated on each closed candle. When a side's rule is true the strategy emits a signal and the engine enters at the next candle's open."
        >
          <div className="space-y-4">
            <ConditionGroupEditor
              title="Long entry (Position = 1)"
              tone="long"
              group={config.longEntry}
              indicators={config.indicators}
              onChange={(longEntry) => onChange({ ...config, longEntry })}
            />
            <ConditionGroupEditor
              title="Short entry (Position = −1)"
              tone="short"
              group={config.shortEntry}
              indicators={config.indicators}
              onChange={(shortEntry) => onChange({ ...config, shortEntry })}
            />
          </div>
        </SectionCard>

        {/* Exits */}
        <SectionCard
          title="3 · Exits"
          description="Exits are executed by the backtest engine on every candle. A trade closes at its stop loss or target, after optional break-even / trailing moves, or on an opposite signal if enabled."
        >
          <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
            <SelectField label="Stop-loss method" value={exits.slMode} options={SL_MODES} onChange={(slMode) => setExits({ slMode })} />
            {exits.slMode === "ATR" ? (
              <>
                <NumberField label="ATR period" value={exits.atrPeriod} min={2} step={1} onChange={(atrPeriod) => setExits({ atrPeriod })} />
                <NumberField label="ATR multiplier" value={exits.atrMultiplier} min={0.1} step={0.1} suffix="×" onChange={(atrMultiplier) => setExits({ atrMultiplier })} />
              </>
            ) : null}
            {exits.slMode === "SWING" ? (
              <NumberField label="Swing lookback" value={exits.swingLookback} min={1} step={1} suffix="bars" onChange={(swingLookback) => setExits({ swingLookback })} />
            ) : null}
            {exits.slMode === "FIXED_PERCENT" ? (
              <NumberField
                label="Stop distance"
                value={toPct(exits.fixedPriceRiskPct)}
                min={0.01}
                step={0.05}
                suffix="%"
                onChange={(pct) => setExits({ fixedPriceRiskPct: fromPct(pct) })}
              />
            ) : null}
            <NumberField label="Target (reward : risk)" value={exits.rrRatio} min={0.1} max={10} step={0.1} suffix="R" onChange={(rrRatio) => setExits({ rrRatio })} />
          </div>

          <div className="mt-5 grid grid-cols-1 gap-5 md:grid-cols-3">
            <div className="space-y-3">
              <Toggle checked={exits.breakEvenEnabled} onChange={(breakEvenEnabled) => setExits({ breakEvenEnabled })} label="Break-even stop" description="Move the stop to entry once price reaches the trigger." />
              {exits.breakEvenEnabled ? (
                <NumberField label="Trigger" value={exits.breakEvenTriggerR} min={0.1} step={0.1} suffix="R" onChange={(breakEvenTriggerR) => setExits({ breakEvenTriggerR })} />
              ) : null}
            </div>
            <div className="space-y-3">
              <Toggle checked={exits.trailingEnabled} onChange={(trailingEnabled) => setExits({ trailingEnabled })} label="Trailing stop" description="Only tightens the stop, never loosens it." />
              {exits.trailingEnabled ? (
                <div className="grid grid-cols-2 gap-3">
                  <SelectField label="Mode" className="col-span-2" value={exits.trailingMode} options={TRAILING_MODES} onChange={(trailingMode) => setExits({ trailingMode })} />
                  <NumberField label="Start at" value={exits.trailStartR} min={0.1} step={0.1} suffix="R" onChange={(trailStartR) => setExits({ trailStartR })} />
                  {exits.trailingMode === "ATR_TRAIL" ? (
                    <NumberField label="ATR ×" value={exits.trailAtrMultiplier} min={0.1} step={0.1} onChange={(trailAtrMultiplier) => setExits({ trailAtrMultiplier })} />
                  ) : null}
                </div>
              ) : null}
            </div>
            <Toggle
              checked={exits.exitOnOppositeSignal}
              onChange={(exitOnOppositeSignal) => setExits({ exitOnOppositeSignal })}
              label="Exit on opposite signal"
              description="Close a long when a short signal fires (and vice versa) at the next open."
            />
          </div>
        </SectionCard>

        {/* Risk */}
        <SectionCard title="4 · Risk management" description="Position size is derived from the stop distance so each trade risks the chosen share of capital.">
          <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
            <NumberField
              label="Risk per trade"
              value={toPct(risk.riskPercent)}
              min={0.01}
              max={10}
              step={0.1}
              suffix="%"
              hint="Maximum 10%."
              onChange={(pct) => setRisk({ riskPercent: fromPct(pct) })}
            />
            <NumberField
              label="Max trades per day"
              value={risk.maxTradesPerDay}
              min={1}
              step={1}
              placeholder="No limit"
              hint="Leave empty for no limit."
              onChange={(value) => setRisk({ maxTradesPerDay: Number.isNaN(value) ? null : value })}
            />
          </div>
        </SectionCard>
      </div>

      {/* Preview */}
      <aside className="space-y-4 2xl:sticky 2xl:top-4 2xl:self-start">
        <div className="rounded-xl border border-border/50 bg-card/25 p-5">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">Strategy logic preview</h3>
            <Badge className={valid ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-200" : "border-rose-500/30 bg-rose-500/10 text-rose-200"}>
              {valid ? "Configuration complete" : `${issues.length} issue${issues.length === 1 ? "" : "s"}`}
            </Badge>
          </div>
          <dl className="mt-4 space-y-3 text-sm">
            <div>
              <dt className="text-xs font-medium text-emerald-300">Enter LONG when</dt>
              <dd className="mt-0.5 leading-6 text-foreground">{describeGroup(config.longEntry, config.indicators)}</dd>
            </div>
            <div>
              <dt className="text-xs font-medium text-rose-300">Enter SHORT when</dt>
              <dd className="mt-0.5 leading-6 text-foreground">{describeGroup(config.shortEntry, config.indicators)}</dd>
            </div>
            <div>
              <dt className="text-xs font-medium text-sky-300">Exit</dt>
              <dd className="mt-0.5 leading-6 text-foreground">{exitSummary.join(" · ")}</dd>
            </div>
            <div>
              <dt className="text-xs font-medium text-muted-foreground">Risk & warm-up</dt>
              <dd className="mt-0.5 leading-6 text-foreground">
                {toPct(risk.riskPercent)}% per trade · {risk.maxTradesPerDay ? `max ${risk.maxTradesPerDay}/day` : "no daily cap"} · signals suppressed for the first {warmup} bars
              </dd>
            </div>
          </dl>
          {issues.length ? (
            <ul className="mt-4 space-y-1.5 rounded-lg border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-100">
              {issues.map((issue) => (
                <li key={issue} className="flex items-start gap-1.5">
                  <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" /> {issue}
                </li>
              ))}
            </ul>
          ) : null}
        </div>

        <div className="rounded-xl border border-border/50 bg-card/25 p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">Generated Python</h3>
              <p className="text-[11px] text-muted-foreground">Follows the strategy contract in the authoring guide.</p>
            </div>
            <div className="flex gap-2">
              <Button type="button" variant="outline" disabled={!valid} onClick={copyPython} className="h-8 rounded-lg border-border/60 bg-card/30 px-2.5 text-xs text-foreground hover:bg-card/50">
                {copied ? <Check className="mr-1 h-3.5 w-3.5 text-emerald-300" /> : <Copy className="mr-1 h-3.5 w-3.5" />}
                {copied ? "Copied" : "Copy"}
              </Button>
              <Button type="button" variant="outline" disabled={!valid} onClick={() => onOpenInEditor(python)} className="h-8 rounded-lg border-border/60 bg-card/30 px-2.5 text-xs text-foreground hover:bg-card/50">
                <PencilLine className="mr-1 h-3.5 w-3.5" /> Customise in code
              </Button>
            </div>
          </div>
          <div className="mt-3">
            {valid ? (
              <PythonCodeEditor value={python} readOnly ariaLabel="Generated Python preview" height="30rem" />
            ) : (
              <p className="rounded-lg border border-border/50 bg-card/20 p-4 text-xs text-muted-foreground">Resolve the issues above to preview the generated code.</p>
            )}
          </div>
        </div>
      </aside>

      <Dialog open={pendingRemoval !== null} onOpenChange={(open) => (!open ? setPendingRemoval(null) : undefined)}>
        <DialogContent className="border-border/60 bg-[#0b1220] sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="text-foreground">Remove {pendingRemoval ? indicatorDisplayName(pendingRemoval) : "indicator"}?</DialogTitle>
            <DialogDescription>
              This indicator is used in {pendingDependents.length} entry condition{pendingDependents.length === 1 ? "" : "s"}. Removing it will also remove{" "}
              {pendingDependents.length === 1 ? "that condition" : "those conditions"}:
            </DialogDescription>
          </DialogHeader>
          <ul className="max-h-48 space-y-1.5 overflow-y-auto rounded-lg border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-100">
            {pendingDependents.map((item) => (
              <li key={item.key}>
                <span className="font-semibold">{item.label}:</span> {item.text}
              </li>
            ))}
          </ul>
          <DialogFooter className="gap-2 sm:gap-2">
            <Button type="button" variant="outline" onClick={() => setPendingRemoval(null)} className="h-10 rounded-lg border-border/60 bg-card/30 text-foreground hover:bg-card/50">
              Cancel
            </Button>
            <Button type="button" onClick={confirmRemoveIndicator} className="h-10 rounded-lg bg-rose-600 text-white hover:bg-rose-500">
              <Trash2 className="mr-1.5 h-4 w-4" aria-hidden="true" /> Remove indicator and conditions
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

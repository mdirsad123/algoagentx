"use client";

import { AlertCircle, Plus } from "lucide-react";

import { Button } from "@/components/ui/button";
import { COMPARATOR_OPTIONS, newConditionId } from "@/lib/strategy-authoring/builder";
import { INDICATOR_CATALOG, PRICE_FIELDS, indicatorDisplayName } from "@/lib/strategy-authoring/indicators";
import { cn } from "@/lib/utils";
import type {
  ConditionGroup,
  ConditionLogic,
  ConditionOperand,
  IndicatorConfig,
  PriceField,
  StrategyCondition,
} from "@/types/strategy-authoring";
import { RemoveButton, SelectField, Toggle, fieldInputClass } from "./fields";

/* Operand <-> <select> value encoding */
const encode = (operand: ConditionOperand): string => {
  if (operand.kind === "indicator") return `ind:${operand.indicatorId}:${operand.output}`;
  if (operand.kind === "price") return `price:${operand.field}`;
  return "value";
};

function decode(key: string, previous: ConditionOperand): ConditionOperand {
  if (key === "value") return { kind: "value", value: previous.kind === "value" ? previous.value : 0 };
  if (key.startsWith("price:")) return { kind: "price", field: key.slice(6) as PriceField };
  const [, indicatorId, output] = key.split(":");
  return { kind: "indicator", indicatorId, output };
}

function operandOptions(indicators: IndicatorConfig[], allowValue: boolean) {
  const options: { value: string; label: string }[] = [];
  for (const indicator of indicators) {
    const def = INDICATOR_CATALOG[indicator.type];
    for (const output of def.outputs) {
      options.push({
        value: `ind:${indicator.id}:${output.key}`,
        label: def.outputs.length > 1 ? `${indicatorDisplayName(indicator)} · ${output.label}` : indicatorDisplayName(indicator),
      });
    }
  }
  PRICE_FIELDS.forEach((field) => options.push({ value: `price:${field}`, label: `Price · ${field}` }));
  if (allowValue) options.push({ value: "value", label: "Fixed value…" });
  return options;
}

/** True when an operand points at an indicator that no longer exists (or an output it lacks). */
export function isStaleOperand(operand: ConditionOperand, indicators: IndicatorConfig[]): boolean {
  if (operand.kind !== "indicator") return false;
  const indicator = indicators.find((item) => item.id === operand.indicatorId);
  return !indicator || !INDICATOR_CATALOG[indicator.type].outputs.some((output) => output.key === operand.output);
}

/**
 * Keep a stale reference visible instead of letting the <select> silently show the
 * first option (which would look valid but is not what the strategy contains).
 */
function withStaleOption(options: { value: string; label: string }[], operand: ConditionOperand, indicators: IndicatorConfig[]) {
  if (!isStaleOperand(operand, indicators) || operand.kind !== "indicator") return options;
  return [{ value: encode(operand), label: `⚠ Removed indicator (${operand.indicatorId}) — choose another` }, ...options];
}

export function defaultCondition(indicators: IndicatorConfig[]): StrategyCondition {
  const first = indicators[0];
  if (!first) {
    return { id: newConditionId(), left: { kind: "price", field: "Close" }, comparator: ">", right: { kind: "price", field: "Open" } };
  }
  const def = INDICATOR_CATALOG[first.type];
  const left: ConditionOperand = { kind: "indicator", indicatorId: first.id, output: def.outputs[0].key };
  const right: ConditionOperand = def.oscillator ? { kind: "value", value: 50 } : { kind: "price", field: "Close" };
  return { id: newConditionId(), left, comparator: ">", right };
}

interface ConditionGroupEditorProps {
  title: string;
  tone: "long" | "short";
  group: ConditionGroup;
  indicators: IndicatorConfig[];
  onChange: (group: ConditionGroup) => void;
}

export function ConditionGroupEditor({ title, tone, group, indicators, onChange }: ConditionGroupEditorProps) {
  const update = (id: string, patch: Partial<StrategyCondition>) =>
    onChange({ ...group, conditions: group.conditions.map((condition) => (condition.id === id ? { ...condition, ...patch } : condition)) });

  const toneClass = tone === "long" ? "border-emerald-500/30 bg-emerald-500/[0.04]" : "border-rose-500/30 bg-rose-500/[0.04]";
  const leftOptions = operandOptions(indicators, false);
  const rightOptions = operandOptions(indicators, true);

  return (
    <div className={cn("rounded-xl border p-4", toneClass, !group.enabled && "opacity-70")}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <Toggle checked={group.enabled} onChange={(enabled) => onChange({ ...group, enabled })} label={title} />
        <div className="flex items-center gap-1 rounded-lg border border-border/60 bg-card/30 p-0.5" role="radiogroup" aria-label={`${title} logic`}>
          {(["AND", "OR"] as ConditionLogic[]).map((logic) => (
            <button
              key={logic}
              type="button"
              role="radio"
              aria-checked={group.logic === logic}
              disabled={!group.enabled}
              onClick={() => onChange({ ...group, logic })}
              className={cn(
                "rounded-md px-3 py-1 text-xs font-semibold transition-colors",
                group.logic === logic ? "bg-primary/20 text-violet-300" : "text-muted-foreground hover:text-foreground",
              )}
            >
              {logic === "AND" ? "Match ALL (AND)" : "Match ANY (OR)"}
            </button>
          ))}
        </div>
      </div>

      {group.enabled ? (
        <div className="mt-4 space-y-3">
          {group.conditions.map((condition, index) => {
            const stale = isStaleOperand(condition.left, indicators) || isStaleOperand(condition.right, indicators);
            return (
            <div key={condition.id}>
              {index > 0 ? <p className="mb-2 pl-1 text-[11px] font-semibold tracking-wide text-violet-300">{group.logic}</p> : null}
              <div
                className={cn(
                  "grid grid-cols-[minmax(0,1fr)_auto] gap-2 rounded-lg border p-3 md:grid-cols-[minmax(0,1fr)_170px_minmax(0,1fr)_auto] md:items-center",
                  stale ? "border-rose-500/50 bg-rose-500/[0.06]" : "border-border/40 bg-card/20",
                )}
              >
                <SelectField
                  ariaLabel={`Condition ${index + 1} left operand`}
                  className="col-start-1 md:col-start-auto"
                  value={encode(condition.left)}
                  options={withStaleOption(leftOptions, condition.left, indicators)}
                  onChange={(key) => update(condition.id, { left: decode(key, condition.left) })}
                />
                <SelectField
                  ariaLabel={`Condition ${index + 1} comparator`}
                  className="col-start-1 md:col-start-auto"
                  value={condition.comparator}
                  options={COMPARATOR_OPTIONS}
                  onChange={(comparator) => update(condition.id, { comparator })}
                />
                <div className="col-start-1 flex gap-2 md:col-start-auto">
                  <SelectField
                    ariaLabel={`Condition ${index + 1} right operand`}
                    className="min-w-0 flex-1"
                    value={encode(condition.right)}
                    options={withStaleOption(rightOptions, condition.right, indicators)}
                    onChange={(key) => update(condition.id, { right: decode(key, condition.right) })}
                  />
                  {condition.right.kind === "value" ? (
                    <input
                      type="number"
                      aria-label="Comparison value"
                      step="any"
                      value={Number.isNaN(condition.right.value) ? "" : condition.right.value}
                      onChange={(event) =>
                        update(condition.id, { right: { kind: "value", value: event.target.value === "" ? Number.NaN : Number(event.target.value) } })
                      }
                      className={cn(fieldInputClass, "w-28")}
                    />
                  ) : null}
                </div>
                {/* Mobile: pinned top-right of the stacked row. Desktop: last grid column. */}
                <RemoveButton
                  label={`Remove ${tone} entry condition ${index + 1}`}
                  tooltip="Remove condition"
                  onClick={() => onChange({ ...group, conditions: group.conditions.filter((item) => item.id !== condition.id) })}
                  className="col-start-2 row-span-3 row-start-1 self-start justify-self-end md:col-start-auto md:row-span-1 md:row-start-auto md:self-center"
                />
                {stale ? (
                  <p className="col-span-2 flex items-start gap-1.5 text-[11px] text-rose-200 md:col-span-4">
                    <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                    This condition references an indicator that was removed. Pick another operand or remove the condition.
                  </p>
                ) : null}
              </div>
            </div>
            );
          })}
          {!group.conditions.length ? <p className="text-xs text-muted-foreground">No conditions yet.</p> : null}
          <Button
            type="button"
            variant="outline"
            onClick={() => onChange({ ...group, conditions: [...group.conditions, defaultCondition(indicators)] })}
            className="h-8 rounded-lg border-border/60 bg-card/30 px-3 text-xs text-foreground hover:bg-card/50"
          >
            <Plus className="mr-1.5 h-3.5 w-3.5" /> Add condition
          </Button>
        </div>
      ) : (
        <p className="mt-3 text-xs text-muted-foreground">Disabled — the strategy will not open {tone === "long" ? "long" : "short"} trades.</p>
      )}
    </div>
  );
}

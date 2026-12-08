import type {
  ConditionGroup,
  ConditionOperand,
  EngineRuntimeConfig,
  IndicatorBuilderConfig,
  IndicatorConfig,
  IndicatorType,
  StrategyCondition,
  StrategyMetadata,
} from "@/types/strategy-authoring";
import {
  INDICATOR_CATALOG,
  defaultParams,
  indicatorDisplayName,
  indicatorIssues,
  indicatorWarmup,
  outputColumn,
  paramAttr,
} from "./indicators";

/* ------------------------------------------------------------------ */
/* Ids & defaults                                                      */
/* ------------------------------------------------------------------ */

const ID_PREFIX: Record<IndicatorType, string> = {
  SMA: "sma", EMA: "ema", RSI: "rsi", MACD: "macd", ADX: "adx", ATR: "atr", BBANDS: "bb", STOCH: "stoch", VWAP: "vwap",
};

export function nextIndicatorId(type: IndicatorType, existing: IndicatorConfig[]): string {
  const prefix = ID_PREFIX[type];
  let n = 1;
  const used = new Set(existing.map((item) => item.id));
  while (used.has(`${prefix}_${n}`)) n += 1;
  return `${prefix}_${n}`;
}

export function createIndicator(type: IndicatorType, existing: IndicatorConfig[]): IndicatorConfig {
  const def = INDICATOR_CATALOG[type];
  return {
    id: nextIndicatorId(type, existing),
    type,
    params: defaultParams(type),
    ...(def.acceptsSource ? { source: "Close" as const } : {}),
  };
}

let conditionCounter = 0;
export function newConditionId(): string {
  conditionCounter += 1;
  return `c${Date.now().toString(36)}${conditionCounter}`;
}

export function createDefaultBuilderConfig(): IndicatorBuilderConfig {
  const fast: IndicatorConfig = { id: "ema_1", type: "EMA", params: { period: 9 }, source: "Close" };
  const slow: IndicatorConfig = { id: "ema_2", type: "EMA", params: { period: 21 }, source: "Close" };
  const rsi: IndicatorConfig = { id: "rsi_1", type: "RSI", params: { period: 14 }, source: "Close" };
  const ind = (indicatorId: string, output = "value"): ConditionOperand => ({ kind: "indicator", indicatorId, output });
  return {
    indicators: [fast, slow, rsi],
    longEntry: {
      enabled: true,
      logic: "AND",
      conditions: [
        { id: "long_1", left: ind("ema_1"), comparator: "crosses_above", right: ind("ema_2") },
        { id: "long_2", left: ind("rsi_1"), comparator: ">", right: { kind: "value", value: 50 } },
      ],
    },
    shortEntry: {
      enabled: true,
      logic: "AND",
      conditions: [
        { id: "short_1", left: ind("ema_1"), comparator: "crosses_below", right: ind("ema_2") },
        { id: "short_2", left: ind("rsi_1"), comparator: "<", right: { kind: "value", value: 50 } },
      ],
    },
    exits: {
      slMode: "ATR",
      rrRatio: 2,
      atrPeriod: 14,
      atrMultiplier: 1.5,
      swingLookback: 5,
      fixedPriceRiskPct: 0.002,
      exitOnOppositeSignal: false,
      breakEvenEnabled: false,
      breakEvenTriggerR: 1,
      trailingEnabled: false,
      trailingMode: "ATR_TRAIL",
      trailStartR: 1.5,
      trailAtrMultiplier: 1,
    },
    risk: { riskPercent: 0.01, maxTradesPerDay: null },
  };
}

/* ------------------------------------------------------------------ */
/* Human-readable preview                                              */
/* ------------------------------------------------------------------ */

const COMPARATOR_TEXT: Record<StrategyCondition["comparator"], string> = {
  ">": "is above",
  "<": "is below",
  ">=": "is at or above",
  "<=": "is at or below",
  crosses_above: "crosses above",
  crosses_below: "crosses below",
};

export const COMPARATOR_OPTIONS: { value: StrategyCondition["comparator"]; label: string }[] = [
  { value: "crosses_above", label: "crosses above" },
  { value: "crosses_below", label: "crosses below" },
  { value: ">", label: "> greater than" },
  { value: "<", label: "< less than" },
  { value: ">=", label: "≥ greater or equal" },
  { value: "<=", label: "≤ less or equal" },
];

export function describeOperand(operand: ConditionOperand, indicators: IndicatorConfig[]): string {
  if (operand.kind === "value") return String(operand.value);
  if (operand.kind === "price") return operand.field;
  const indicator = indicators.find((item) => item.id === operand.indicatorId);
  if (!indicator) return "(missing indicator)";
  const def = INDICATOR_CATALOG[indicator.type];
  const name = indicatorDisplayName(indicator);
  if (def.outputs.length === 1) return name;
  const output = def.outputs.find((item) => item.key === operand.output);
  return `${name} ${output?.label ?? operand.output}`;
}

export function describeCondition(condition: StrategyCondition, indicators: IndicatorConfig[]): string {
  return `${describeOperand(condition.left, indicators)} ${COMPARATOR_TEXT[condition.comparator]} ${describeOperand(condition.right, indicators)}`;
}

export function describeGroup(group: ConditionGroup, indicators: IndicatorConfig[]): string {
  if (!group.enabled || !group.conditions.length) return "Disabled";
  return group.conditions.map((condition) => describeCondition(condition, indicators)).join(` ${group.logic} `);
}

/* ------------------------------------------------------------------ */
/* Validation (mirrors backend runtime-config validation ranges)       */
/* ------------------------------------------------------------------ */

function operandIssues(operand: ConditionOperand, indicators: IndicatorConfig[]): string | null {
  if (operand.kind === "value") return Number.isFinite(operand.value) ? null : "A comparison value is not a valid number.";
  if (operand.kind === "price") return null;
  const indicator = indicators.find((item) => item.id === operand.indicatorId);
  if (!indicator) return "A condition references an indicator that was removed.";
  if (!INDICATOR_CATALOG[indicator.type].outputs.some((output) => output.key === operand.output)) {
    return `A condition references an unknown ${indicator.type} output.`;
  }
  return null;
}

export function builderIssues(config: IndicatorBuilderConfig, metadata?: StrategyMetadata): string[] {
  const issues: string[] = [];
  if (metadata && metadata.name.trim().length < 2) issues.push("Strategy name must be at least 2 characters.");
  config.indicators.forEach((indicator) => issues.push(...indicatorIssues(indicator)));

  const groups: [string, ConditionGroup][] = [["Long entry", config.longEntry], ["Short entry", config.shortEntry]];
  const activeSides = groups.filter(([, group]) => group.enabled && group.conditions.length > 0);
  if (!activeSides.length) issues.push("Enable at least one entry side (long or short) with one or more conditions.");
  for (const [label, group] of groups) {
    if (!group.enabled) continue;
    if (!group.conditions.length) issues.push(`${label} is enabled but has no conditions.`);
    group.conditions.forEach((condition, index) => {
      const left = operandIssues(condition.left, config.indicators);
      const right = operandIssues(condition.right, config.indicators);
      if (left) issues.push(`${label} #${index + 1}: ${left}`);
      if (right) issues.push(`${label} #${index + 1}: ${right}`);
      if (condition.left.kind === "value" && condition.right.kind === "value") {
        issues.push(`${label} #${index + 1}: compare at least one indicator or price, not two constants.`);
      }
    });
  }

  const { exits, risk } = config;
  if (!(exits.rrRatio > 0 && exits.rrRatio <= 10)) issues.push("Reward:risk ratio must be greater than 0 and at most 10.");
  if (exits.slMode === "ATR" && !(exits.atrPeriod >= 2)) issues.push("ATR stop period must be at least 2.");
  if (exits.slMode === "ATR" && !(exits.atrMultiplier > 0)) issues.push("ATR stop multiplier must be greater than 0.");
  if (exits.slMode === "SWING" && !(exits.swingLookback >= 1)) issues.push("Swing lookback must be at least 1 bar.");
  if (exits.slMode === "FIXED_PERCENT" && !(exits.fixedPriceRiskPct > 0 && exits.fixedPriceRiskPct < 0.5)) {
    issues.push("Fixed stop distance must be greater than 0% and below 50%.");
  }
  if (exits.breakEvenEnabled && !(exits.breakEvenTriggerR > 0)) issues.push("Break-even trigger must be greater than 0R.");
  if (exits.trailingEnabled && !(exits.trailStartR > 0)) issues.push("Trailing start must be greater than 0R.");
  if (exits.trailingEnabled && exits.trailingMode === "ATR_TRAIL" && !(exits.trailAtrMultiplier > 0)) {
    issues.push("Trailing ATR multiplier must be greater than 0.");
  }
  if (!(risk.riskPercent > 0 && risk.riskPercent <= 0.1)) issues.push("Risk per trade must be greater than 0% and at most 10%.");
  if (risk.maxTradesPerDay !== null && !(Number.isInteger(risk.maxTradesPerDay) && risk.maxTradesPerDay > 0)) {
    issues.push("Max trades per day must be a positive whole number (or empty for no limit).");
  }
  return Array.from(new Set(issues));
}

/* ------------------------------------------------------------------ */
/* Engine runtime config + constructor params                          */
/* ------------------------------------------------------------------ */

const sideActive = (group: ConditionGroup) => group.enabled && group.conditions.length > 0;

export function toEngineRuntimeConfig(config: IndicatorBuilderConfig): EngineRuntimeConfig {
  const { exits, risk } = config;
  return {
    risk: { risk_percent: risk.riskPercent },
    execution: {
      allow_long: sideActive(config.longEntry),
      allow_short: sideActive(config.shortEntry),
      max_trades_per_day: risk.maxTradesPerDay,
      exit_on_opposite_signal: exits.exitOnOppositeSignal,
    },
    sl_tp: {
      sl_mode: exits.slMode,
      rr_ratio: exits.rrRatio,
      atr_period: exits.atrPeriod,
      atr_multiplier: exits.atrMultiplier,
      swing_lookback: exits.swingLookback,
      fixed_price_risk_pct: exits.fixedPriceRiskPct,
    },
    trade_management: {
      break_even_enabled: exits.breakEvenEnabled,
      break_even_trigger_r: exits.breakEvenTriggerR,
      trailing_enabled: exits.trailingEnabled,
      trailing_mode: exits.trailingMode,
      trail_start_r: exits.trailStartR,
      trail_atr_multiplier: exits.trailAtrMultiplier,
    },
  };
}

/** Indicators actually referenced by an enabled condition (others are not emitted). */
function usedIndicators(config: IndicatorBuilderConfig): IndicatorConfig[] {
  const used = new Set<string>();
  for (const group of [config.longEntry, config.shortEntry]) {
    if (!sideActive(group)) continue;
    for (const condition of group.conditions) {
      for (const operand of [condition.left, condition.right]) {
        if (operand.kind === "indicator") used.add(operand.indicatorId);
      }
    }
  }
  return config.indicators.filter((indicator) => used.has(indicator.id));
}

export function computeWarmupBars(config: IndicatorBuilderConfig): number {
  const indicators = usedIndicators(config);
  const base = indicators.reduce((max, indicator) => Math.max(max, indicatorWarmup(indicator)), 0);
  const hasCross = [config.longEntry, config.shortEntry].some(
    (group) => sideActive(group) && group.conditions.some((c) => c.comparator.startsWith("crosses")),
  );
  return base + (hasCross ? 1 : 0);
}

/** Constructor kwargs for the generated class (persisted as strategy_params). */
export function builderStrategyParams(config: IndicatorBuilderConfig): Record<string, number> {
  const params: Record<string, number> = {};
  for (const indicator of usedIndicators(config)) {
    for (const def of INDICATOR_CATALOG[indicator.type].params) {
      params[paramAttr(indicator.id, def.key)] = indicator.params[def.key] ?? def.default;
    }
  }
  params.warmup_bars = computeWarmupBars(config);
  return params;
}

/* ------------------------------------------------------------------ */
/* Python generation                                                   */
/* ------------------------------------------------------------------ */

const pyNumber = (value: number) => (Number.isInteger(value) ? String(value) : String(value));
const pyString = (value: string) => JSON.stringify(value.replace(/[^\x20-\x7E]/g, "-"));

function operandExpr(operand: ConditionOperand, indicators: IndicatorConfig[], shifted = false): string {
  const suffix = shifted ? ".shift(1)" : "";
  if (operand.kind === "value") return pyNumber(operand.value);
  if (operand.kind === "price") return `df[${pyString(operand.field)}]${suffix}`;
  const indicator = indicators.find((item) => item.id === operand.indicatorId) as IndicatorConfig;
  return `df[${pyString(outputColumn(indicator, operand.output))}]${suffix}`;
}

function conditionExpr(condition: StrategyCondition, indicators: IndicatorConfig[]): string {
  const left = operandExpr(condition.left, indicators);
  const right = operandExpr(condition.right, indicators);
  switch (condition.comparator) {
    case "crosses_above":
      return `((${left} > ${right}) & (${operandExpr(condition.left, indicators, true)} <= ${operandExpr(condition.right, indicators, true)}))`;
    case "crosses_below":
      return `((${left} < ${right}) & (${operandExpr(condition.left, indicators, true)} >= ${operandExpr(condition.right, indicators, true)}))`;
    default:
      return `(${left} ${condition.comparator} ${right})`;
  }
}

function groupExpr(group: ConditionGroup, indicators: IndicatorConfig[]): string {
  if (!sideActive(group)) return "pd.Series(False, index=df.index)";
  const joiner = group.logic === "AND" ? " & " : " | ";
  const parts = group.conditions.map((condition) => conditionExpr(condition, indicators));
  return parts.length === 1 ? parts[0] : `(\n            ${parts.join(`\n            ${joiner.trim()} `)}\n        )`;
}

/**
 * Convert a builder configuration into Python source that satisfies the real
 * dynamic-strategy contract (class with generate() returning `Position`).
 * Only call this with a config that has no builderIssues().
 */
export function generateBuilderPython(config: IndicatorBuilderConfig, metadata: StrategyMetadata): string {
  const indicators = usedIndicators(config);
  const params = builderStrategyParams(config);
  const title = metadata.name.trim() || "Untitled builder strategy";

  const lines: string[] = [];
  lines.push('"""');
  lines.push(`${title.replace(/"""/g, "'''")}`);
  lines.push("");
  lines.push("Generated by the AlgoAgentX Indicator Builder.");
  lines.push("Contract: see STRATEGY_AUTHORING_GUIDE.md.");
  lines.push("");
  lines.push("generate() returns the input candles plus a `Position` column:");
  lines.push("     1 = LONG entry signal  (engine enters on the NEXT candle's open)");
  lines.push("    -1 = SHORT entry signal (engine enters on the NEXT candle's open)");
  lines.push("     0 = no new entry");
  lines.push("Stop loss, target, break-even and trailing exits are applied by the");
  lines.push("engine runtime config, not by this class.");
  lines.push("");
  lines.push(`Long entry:  ${describeGroup(config.longEntry, config.indicators)}`);
  lines.push(`Short entry: ${describeGroup(config.shortEntry, config.indicators)}`);
  lines.push('"""');
  lines.push("import numpy as np");
  lines.push("import pandas as pd");
  lines.push("");
  lines.push("");
  lines.push("class Strategy:");
  lines.push("    def __init__(");
  lines.push("        self,");
  lines.push("        df,");
  for (const [key, value] of Object.entries(params)) lines.push(`        ${key}=${pyNumber(value)},`);
  lines.push("        **kwargs,");
  lines.push("    ):");
  lines.push("        self.df = df.copy()");
  for (const indicator of indicators) {
    for (const def of INDICATOR_CATALOG[indicator.type].params) {
      const attr = paramAttr(indicator.id, def.key);
      lines.push(`        self.${attr} = ${def.integer ? "int" : "float"}(${attr})`);
    }
  }
  lines.push("        self.warmup_bars = int(warmup_bars)");
  lines.push("");
  lines.push("    def generate(self):");
  lines.push("        df = self.df.copy()");
  lines.push("");
  lines.push("        # Indicators are causal: every bar uses only its own and earlier candles.");
  for (const indicator of indicators) {
    const def = INDICATOR_CATALOG[indicator.type];
    lines.push(`        # ${indicatorDisplayName(indicator)}`);
    const code = def.python({
      id: indicator.id,
      col: (output) => outputColumn(indicator, output),
      p: (param) => `self.${paramAttr(indicator.id, param)}`,
      src: indicator.source ?? "Close",
    });
    code.forEach((line) => lines.push(`        ${line}`));
    lines.push("");
  }
  lines.push("        # Entry conditions. Comparisons involving NaN (warm-up / missing data) are False.");
  lines.push(`        long_signal = ${groupExpr(config.longEntry, config.indicators)}`);
  lines.push(`        short_signal = ${groupExpr(config.shortEntry, config.indicators)}`);
  lines.push("        long_signal = long_signal.fillna(False).astype(bool)");
  lines.push("        short_signal = short_signal.fillna(False).astype(bool)");
  lines.push("");
  lines.push("        # Suppress signals until every indicator has enough history.");
  lines.push("        ready = pd.Series(np.arange(len(df)) >= self.warmup_bars, index=df.index)");
  lines.push("");
  lines.push("        df[\"Position\"] = 0");
  lines.push("        # A bar that satisfies both sides is ambiguous and stays flat.");
  lines.push("        df.loc[ready & long_signal & ~short_signal, \"Position\"] = 1");
  lines.push("        df.loc[ready & short_signal & ~long_signal, \"Position\"] = -1");
  lines.push("        df[\"Position\"] = df[\"Position\"].astype(int)");
  lines.push("");
  lines.push("        df[\"signal_reason\"] = None");
  lines.push(`        df.loc[df["Position"] == 1, "signal_reason"] = ${pyString(`LONG: ${describeGroup(config.longEntry, config.indicators)}`)}`);
  lines.push(`        df.loc[df["Position"] == -1, "signal_reason"] = ${pyString(`SHORT: ${describeGroup(config.shortEntry, config.indicators)}`)}`);
  lines.push("        return df");
  lines.push("");
  return lines.join("\n");
}

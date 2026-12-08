import type { IndicatorConfig, IndicatorType, PriceField } from "@/types/strategy-authoring";

/**
 * Indicator catalog for the visual builder.
 *
 * "Supported" here means: the indicator can be computed inside the backend's
 * dynamic-strategy sandbox using only pandas/numpy (the only numeric imports
 * the sandbox allows), from the OHLCV columns the backtest engine passes to
 * the strategy (Date, Open, High, Low, Close, Volume). The engine itself has
 * no shared indicator library, so each indicator below emits its own pandas
 * code into the generated strategy. TA-Lib / pandas_ta are NOT available.
 */

export interface IndicatorParamDef {
  key: string;
  label: string;
  default: number;
  min: number;
  max: number;
  step: number;
  integer: boolean;
}

export interface IndicatorDef {
  type: IndicatorType;
  label: string;
  description: string;
  params: IndicatorParamDef[];
  /** Output series. The first is the default operand. */
  outputs: { key: string; label: string }[];
  /** Whether a price source column can be chosen. */
  acceptsSource: boolean;
  /** Bounded 0–100 oscillator (used to suggest threshold values). */
  oscillator?: boolean;
  /** Requires a non-zero Volume column (VWAP). */
  requiresVolume?: boolean;
  caveat?: string;
  /** Bars before the indicator is reliable (NaN or still converging). */
  warmup: (params: Record<string, number>) => number;
  /**
   * Python lines that create the output columns. `col(outputKey)` returns the
   * DataFrame column name; `p(paramKey)` returns the `self.<attr>` reference.
   */
  python: (ctx: PythonCtx) => string[];
}

export interface PythonCtx {
  id: string;
  col: (output: string) => string;
  p: (param: string) => string;
  src: string;
}

const int = (key: string, label: string, def: number, min: number, max: number): IndicatorParamDef => ({
  key, label, default: def, min, max, step: 1, integer: true,
});
const num = (key: string, label: string, def: number, min: number, max: number, step: number): IndicatorParamDef => ({
  key, label, default: def, min, max, step, integer: false,
});

const q = (s: string) => JSON.stringify(s);

export const INDICATOR_CATALOG: Record<IndicatorType, IndicatorDef> = {
  SMA: {
    type: "SMA",
    label: "SMA",
    description: "Simple moving average",
    params: [int("period", "Period", 20, 1, 1000)],
    outputs: [{ key: "value", label: "SMA" }],
    acceptsSource: true,
    warmup: (p) => p.period,
    python: ({ col, p, src }) => [
      `df[${q(col("value"))}] = df[${q(src)}].rolling(${p("period")}, min_periods=${p("period")}).mean()`,
    ],
  },
  EMA: {
    type: "EMA",
    label: "EMA",
    description: "Exponential moving average",
    params: [int("period", "Period", 20, 1, 1000)],
    outputs: [{ key: "value", label: "EMA" }],
    acceptsSource: true,
    warmup: (p) => p.period * 3,
    python: ({ col, p, src }) => [
      `df[${q(col("value"))}] = df[${q(src)}].ewm(span=${p("period")}, adjust=False, min_periods=${p("period")}).mean()`,
    ],
  },
  RSI: {
    type: "RSI",
    label: "RSI",
    description: "Relative strength index (Wilder smoothing)",
    params: [int("period", "Period", 14, 2, 500)],
    outputs: [{ key: "value", label: "RSI" }],
    acceptsSource: true,
    oscillator: true,
    warmup: (p) => p.period * 3,
    python: ({ id, col, p, src }) => [
      `${id}_delta = df[${q(src)}].diff()`,
      `${id}_gain = ${id}_delta.clip(lower=0).ewm(alpha=1.0 / ${p("period")}, adjust=False, min_periods=${p("period")}).mean()`,
      `${id}_loss = (-${id}_delta.clip(upper=0)).ewm(alpha=1.0 / ${p("period")}, adjust=False, min_periods=${p("period")}).mean()`,
      `${id}_rs = ${id}_gain / ${id}_loss.replace(0, np.nan)`,
      `df[${q(col("value"))}] = (100 - 100 / (1 + ${id}_rs)).where(${id}_loss != 0, 100.0).where(${id}_loss.notna())`,
    ],
  },
  MACD: {
    type: "MACD",
    label: "MACD",
    description: "Moving average convergence/divergence",
    params: [int("fast", "Fast", 12, 1, 500), int("slow", "Slow", 26, 2, 1000), int("signal", "Signal", 9, 1, 500)],
    outputs: [
      { key: "macd", label: "MACD line" },
      { key: "signal", label: "Signal line" },
      { key: "hist", label: "Histogram" },
    ],
    acceptsSource: true,
    warmup: (p) => (Math.max(p.fast, p.slow) + p.signal) * 3,
    python: ({ id, col, p, src }) => [
      `${id}_fast = df[${q(src)}].ewm(span=${p("fast")}, adjust=False, min_periods=${p("fast")}).mean()`,
      `${id}_slow = df[${q(src)}].ewm(span=${p("slow")}, adjust=False, min_periods=${p("slow")}).mean()`,
      `df[${q(col("macd"))}] = ${id}_fast - ${id}_slow`,
      `df[${q(col("signal"))}] = df[${q(col("macd"))}].ewm(span=${p("signal")}, adjust=False, min_periods=${p("signal")}).mean()`,
      `df[${q(col("hist"))}] = df[${q(col("macd"))}] - df[${q(col("signal"))}]`,
    ],
  },
  ADX: {
    type: "ADX",
    label: "ADX",
    description: "Average directional index with +DI / −DI",
    params: [int("period", "Period", 14, 2, 500)],
    outputs: [
      { key: "adx", label: "ADX" },
      { key: "plus_di", label: "+DI" },
      { key: "minus_di", label: "−DI" },
    ],
    acceptsSource: false,
    oscillator: true,
    warmup: (p) => p.period * 4,
    python: ({ id, col, p }) => [
      `${id}_up = df["High"].diff()`,
      `${id}_down = -df["Low"].diff()`,
      `${id}_plus_dm = pd.Series(np.where((${id}_up > ${id}_down) & (${id}_up > 0), ${id}_up, 0.0), index=df.index)`,
      `${id}_minus_dm = pd.Series(np.where((${id}_down > ${id}_up) & (${id}_down > 0), ${id}_down, 0.0), index=df.index)`,
      `${id}_prev_close = df["Close"].shift(1)`,
      `${id}_tr = pd.concat([df["High"] - df["Low"], (df["High"] - ${id}_prev_close).abs(), (df["Low"] - ${id}_prev_close).abs()], axis=1).max(axis=1)`,
      `${id}_atr = ${id}_tr.ewm(alpha=1.0 / ${p("period")}, adjust=False, min_periods=${p("period")}).mean()`,
      `df[${q(col("plus_di"))}] = 100 * ${id}_plus_dm.ewm(alpha=1.0 / ${p("period")}, adjust=False, min_periods=${p("period")}).mean() / ${id}_atr.replace(0, np.nan)`,
      `df[${q(col("minus_di"))}] = 100 * ${id}_minus_dm.ewm(alpha=1.0 / ${p("period")}, adjust=False, min_periods=${p("period")}).mean() / ${id}_atr.replace(0, np.nan)`,
      `${id}_di_sum = (df[${q(col("plus_di"))}] + df[${q(col("minus_di"))}]).replace(0, np.nan)`,
      `${id}_dx = 100 * (df[${q(col("plus_di"))}] - df[${q(col("minus_di"))}]).abs() / ${id}_di_sum`,
      `df[${q(col("adx"))}] = ${id}_dx.ewm(alpha=1.0 / ${p("period")}, adjust=False, min_periods=${p("period")}).mean()`,
    ],
  },
  ATR: {
    type: "ATR",
    label: "ATR",
    description: "Average true range (Wilder smoothing)",
    params: [int("period", "Period", 14, 1, 500)],
    outputs: [{ key: "value", label: "ATR" }],
    acceptsSource: false,
    warmup: (p) => p.period * 3,
    python: ({ id, col, p }) => [
      `${id}_prev_close = df["Close"].shift(1)`,
      `${id}_tr = pd.concat([df["High"] - df["Low"], (df["High"] - ${id}_prev_close).abs(), (df["Low"] - ${id}_prev_close).abs()], axis=1).max(axis=1)`,
      `df[${q(col("value"))}] = ${id}_tr.ewm(alpha=1.0 / ${p("period")}, adjust=False, min_periods=${p("period")}).mean()`,
    ],
  },
  BBANDS: {
    type: "BBANDS",
    label: "Bollinger Bands",
    description: "SMA ± k standard deviations",
    params: [int("period", "Period", 20, 2, 1000), num("stddev", "Std dev", 2, 0.1, 10, 0.1)],
    outputs: [
      { key: "upper", label: "Upper band" },
      { key: "middle", label: "Middle band" },
      { key: "lower", label: "Lower band" },
    ],
    acceptsSource: true,
    warmup: (p) => p.period,
    python: ({ id, col, p, src }) => [
      `${id}_std = df[${q(src)}].rolling(${p("period")}, min_periods=${p("period")}).std(ddof=0)`,
      `df[${q(col("middle"))}] = df[${q(src)}].rolling(${p("period")}, min_periods=${p("period")}).mean()`,
      `df[${q(col("upper"))}] = df[${q(col("middle"))}] + ${p("stddev")} * ${id}_std`,
      `df[${q(col("lower"))}] = df[${q(col("middle"))}] - ${p("stddev")} * ${id}_std`,
    ],
  },
  STOCH: {
    type: "STOCH",
    label: "Stochastic",
    description: "Stochastic oscillator %K / %D",
    params: [int("k_period", "%K period", 14, 1, 500), int("k_smooth", "%K smoothing", 3, 1, 100), int("d_period", "%D period", 3, 1, 100)],
    outputs: [
      { key: "k", label: "%K" },
      { key: "d", label: "%D" },
    ],
    acceptsSource: false,
    oscillator: true,
    warmup: (p) => p.k_period + p.k_smooth + p.d_period,
    python: ({ id, col, p }) => [
      `${id}_low = df["Low"].rolling(${p("k_period")}, min_periods=${p("k_period")}).min()`,
      `${id}_high = df["High"].rolling(${p("k_period")}, min_periods=${p("k_period")}).max()`,
      `${id}_raw = 100 * (df["Close"] - ${id}_low) / (${id}_high - ${id}_low).replace(0, np.nan)`,
      `df[${q(col("k"))}] = ${id}_raw.rolling(${p("k_smooth")}, min_periods=${p("k_smooth")}).mean()`,
      `df[${q(col("d"))}] = df[${q(col("k"))}].rolling(${p("d_period")}, min_periods=${p("d_period")}).mean()`,
    ],
  },
  VWAP: {
    type: "VWAP",
    label: "VWAP (session)",
    description: "Volume-weighted average price, reset each calendar day",
    params: [],
    outputs: [{ key: "value", label: "VWAP" }],
    acceptsSource: false,
    requiresVolume: true,
    caveat:
      "Needs real traded volume. If your instrument's feed reports zero or missing Volume (common for spot FX/CFDs), VWAP is NaN and its conditions never trigger. Sessions reset on the candle's calendar date.",
    warmup: () => 1,
    python: ({ id, col }) => [
      `${id}_volume = df["Volume"] if "Volume" in df.columns else pd.Series(np.nan, index=df.index)`,
      `${id}_volume = pd.to_numeric(${id}_volume, errors="coerce")`,
      `${id}_volume = ${id}_volume.where(${id}_volume > 0)`,
      `${id}_session = pd.to_datetime(df["Date"]).dt.date`,
      `${id}_typical = (df["High"] + df["Low"] + df["Close"]) / 3`,
      `${id}_cum_pv = (${id}_typical * ${id}_volume).fillna(0).groupby(${id}_session).cumsum()`,
      `${id}_cum_v = ${id}_volume.fillna(0).groupby(${id}_session).cumsum()`,
      `df[${q(col("value"))}] = ${id}_cum_pv / ${id}_cum_v.replace(0, np.nan)`,
    ],
  },
};

export const INDICATOR_ORDER: IndicatorType[] = ["EMA", "SMA", "RSI", "MACD", "ADX", "ATR", "BBANDS", "STOCH", "VWAP"];

export const PRICE_FIELDS: PriceField[] = ["Open", "High", "Low", "Close", "Volume"];

export function defaultParams(type: IndicatorType): Record<string, number> {
  return Object.fromEntries(INDICATOR_CATALOG[type].params.map((param) => [param.key, param.default]));
}

/** Python attribute / constructor kwarg name for an indicator param. */
export function paramAttr(indicatorId: string, paramKey: string): string {
  return `${indicatorId}_${paramKey}`;
}

/** DataFrame column name for an indicator output. */
export function outputColumn(indicator: IndicatorConfig, outputKey: string): string {
  const def = INDICATOR_CATALOG[indicator.type];
  return def.outputs.length === 1 ? indicator.id : `${indicator.id}_${outputKey}`;
}

export function indicatorDisplayName(indicator: IndicatorConfig): string {
  const def = INDICATOR_CATALOG[indicator.type];
  const args = def.params.map((param) => indicator.params[param.key] ?? param.default);
  const src = def.acceptsSource && indicator.source && indicator.source !== "Close" ? `${indicator.source}, ` : "";
  return args.length ? `${def.label}(${src}${args.join(", ")})` : def.label;
}

export function indicatorWarmup(indicator: IndicatorConfig): number {
  const def = INDICATOR_CATALOG[indicator.type];
  const params = { ...defaultParams(indicator.type), ...indicator.params };
  return Math.ceil(def.warmup(params));
}

/** Validate an indicator's params against the catalog bounds. */
export function indicatorIssues(indicator: IndicatorConfig): string[] {
  const def = INDICATOR_CATALOG[indicator.type];
  const issues: string[] = [];
  for (const param of def.params) {
    const value = indicator.params[param.key];
    if (value === undefined || Number.isNaN(value)) {
      issues.push(`${def.label} ${param.label} is required.`);
      continue;
    }
    if (value < param.min || value > param.max) issues.push(`${def.label} ${param.label} must be between ${param.min} and ${param.max}.`);
    if (param.integer && !Number.isInteger(value)) issues.push(`${def.label} ${param.label} must be a whole number.`);
  }
  if (indicator.type === "MACD" && (indicator.params.fast ?? 0) >= (indicator.params.slow ?? 0)) {
    issues.push("MACD fast period must be shorter than the slow period.");
  }
  return issues;
}

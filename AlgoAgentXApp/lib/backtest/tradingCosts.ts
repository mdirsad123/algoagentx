/**
 * Trading-cost (spread / commission / slippage) form state for the Backtest Studio.
 *
 * This module does NOT calculate costs. It only:
 *  - reads instrument defaults and the admin-declared candle price basis from Market Master,
 *  - validates the user's decimal overrides,
 *  - builds the `runtime_config.costs` section the backend expects,
 *  - merges the backend preview's `trading_costs` check into what the form shows.
 * Whether costs can be applied is decided by the backend only: it resolves the effective
 * price basis from the stored candles (feed provenance first, then the declared basis) and
 * applies the same check at preview and at run. The declared basis is shown as a hint until
 * a preview returns the effective one; it never blocks or unblocks a run on its own.
 */
import type { InstrumentOption, TradingCostsPreview } from "@/lib/api/backtests";

export type CostsToggle = "auto" | "on" | "off";
export type SlippageOn = "ENTRY_AND_STOP" | "NONE";
export type PriceBasis = "BID" | "MID" | "ASK" | "UNKNOWN";

export interface TradingCostsState {
  toggle: CostsToggle;
  spread: string;
  commission: string;
  slippage: string;
  slippageOn: SlippageOn;
}

export const INITIAL_TRADING_COSTS: TradingCostsState = {
  toggle: "auto",
  spread: "",
  commission: "",
  slippage: "",
  slippageOn: "ENTRY_AND_STOP",
};

export interface CostsRequestSection {
  enabled: true;
  spread_price: number | null;
  commission_per_lot_round_turn: number | null;
  slippage_price: number | null;
  slippage_on: SlippageOn;
}

export type CostFieldKey = "spread" | "commission" | "slippage";

export interface CostFieldEvaluation {
  key: CostFieldKey;
  label: string;
  unit: "price" | "currency";
  override: number | null;
  defaultValue: number | null;
  usingDefault: boolean;
  error?: string;
  warning?: string;
}

export interface TradingCostsEvaluation {
  /** Cost model exists only for lot-based (Forex/CFD) instruments. */
  applicable: boolean;
  enabled: boolean;
  /**
   * The backend verified BID candles for this range and the instrument has defaults, while the
   * user has made no choice yet ("auto"): offer to apply the defaults. Costs are never switched
   * on automatically.
   */
  canOfferDefaults: boolean;
  /** Effective basis from the backend preview when available, otherwise the declared basis. */
  basis: PriceBasis;
  basisDeclared: boolean;
  /** "preview": basis verified by the backend for this request; "declared": Market Master hint only. */
  basisSource: "preview" | "declared";
  fields: CostFieldEvaluation[];
  hasNonZero: boolean;
  /** True only when the backend preview rejected these costs. */
  blocked: boolean;
  blockReason?: string;
  /** Non-blocking hint shown before a preview has verified the basis. */
  basisNote?: string;
  /** How to fix a verified non-BID basis (shown whether costs are on or off). */
  resolutionHint?: string;
  /** Messages that must block Preview/Run. Empty when costs are disabled. */
  errors: string[];
  /** `runtime_config.costs`, or null to keep the legacy zero-cost path. */
  request: CostsRequestSection | null;
}

const DECIMAL_RE = /^(\d+(\.\d*)?|\.\d+)$/;

export function parseCostInput(raw: string): { value: number | null; error?: string } {
  const text = String(raw ?? "").trim();
  if (!text) return { value: null };
  if (!DECIMAL_RE.test(text)) return { value: null, error: "Enter a non-negative decimal, e.g. 0.25" };
  const value = Number(text);
  if (!Number.isFinite(value) || value < 0) return { value: null, error: "Enter a non-negative decimal, e.g. 0.25" };
  return { value };
}

const finiteOrNull = (value: unknown): number | null => {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
};

export function isLotBasedInstrument(instrument?: InstrumentOption | null): boolean {
  return String(instrument?.quantity_mode || "").trim().toUpperCase() === "LOTS";
}

export function declaredPriceBasis(instrument?: InstrumentOption | null): { basis: PriceBasis; declared: boolean } {
  const text = String(instrument?.historical_price_basis || "").trim().toUpperCase();
  if (text === "BID" || text === "MID" || text === "ASK" || text === "UNKNOWN") return { basis: text, declared: true };
  return { basis: "UNKNOWN", declared: false };
}

const asBasis = (value: unknown): PriceBasis | null => {
  const text = String(value || "").trim().toUpperCase();
  return text === "BID" || text === "MID" || text === "ASK" || text === "UNKNOWN" ? text : null;
};

export function evaluateTradingCosts(
  instrument: InstrumentOption | null | undefined,
  state: TradingCostsState,
  backendCheck?: TradingCostsPreview | null,
): TradingCostsEvaluation {
  const applicable = isLotBasedInstrument(instrument);
  const { basis: declaredBasis, declared } = declaredPriceBasis(instrument);
  const tick = finiteOrNull(instrument?.tick_size);

  const specs: Array<{ key: CostFieldKey; label: string; unit: "price" | "currency"; raw: string; def: unknown }> = [
    { key: "spread", label: "Spread", unit: "price", raw: state.spread, def: instrument?.default_spread_price },
    { key: "commission", label: "Commission / lot round turn", unit: "currency", raw: state.commission, def: instrument?.commission_per_lot_round_turn },
    { key: "slippage", label: "Slippage", unit: "price", raw: state.slippage, def: instrument?.default_slippage_price },
  ];

  const fields: CostFieldEvaluation[] = specs.map((spec) => {
    const parsed = parseCostInput(spec.raw);
    const defaultValue = finiteOrNull(spec.def);
    const field: CostFieldEvaluation = {
      key: spec.key,
      label: spec.label,
      unit: spec.unit,
      override: parsed.value,
      defaultValue,
      usingDefault: !parsed.error && parsed.value === null,
      error: parsed.error,
    };
    if (!parsed.error && spec.unit === "price" && parsed.value && tick && parsed.value < tick) {
      field.warning = `Smaller than the tick size (${tick}). Enter price units, not MT5 points.`;
    }
    return field;
  });

  const anyDefault = fields.some((field) => field.defaultValue !== null);
  // Only an explicit user choice turns costs on; "auto" never enables them by itself.
  const enabled = applicable && state.toggle === "on";

  const hasNonZero = fields.some((field) => {
    if (field.key === "slippage" && state.slippageOn === "NONE") return false;
    const effective = field.override ?? field.defaultValue ?? 0;
    return effective > 0;
  });

  // The backend preview reports the effective dataset basis whether or not costs were sent;
  // its validation result only applies to an enabled costs section it actually received.
  const check = applicable && backendCheck ? backendCheck : null;
  const effectiveBasis = check ? asBasis(check.price_basis) : null;
  const basis: PriceBasis = effectiveBasis ?? declaredBasis;
  const basisSource: "preview" | "declared" = effectiveBasis ? "preview" : "declared";

  const validation = enabled && check && check.enabled !== false ? check : null;
  const backendErrors = validation && validation.valid === false ? (validation.errors || []).filter(Boolean).map(String) : [];
  const blocked = backendErrors.length > 0;
  const blockReason = blocked ? backendErrors.join(" ") : undefined;

  const canOfferDefaults = applicable && state.toggle === "auto" && anyDefault && effectiveBasis === "BID";

  let basisNote: string | undefined;
  if (enabled && hasNonZero && !effectiveBasis) {
    basisNote = declared && declaredBasis === "BID"
      ? "Market Master declares BID candles. Preview verifies the stored candles for this range before costs can run."
      : declared
        ? `Market Master declares ${declaredBasis} candles for this instrument. Non-zero costs need BID candles; Preview checks the stored candles for this range.`
        : "The candle price basis is not declared in Market Master. Preview checks the stored candles for this range; non-zero costs run only on verified BID data.";
  }

  let resolutionHint: string | undefined;
  if (applicable && effectiveBasis && effectiveBasis !== "BID") {
    resolutionHint = effectiveBasis === "UNKNOWN"
      ? "The stored candles for this range have no verified price basis, so non-zero costs cannot be applied. To fix it, an admin confirms the feed supplies BID candles and sets Historical Price Basis = BID in Admin → Market Master (or the feed's price basis). Until then, run without costs or with all costs set to 0."
      : `The stored candles for this range are ${effectiveBasis}, and non-zero costs need BID candles. Use a BID data feed for this instrument, or run without costs or with all costs set to 0.`;
  }

  const errors: string[] = [];
  if (enabled) {
    for (const field of fields) if (field.error) errors.push(`Trading costs: ${field.label} — ${field.error}`);
  }

  const request: CostsRequestSection | null = enabled
    ? {
        enabled: true,
        spread_price: fields[0].override,
        commission_per_lot_round_turn: fields[1].override,
        slippage_price: fields[2].override,
        slippage_on: state.slippageOn,
      }
    : null;

  return { applicable, enabled, canOfferDefaults, basis, basisDeclared: declared, basisSource, fields, hasNonZero, blocked, blockReason, basisNote, resolutionHint, errors, request };
}

/** Error code the backend returns (409) when cost settings or data changed after Preview. */
export const PREVIEW_STALE_CODE = "PREVIEW_STALE";

/**
 * The Run request's runtime config with the Preview's cost fingerprint attached. The backend
 * re-resolves everything and only compares the fingerprint, rejecting a mismatch with 409
 * PREVIEW_STALE; no resolved value from the browser is ever trusted. Without enabled costs or a
 * fingerprint the config is returned unchanged.
 */
export function withPreviewFingerprint<T extends Record<string, unknown>>(runtimeConfig: T, fingerprint?: string | null): T {
  const costs = runtimeConfig?.costs as Record<string, unknown> | undefined;
  if (!costs || costs.enabled !== true || !fingerprint) return runtimeConfig;
  return { ...runtimeConfig, costs: { ...costs, preview_fingerprint: fingerprint } };
}

/**
 * Form state from a stored run's resolved `costs` section (rerun). Only values the user
 * typed (source USER) become overrides; instrument defaults are re-read from Market Master.
 * A run without a costs section keeps the instrument's automatic default.
 */
export function tradingCostsStateFromSnapshot(costs: unknown): TradingCostsState {
  if (!costs || typeof costs !== "object" || Array.isArray(costs)) return { ...INITIAL_TRADING_COSTS };
  const section = costs as Record<string, unknown>;
  if (section.enabled !== true) return { ...INITIAL_TRADING_COSTS, toggle: "off" };
  const sources = (section.sources && typeof section.sources === "object" ? section.sources : {}) as Record<string, unknown>;
  const userValue = (key: string) => (sources[key] === "USER" && section[key] !== null && section[key] !== undefined ? String(section[key]) : "");
  return {
    toggle: "on",
    spread: userValue("spread_price"),
    commission: userValue("commission_per_lot_round_turn"),
    slippage: userValue("slippage_price"),
    slippageOn: section.slippage_on === "NONE" ? "NONE" : "ENTRY_AND_STOP",
  };
}

/** Summary keys the backend writes when a run used the cost model. */
export interface RunCostSummary {
  gross_pnl?: number | null;
  total_spread_cost?: number | null;
  total_commission_cost?: number | null;
  total_slippage_cost?: number | null;
  total_costs?: number | null;
  avg_cost_per_trade?: number | null;
  costs_pct_of_gross_profit?: number | null;
  cost_model?: { enabled?: boolean; price_basis?: string; sources?: Record<string, string>; [key: string]: unknown } | null;
}

export function runUsedTradingCosts(summary?: RunCostSummary | null): boolean {
  if (!summary) return false;
  return summary.total_costs !== undefined && summary.total_costs !== null && Boolean(summary.cost_model?.enabled ?? true);
}

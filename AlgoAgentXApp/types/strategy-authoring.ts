/**
 * Shared strategy-authoring contract (Phase B).
 *
 * These types describe a strategy *draft* authored in the browser. They are
 * deliberately shaped so Phase C can persist and verify a draft through the
 * existing backend contract without reshaping it:
 *
 *   strategies.parameters.source_code      <- Python source (all three methods)
 *   strategies.parameters.strategy_params  <- constructor kwargs
 *   strategies.default_runtime_config      <- engine-managed risk / exits
 *
 * Backend references:
 *   AlgoAgentXAPI/strategies/base_strategy.py           (class + generate())
 *   AlgoAgentXAPI/app/services/dynamic_strategy_loader.py (sandbox + params)
 *   AlgoAgentXAPI/engine/backtest_engine.py             (Position semantics)
 *   AlgoAgentXAPI/app/services/trading/runtime_config_service.py (risk config)
 */

export const AUTHORING_SCHEMA_VERSION = 1 as const;

/* ------------------------------------------------------------------ */
/* Creation method                                                     */
/* ------------------------------------------------------------------ */

export type StrategyCreationMethod = "INDICATOR_BUILDER" | "PYTHON_EDITOR" | "PYTHON_UPLOAD";

/* ------------------------------------------------------------------ */
/* Metadata                                                            */
/* ------------------------------------------------------------------ */

export interface StrategyMetadata {
  name: string;
  description: string;
  /** Free text today (matches strategies.parameters.strategy_type). */
  strategyType: string;
  market: string;
  timeframe: string;
}

/* ------------------------------------------------------------------ */
/* Indicators                                                          */
/* ------------------------------------------------------------------ */

export type IndicatorType = "SMA" | "EMA" | "RSI" | "MACD" | "ADX" | "ATR" | "BBANDS" | "STOCH" | "VWAP";

/** A single configured indicator instance inside a builder strategy. */
export interface IndicatorConfig {
  /** Stable id, also the Python column prefix (e.g. "ema_1"). */
  id: string;
  type: IndicatorType;
  /** Numeric parameters keyed by the catalog's param keys (e.g. { period: 20 }). */
  params: Record<string, number>;
  /** Price column used as input where the indicator accepts one. */
  source?: PriceField;
}

export type PriceField = "Open" | "High" | "Low" | "Close" | "Volume";

/* ------------------------------------------------------------------ */
/* Conditions                                                          */
/* ------------------------------------------------------------------ */

export type ConditionOperand =
  | { kind: "indicator"; indicatorId: string; output: string }
  | { kind: "price"; field: PriceField }
  | { kind: "value"; value: number };

export type ConditionComparator = ">" | "<" | ">=" | "<=" | "crosses_above" | "crosses_below";

export interface StrategyCondition {
  id: string;
  left: ConditionOperand;
  comparator: ConditionComparator;
  right: ConditionOperand;
}

export type ConditionLogic = "AND" | "OR";

export interface ConditionGroup {
  enabled: boolean;
  logic: ConditionLogic;
  conditions: StrategyCondition[];
}

/* ------------------------------------------------------------------ */
/* Exits & risk (maps 1:1 onto the engine runtime config)              */
/* ------------------------------------------------------------------ */

/**
 * Exits are engine-managed. The backtest engine closes trades on SL, TP,
 * break-even / trailing stop moves and (optionally) an opposite signal.
 * A `Position` of 0 does NOT close an open trade, so indicator-driven exit
 * conditions are intentionally not part of this contract.
 */
export type StopLossMode = "ATR" | "SWING" | "FIXED_PERCENT";
/** POINTS / PERCENT are accepted by config validation but the engine falls back to ATR for them, so they are excluded. */
export type TrailingMode = "ATR_TRAIL" | "EMA20_TRAIL" | "SWING_TRAIL";

export interface ExitConfig {
  slMode: StopLossMode;
  rrRatio: number; // 0 < rr <= 10
  atrPeriod: number; // >= 2
  atrMultiplier: number; // > 0
  swingLookback: number;
  /** Fraction, e.g. 0.002 = 0.2 % */
  fixedPriceRiskPct: number;
  exitOnOppositeSignal: boolean;
  breakEvenEnabled: boolean;
  breakEvenTriggerR: number;
  trailingEnabled: boolean;
  trailingMode: TrailingMode;
  trailStartR: number;
  trailAtrMultiplier: number;
}

export interface RiskConfig {
  /** Fraction of capital, 0 < x <= 0.10 */
  riskPercent: number;
  maxTradesPerDay: number | null;
}

/* ------------------------------------------------------------------ */
/* Builder configuration                                               */
/* ------------------------------------------------------------------ */

export interface IndicatorBuilderConfig {
  indicators: IndicatorConfig[];
  longEntry: ConditionGroup;
  shortEntry: ConditionGroup;
  exits: ExitConfig;
  risk: RiskConfig;
}

/* ------------------------------------------------------------------ */
/* Python source                                                       */
/* ------------------------------------------------------------------ */

export type PythonSourceOrigin = "EDITOR" | "UPLOAD" | "BUILDER_GENERATED";

export interface PythonSource {
  code: string;
  origin: PythonSourceOrigin;
  fileName?: string;
  sizeBytes?: number;
}

/* ------------------------------------------------------------------ */
/* Draft & persistence state                                           */
/* ------------------------------------------------------------------ */

/**
 * LOCAL_DRAFT: exists only in this browser (localStorage), never saved to the account.
 * PERSISTED: linked to a strategy saved through /api/v1/user-strategies; savedAt is the
 * server's updatedAt. The browser copy is only a working copy of unsaved edits.
 */
export type DraftPersistence =
  | { state: "LOCAL_DRAFT"; savedAt: string | null }
  | { state: "PERSISTED"; strategyId: string; savedAt: string };

export interface StrategyAuthoringDraft {
  schemaVersion: typeof AUTHORING_SCHEMA_VERSION;
  method: StrategyCreationMethod;
  metadata: StrategyMetadata;
  builder: IndicatorBuilderConfig;
  editorSource: PythonSource;
  uploadSource: PythonSource | null;
  persistence: DraftPersistence;
}

/* ------------------------------------------------------------------ */
/* Engine runtime config (strategies.default_runtime_config)           */
/* ------------------------------------------------------------------ */

export interface EngineRuntimeConfig {
  risk: { risk_percent: number };
  execution: {
    allow_long: boolean;
    allow_short: boolean;
    max_trades_per_day: number | null;
    exit_on_opposite_signal: boolean;
  };
  sl_tp: {
    sl_mode: StopLossMode;
    rr_ratio: number;
    atr_period: number;
    atr_multiplier: number;
    swing_lookback: number;
    fixed_price_risk_pct: number;
  };
  trade_management: {
    break_even_enabled: boolean;
    break_even_trigger_r: number;
    trailing_enabled: boolean;
    trailing_mode: TrailingMode;
    trail_start_r: number;
    trail_atr_multiplier: number;
  };
}

/* ------------------------------------------------------------------ */
/* Phase C: /api/v1/user-strategies contract                           */
/* ------------------------------------------------------------------ */

/** Executable content. Any change invalidates the previous verification. */
export interface UserStrategyContentPayload {
  creation_method: StrategyCreationMethod;
  source_code: string;
  strategy_params: Record<string, number | string | boolean | null>;
  builder?: IndicatorBuilderConfig | null;
  source_file_name?: string | null;
  default_runtime_config?: EngineRuntimeConfig | null;
}

export interface UserStrategyMetadataPayload {
  name: string;
  description: string | null;
  strategy_type: string | null;
  market: string | null;
  timeframe: string | null;
}

export type UserStrategyCreatePayload = UserStrategyMetadataPayload & UserStrategyContentPayload;

export type UserStrategyUpdatePayload = Partial<UserStrategyMetadataPayload> & { content?: UserStrategyContentPayload };

export type UserStrategyLifecycle =
  | "DRAFT"
  | "VERIFICATION_PENDING"
  | "VERIFICATION_RUNNING"
  | "VERIFICATION_FAILED"
  | "BACKTEST_READY"
  | "ARCHIVED";

export type VerificationRunStatus = "QUEUED" | "RUNNING" | "PASSED" | "FAILED" | "ERROR";

export interface VerificationCheck {
  id: string;
  label: string;
  status: "pass" | "fail" | "warn" | "skip";
  detail?: string;
}

export interface StrategyVerificationRun {
  id: string;
  status: VerificationRunStatus;
  contractVersion: string;
  contentSha256: string | null;
  /** True only when this run verified the strategy's current content. */
  isCurrent: boolean;
  errors: string[];
  warnings: string[];
  checks: VerificationCheck[];
  stats: Record<string, unknown>;
  isolation: Record<string, unknown>;
  startedAt: string | null;
  completedAt: string | null;
  createdAt: string | null;
}

/** Metadata-only view (public discovery). Never contains source or builder settings. */
export interface PublicUserStrategy {
  id: string;
  name: string;
  description: string;
  strategyType: string | null;
  market: string | null;
  timeframe: string | null;
  creationMethod: StrategyCreationMethod | null;
  visibility: "PRIVATE" | "PUBLIC";
  lifecycleStatus: UserStrategyLifecycle;
  creatorName: string | null;
  verifiedAt: string | null;
  createdAt: string | null;
  updatedAt: string | null;
  isMine?: boolean;
}

/** Owner view. */
export interface UserStrategy extends PublicUserStrategy {
  createdBy: string | null;
  sourceCode: string;
  strategyParams: Record<string, number | string | boolean | null>;
  builder: IndicatorBuilderConfig | null;
  sourceFileName: string | null;
  authoringSchemaVersion: number | null;
  defaultRuntimeConfig: EngineRuntimeConfig | null;
  contentSha256: string | null;
  backtestReady: boolean;
  verification: StrategyVerificationRun | null;
  builderErrors: string[];
  /** Present on PATCH responses. */
  verificationInvalidated?: boolean;
  unpublished?: boolean;
  executor?: string;
}

export interface UserStrategyVerificationState {
  strategyId: string;
  lifecycleStatus: UserStrategyLifecycle;
  contentSha256: string | null;
  backtestReady: boolean;
  inProgress: boolean;
  latest: StrategyVerificationRun | null;
  history?: StrategyVerificationRun[];
}

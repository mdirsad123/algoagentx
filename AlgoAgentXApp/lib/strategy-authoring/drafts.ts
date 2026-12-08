import {
  AUTHORING_SCHEMA_VERSION,
  type StrategyAuthoringDraft,
  type UserStrategy,
  type UserStrategyContentPayload,
  type UserStrategyCreatePayload,
  type UserStrategyMetadataPayload,
} from "@/types/strategy-authoring";
import { builderStrategyParams, createDefaultBuilderConfig, generateBuilderPython, toEngineRuntimeConfig } from "./builder";
import { EXAMPLE_STRATEGY_SOURCE } from "./python-source";

/**
 * The browser working copy (localStorage). A draft is either LOCAL_DRAFT (never saved
 * to the account) or linked to a saved strategy (PERSISTED + strategyId). Saving to the
 * account always goes through /api/v1/user-strategies; the browser copy never claims a
 * verification state.
 */
const STORAGE_KEY = "algoagentx.strategyAuthoringDraft.v1";

export function createEmptyDraft(): StrategyAuthoringDraft {
  return {
    schemaVersion: AUTHORING_SCHEMA_VERSION,
    method: "INDICATOR_BUILDER",
    metadata: { name: "", description: "", strategyType: "", market: "", timeframe: "" },
    builder: createDefaultBuilderConfig(),
    editorSource: { code: EXAMPLE_STRATEGY_SOURCE, origin: "EDITOR" },
    uploadSource: null,
    persistence: { state: "LOCAL_DRAFT", savedAt: null },
  };
}

export function loadLocalDraft(): StrategyAuthoringDraft | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as StrategyAuthoringDraft;
    if (!parsed || parsed.schemaVersion !== AUTHORING_SCHEMA_VERSION) return null;
    const persistence =
      parsed.persistence?.state === "PERSISTED" && typeof parsed.persistence.strategyId === "string"
        ? parsed.persistence
        : { state: "LOCAL_DRAFT" as const, savedAt: parsed.persistence?.savedAt ?? null };
    return { ...createEmptyDraft(), ...parsed, persistence };
  } catch {
    return null;
  }
}

/** Store the working copy in this browser. A draft linked to a saved strategy stays linked. */
export function saveLocalDraft(draft: StrategyAuthoringDraft): StrategyAuthoringDraft {
  const next: StrategyAuthoringDraft =
    draft.persistence.state === "PERSISTED" ? draft : { ...draft, persistence: { state: "LOCAL_DRAFT", savedAt: new Date().toISOString() } };
  window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
  return next;
}

export function clearLocalDraft(): void {
  if (typeof window === "undefined") return;
  window.localStorage.removeItem(STORAGE_KEY);
}

/** Content fingerprint used for the "unsaved changes" indicator. */
export function draftFingerprint(draft: StrategyAuthoringDraft): string {
  const { persistence: _ignored, ...content } = draft;
  return JSON.stringify(content);
}

/** The Python source that would be persisted for the draft's active method. */
export function draftSourceCode(draft: StrategyAuthoringDraft): string {
  switch (draft.method) {
    case "INDICATOR_BUILDER":
      return generateBuilderPython(draft.builder, draft.metadata);
    case "PYTHON_UPLOAD":
      return draft.uploadSource?.code ?? "";
    case "PYTHON_EDITOR":
    default:
      return draft.editorSource.code;
  }
}

const optional = (value: string) => value.trim() || null;

export function toUserStrategyMetadata(draft: StrategyAuthoringDraft): UserStrategyMetadataPayload {
  const { metadata } = draft;
  return {
    name: metadata.name.trim(),
    description: optional(metadata.description),
    strategy_type: optional(metadata.strategyType),
    market: optional(metadata.market),
    timeframe: optional(metadata.timeframe),
  };
}

/**
 * Executable content for the active method. Builder strategies carry their settings and
 * engine runtime config; Python strategies use their own class defaults and the engine's
 * default runtime config.
 */
export function toUserStrategyContent(draft: StrategyAuthoringDraft): UserStrategyContentPayload {
  const isBuilder = draft.method === "INDICATOR_BUILDER";
  return {
    creation_method: draft.method,
    source_code: draftSourceCode(draft),
    strategy_params: isBuilder ? builderStrategyParams(draft.builder) : {},
    builder: isBuilder ? draft.builder : null,
    source_file_name: draft.method === "PYTHON_UPLOAD" ? draft.uploadSource?.fileName ?? null : null,
    default_runtime_config: isBuilder ? toEngineRuntimeConfig(draft.builder) : null,
  };
}

export function toUserStrategyCreatePayload(draft: StrategyAuthoringDraft): UserStrategyCreatePayload {
  return { ...toUserStrategyMetadata(draft), ...toUserStrategyContent(draft) };
}

/** Same comparison the server makes (content vs metadata), from the owner view. */
export function savedContentOf(strategy: UserStrategy): UserStrategyContentPayload {
  const isBuilder = strategy.creationMethod === "INDICATOR_BUILDER";
  return {
    creation_method: strategy.creationMethod ?? "PYTHON_EDITOR",
    source_code: strategy.sourceCode,
    strategy_params: strategy.strategyParams ?? {},
    builder: isBuilder ? strategy.builder : null,
    source_file_name: strategy.creationMethod === "PYTHON_UPLOAD" ? strategy.sourceFileName ?? null : null,
    default_runtime_config: isBuilder ? strategy.defaultRuntimeConfig : null,
  };
}

const stable = (value: unknown): string =>
  JSON.stringify(value, (_key, v) =>
    v && typeof v === "object" && !Array.isArray(v) ? Object.fromEntries(Object.entries(v).sort(([a], [b]) => a.localeCompare(b))) : v,
  );

export function contentDiffers(a: UserStrategyContentPayload, b: UserStrategyContentPayload): boolean {
  return stable(a) !== stable(b);
}

/** Open a saved strategy for editing. */
export function draftFromUserStrategy(strategy: UserStrategy): StrategyAuthoringDraft {
  const empty = createEmptyDraft();
  const method = strategy.creationMethod ?? "PYTHON_EDITOR";
  return {
    ...empty,
    method,
    metadata: {
      name: strategy.name ?? "",
      description: strategy.description ?? "",
      strategyType: strategy.strategyType ?? "",
      market: strategy.market ?? "",
      timeframe: strategy.timeframe ?? "",
    },
    builder: method === "INDICATOR_BUILDER" && strategy.builder ? strategy.builder : empty.builder,
    editorSource: method === "PYTHON_EDITOR" ? { code: strategy.sourceCode, origin: "EDITOR" } : empty.editorSource,
    uploadSource:
      method === "PYTHON_UPLOAD"
        ? {
            code: strategy.sourceCode,
            origin: "UPLOAD",
            fileName: strategy.sourceFileName ?? "strategy.py",
            sizeBytes: new Blob([strategy.sourceCode]).size,
          }
        : null,
    persistence: { state: "PERSISTED", strategyId: strategy.id, savedAt: strategy.updatedAt ?? new Date().toISOString() },
  };
}

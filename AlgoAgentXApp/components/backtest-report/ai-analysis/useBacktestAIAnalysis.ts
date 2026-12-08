"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { backtestsApi, type BacktestAIAnalysisRecord, type BacktestAIAnalysisState } from "@/lib/api/backtests";
import { formatErrorMessage, parseApiError } from "@/lib/api/error";

import { describeAIError, generationBlocker, type AIRequestError } from "./ai-analysis-utils";

const POLL_INTERVAL_MS = 4000;
const MAX_POLLS = 75; // ~5 minutes, the server's stale-pending window

export type AIAnalysisPhase = "loading" | "load_error" | "idle" | "generating" | "in_progress" | "ready";

/**
 * Saved analysis + quota for one backtest.
 *
 * Loading only reads the saved state (GET, never a model call). A model request is made only by
 * ``generate()``, which the UI calls from an explicit click. While another request for the same
 * backtest is running (e.g. another tab), the state is polled until it finishes.
 */
export function useBacktestAIAnalysis(backtestId: string | undefined) {
  const [state, setState] = useState<BacktestAIAnalysisState | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [generating, setGenerating] = useState(false);
  const [requestError, setRequestError] = useState<AIRequestError | null>(null);
  const busy = useRef(false);
  const polls = useRef(0);

  const refresh = useCallback(
    async (options: { silent?: boolean } = {}) => {
      if (!backtestId) return;
      if (!options.silent) {
        setLoading(true);
        setLoadError(null);
      }
      try {
        const next = await backtestsApi.getAIAnalysis(backtestId);
        setState(next ?? null);
        setLoadError(null);
      } catch (err) {
        if (!options.silent) setLoadError(formatErrorMessage(parseApiError(err)));
      } finally {
        if (!options.silent) setLoading(false);
      }
    },
    [backtestId],
  );

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // Poll while a request started elsewhere is still running.
  const inProgress = Boolean(state?.in_progress) && !generating;
  useEffect(() => {
    if (!inProgress) {
      polls.current = 0;
      return;
    }
    if (polls.current >= MAX_POLLS) return;
    const timer = window.setTimeout(() => {
      polls.current += 1;
      void refresh({ silent: true });
    }, POLL_INTERVAL_MS);
    return () => window.clearTimeout(timer);
  }, [inProgress, state, refresh]);

  const generate = useCallback(
    async (options: { regenerate?: boolean } = {}): Promise<BacktestAIAnalysisRecord | null> => {
      if (!backtestId || busy.current) return null;
      busy.current = true;
      setGenerating(true);
      setRequestError(null);
      try {
        const record = await backtestsApi.generateAIAnalysis(backtestId, options);
        if (record) {
          setState((prev) => (prev ? { ...prev, analysis: record, in_progress: false } : prev));
        }
        void refresh({ silent: true }); // quota / usage counters
        return record ?? null;
      } catch (err) {
        const described = describeAIError(err);
        setRequestError(described);
        if (described.kind === "in_progress") {
          setState((prev) => (prev ? { ...prev, in_progress: true } : prev));
        } else {
          void refresh({ silent: true });
        }
        return null;
      } finally {
        busy.current = false;
        setGenerating(false);
      }
    },
    [backtestId, refresh],
  );

  const record = state?.analysis ?? null;
  const phase: AIAnalysisPhase = loading
    ? "loading"
    : loadError && !state
      ? "load_error"
      : generating
        ? "generating"
        : state?.in_progress
          ? "in_progress"
          : record?.analysis
            ? "ready"
            : "idle";

  return {
    state,
    record,
    phase,
    loadError,
    requestError,
    blocker: generationBlocker(state),
    generating,
    refresh,
    generate,
    clearRequestError: () => setRequestError(null),
  };
}

export type BacktestAIAnalysisController = ReturnType<typeof useBacktestAIAnalysis>;

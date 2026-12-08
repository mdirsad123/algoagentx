"use client";

import { Ban, Eye, Loader2, Lock, RefreshCw, RotateCcw, Sparkles } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

import type { BacktestAIAnalysisController } from "./useBacktestAIAnalysis";

type Props = {
  controller: BacktestAIAnalysisController;
  panelOpen: boolean;
  /** Open the panel (and scroll to it). */
  onOpen: () => void;
  /** Ask for regeneration (opens the confirmation in the panel; never generates directly). */
  onRequestRegenerate: () => void;
  /** Explicit first generation / retry. */
  onGenerate: () => void;
  /** Plan does not include AI analysis: show the upgrade modal (never calls the API). */
  onUpgrade: () => void;
  className?: string;
};

type ButtonState = {
  label: string;
  hint: string;
  icon: "spin" | "sparkles" | "eye" | "regen" | "retry" | "lock" | "limit";
  disabled?: boolean;
  onClick?: () => void;
};

/** Report header action whose label follows the analysis lifecycle. */
export function AIAnalysisButton({ controller, panelOpen, onOpen, onRequestRegenerate, onGenerate, onUpgrade, className }: Props) {
  const { phase, record, requestError, blocker, state: aiState } = controller;
  const feature = aiState?.feature;
  const needsUpgrade = blocker?.kind === "upgrade";
  const allowance = feature?.access ? `${feature.remaining} of ${feature.limit} left this month` : "";

  const state: ButtonState = (() => {
    if (phase === "loading") return { label: "AI Analysis", hint: "Checking saved analysis", icon: "spin", disabled: true };
    if (phase === "generating" || phase === "in_progress") return { label: "Analyzing…", hint: "This can take up to a minute", icon: "spin", disabled: true };
    if (phase === "load_error") return { label: "AI Analysis", hint: "Couldn't load — open to retry", icon: "retry", onClick: onOpen };
    if (record?.analysis) {
      if (!panelOpen) {
        return { label: "View AI Analysis", hint: record.is_current === false ? "Data changed since analysis" : "Saved analysis", icon: "eye", onClick: onOpen };
      }
      if (needsUpgrade) return { label: "Regenerate Analysis", hint: "Paid plans only", icon: "lock", onClick: onUpgrade };
      return { label: "Regenerate Analysis", hint: blocker ? blocker.title : `Uses 1 · ${allowance}`, icon: "regen", onClick: onRequestRegenerate };
    }
    if (needsUpgrade) return { label: "Analyze with AI", hint: "Available on paid plans", icon: "lock", onClick: onUpgrade };
    if (blocker?.kind === "quota") return { label: "Monthly Limit Reached", hint: "Upgrade for more analyses", icon: "limit", onClick: onOpen };
    if (requestError?.retryable) return { label: "Retry Analysis", hint: "Last attempt failed", icon: "retry", onClick: onGenerate };
    if (blocker || requestError) return { label: "AI Analysis", hint: blocker?.title || requestError?.title || "", icon: "sparkles", onClick: onOpen };
    return { label: "Analyze with AI", hint: allowance || "Evidence-based review", icon: "sparkles", onClick: onGenerate };
  })();

  const Icon = { spin: Loader2, sparkles: Sparkles, eye: Eye, regen: RefreshCw, retry: RotateCcw, lock: Lock, limit: Ban }[state.icon];

  return (
    <div className={cn("flex flex-col gap-1", className)}>
      <Button
        type="button"
        disabled={state.disabled}
        onClick={state.onClick}
        aria-expanded={panelOpen}
        aria-controls="backtest-ai-analysis"
        title={state.hint}
        className="rounded-xl border border-brand-lavender/40 bg-gradient-to-r from-brand-purple to-brand-highlight/80 text-white shadow-lg shadow-brand-purple/25 hover:from-brand-purple/90 hover:to-brand-highlight/70 disabled:opacity-70"
      >
        <Icon className={cn("mr-2 h-4 w-4", state.icon === "spin" && "animate-spin")} />
        {state.label}
      </Button>
      <span className="max-w-[11rem] truncate px-1 text-[10px] leading-none text-muted-foreground">{state.hint}</span>
    </div>
  );
}

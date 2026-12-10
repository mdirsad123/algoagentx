"use client";

import { Loader2, RefreshCw } from "lucide-react";
import { summarizeReason, type ReadinessState } from "@/lib/live/deployment-readiness";

export interface FundedReadinessPanelProps {
  profileLabel: string;
  accountLabel?: string | null;
  stats: Array<{ label: string; value: string }>;
  guardStats: Array<{ label: string; value: string }>;
  state: ReadinessState;
  checkedAt?: string | null;
  reason?: string | null;
  canRecheck: boolean;
  onRecheck: () => void;
  /** Present only when the server reports a conflicting assignment that may be released. */
  onRelease?: () => void;
  releasing?: boolean;
}

const BADGE: Record<ReadinessState, { text: string; cls: string }> = {
  READY: { text: "Ready", cls: "border-emerald-300/30 bg-emerald-400/10 text-emerald-200" },
  BLOCKED: { text: "Blocked", cls: "border-rose-300/30 bg-rose-400/10 text-rose-200" },
  OUTDATED: { text: "Outdated", cls: "border-amber-300/30 bg-amber-400/10 text-amber-200" },
  NOT_CHECKED: { text: "Not checked", cls: "border-white/15 bg-white/5 text-purple-200" },
  CHECKING: { text: "Checking", cls: "border-white/15 bg-white/5 text-purple-200" },
};

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <dt className="truncate text-[11px] uppercase tracking-wide text-purple-300/80">{label}</dt>
      <dd className="mt-0.5 truncate text-sm font-medium text-white" title={value}>{value}</dd>
    </div>
  );
}

/** Compact funded profile + server readiness summary for the New Deployment form. */
export function FundedReadinessPanel(props: FundedReadinessPanelProps) {
  const { state, reason } = props;
  const badge = BADGE[state];
  const hint = state === "NOT_CHECKED" ? "Sync the broker to run the server check."
    : state === "OUTDATED" ? "Settings changed or the check expired."
    : state === "BLOCKED" ? summarizeReason(reason) : null;
  return (
    <section className="rounded-xl border border-white/10 bg-black/10 p-4" data-testid="funded-readiness-panel">
      <header className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <h4 className="truncate text-sm font-semibold text-white">{props.profileLabel}</h4>
          {props.accountLabel && <p className="truncate text-xs text-purple-300/80">{props.accountLabel} · shared profile and risk budget for every deployment on this account</p>}
        </div>
        <div className="flex items-center gap-2">
          {props.checkedAt && state === "READY" && <span className="text-[11px] text-purple-300/80">checked {new Date(props.checkedAt).toLocaleTimeString()}</span>}
          <span className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-xs font-medium ${badge.cls}`} data-testid="readiness-badge">
            {state === "CHECKING" && <Loader2 className="h-3 w-3 animate-spin" />}{badge.text}
          </span>
          {props.canRecheck && state !== "CHECKING" && (
            <button type="button" onClick={props.onRecheck} title="Re-check readiness" className="rounded-md border border-white/10 p-1 text-purple-200 hover:bg-white/10">
              <RefreshCw className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </header>

      <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-3 sm:grid-cols-3 xl:grid-cols-6">
        {props.stats.map((s) => <Stat key={s.label} {...s} />)}
        {state === "READY" && props.guardStats.map((s) => <Stat key={s.label} {...s} />)}
      </dl>

      {hint && (
        <div className={`mt-3 border-t border-white/10 pt-3 text-xs ${state === "BLOCKED" ? "text-rose-200" : "text-amber-200"}`}>
          <p data-testid="readiness-hint">{hint}</p>
          {state === "BLOCKED" && reason && (
            <details className="mt-1.5 text-purple-200/90">
              <summary className="cursor-pointer select-none text-[11px] uppercase tracking-wide text-purple-300 hover:text-white">Details</summary>
              <p className="mt-1.5 whitespace-pre-wrap break-words rounded-md bg-black/20 p-2 leading-relaxed">{reason}</p>
              {props.onRelease && (
                <button type="button" onClick={props.onRelease} disabled={props.releasing}
                  className="mt-2 rounded-md border border-white/15 px-2.5 py-1 text-xs text-white hover:bg-white/10 disabled:opacity-50">
                  {props.releasing ? "Releasing…" : "Release current assignment"}
                </button>
              )}
            </details>
          )}
        </div>
      )}
    </section>
  );
}

export default FundedReadinessPanel;

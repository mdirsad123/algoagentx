"use client";

import type { ReactNode } from "react";
import Link from "next/link";
import { AlertTriangle, Info, type LucideIcon } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { BacktestAIEvidence } from "@/lib/api/backtests";
import { cn } from "@/lib/utils";

import { formatEvidenceValue, metricLabel, type AIBlocker } from "./ai-analysis-utils";

export type Tone = "violet" | "emerald" | "rose" | "amber" | "sky";

const TONE: Record<Tone, { icon: string; border: string; bg: string }> = {
  violet: { icon: "text-violet-300", border: "border-brand-lavender/25", bg: "bg-brand-violet/[0.06]" },
  emerald: { icon: "text-emerald-300", border: "border-emerald-400/20", bg: "bg-emerald-500/[0.05]" },
  rose: { icon: "text-rose-300", border: "border-rose-400/20", bg: "bg-rose-500/[0.05]" },
  amber: { icon: "text-amber-300", border: "border-amber-400/25", bg: "bg-amber-500/[0.06]" },
  sky: { icon: "text-sky-300", border: "border-sky-400/20", bg: "bg-sky-500/[0.05]" },
};

/** A titled block inside the AI panel. */
export function AISection({ icon: Icon, title, tone = "violet", description, children, className }: {
  icon: LucideIcon; title: string; tone?: Tone; description?: string; children: ReactNode; className?: string;
}) {
  return (
    <section className={cn("rounded-xl border p-4", TONE[tone].border, TONE[tone].bg, className)}>
      <div className="mb-3 flex items-start gap-2">
        <Icon className={cn("mt-0.5 h-4 w-4 shrink-0", TONE[tone].icon)} />
        <div className="min-w-0">
          <h3 className="text-sm font-semibold text-foreground">{title}</h3>
          {description ? <p className="text-xs text-muted-foreground">{description}</p> : null}
        </div>
      </div>
      {children}
    </section>
  );
}

/** Supporting metrics cited for a finding (values verified server-side). */
export function EvidenceList({ evidence, currencySymbol, label = "Supporting metrics" }: {
  evidence: BacktestAIEvidence[]; currencySymbol?: string | null; label?: string;
}) {
  if (!evidence?.length) return null;
  return (
    <div className="mt-2">
      <p className="mb-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">{label}</p>
      <ul className="flex flex-wrap gap-1.5">
        {evidence.map((item) => (
          <li
            key={`${item.metric}-${String(item.value)}`}
            title={item.metric}
            className="inline-flex max-w-full items-center gap-1.5 rounded-lg border border-white/10 bg-navy-900/60 px-2 py-1 text-xs"
          >
            <span className="truncate text-muted-foreground">{metricLabel(item.metric)}</span>
            <span className="shrink-0 font-semibold tabular-nums text-foreground">{formatEvidenceValue(item.metric, item.value, currencySymbol)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** One strength / weakness / pattern. */
export function FindingItem({ title, detail, badge, evidence, currencySymbol }: {
  title: string; detail: string; badge?: ReactNode; evidence: BacktestAIEvidence[]; currencySymbol?: string | null;
}) {
  return (
    <li className="rounded-lg border border-white/[0.06] bg-navy-900/40 p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <p className="text-sm font-medium text-foreground">{title}</p>
        {badge}
      </div>
      <p className="mt-1 text-sm leading-relaxed text-ink-secondary">{detail}</p>
      <EvidenceList evidence={evidence} currencySymbol={currencySymbol} />
    </li>
  );
}

export function EmptyNote({ children }: { children: ReactNode }) {
  return <p className="text-sm text-muted-foreground">{children}</p>;
}

export const IMPACT_VARIANT = { high: "destructive", medium: "warning", low: "secondary" } as const;
export const CONFIDENCE_VARIANT = { high: "success", medium: "warning", low: "destructive" } as const;

/** Notice box for blockers and errors, with an optional link and retry. */
export function AINotice({ notice, tone = "amber", onRetry, retrying }: {
  notice: Omit<AIBlocker, "kind">; tone?: "amber" | "rose" | "sky"; onRetry?: () => void; retrying?: boolean;
}) {
  const Icon = tone === "sky" ? Info : AlertTriangle;
  return (
    <div role={tone === "rose" ? "alert" : "status"} className={cn("flex flex-col gap-3 rounded-xl border p-4 sm:flex-row sm:items-center sm:justify-between", TONE[tone].border, TONE[tone].bg)}>
      <div className="flex items-start gap-2">
        <Icon className={cn("mt-0.5 h-4 w-4 shrink-0", TONE[tone].icon)} />
        <div>
          <p className="text-sm font-semibold text-foreground">{notice.title}</p>
          <p className="text-sm text-ink-secondary">{notice.message}</p>
        </div>
      </div>
      <div className="flex shrink-0 gap-2">
        {notice.action ? (
          <Button asChild size="sm" variant="outline" className="rounded-lg">
            <Link href={notice.action.href}>{notice.action.label}</Link>
          </Button>
        ) : null}
        {onRetry ? (
          <Button size="sm" onClick={onRetry} disabled={retrying} className="rounded-lg bg-primary text-primary-foreground hover:bg-primary/90">
            Retry
          </Button>
        ) : null}
      </div>
    </div>
  );
}

export { Badge };

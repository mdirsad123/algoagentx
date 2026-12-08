"use client";

import {
  AlertTriangle,
  Bot,
  Clock,
  FlaskConical,
  Gauge,
  ListChecks,
  Loader2,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  Target,
  TrendingDown,
  TrendingUp,
  X,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader } from "@/components/ui/card";
import type { BacktestAIAnalysisRecord, BacktestAIFeatureStatus } from "@/lib/api/backtests";
import { formatDateTimeIST } from "@/lib/timezone";

import {
  AINotice,
  AISection,
  Badge,
  CONFIDENCE_VARIANT,
  EmptyNote,
  EvidenceList,
  FindingItem,
  IMPACT_VARIANT,
} from "./AIAnalysisParts";
import { SAMPLE_LABEL, formatResetDate } from "./ai-analysis-utils";
import type { BacktestAIAnalysisController } from "./useBacktestAIAnalysis";

type Props = {
  controller: BacktestAIAnalysisController;
  currencySymbol?: string | null;
  confirmingRegenerate: boolean;
  onConfirmingRegenerateChange: (value: boolean) => void;
  onGenerate: (options?: { regenerate?: boolean }) => void;
  onUpgrade: () => void;
  onClose: () => void;
};

const SAMPLE_VARIANT = { too_small: "destructive", insufficient: "destructive", limited: "warning", adequate: "success" } as const;

function MetaLine({ record }: { record: BacktestAIAnalysisRecord }) {
  const items = [
    record.completed_at ? { icon: Clock, text: `Generated ${formatDateTimeIST(record.completed_at)}` } : null,
    record.provider ? { icon: Bot, text: [record.provider, record.model].filter(Boolean).join(" · ") } : null,
    { icon: Target, text: `${record.trade_count} closed trades analysed` },
  ].filter(Boolean) as Array<{ icon: typeof Clock; text: string }>;
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
      {items.map(({ icon: Icon, text }) => (
        <span key={text} className="inline-flex items-center gap-1">
          <Icon className="h-3.5 w-3.5" />
          {text}
        </span>
      ))}
      {record.credits_charged > 0 ? <span>{record.credits_charged} credits used</span> : null}
      <span className="hidden sm:inline">Prompt {record.prompt_version}</span>
    </div>
  );
}

const planName = (code?: string | null) => (code ? code.charAt(0) + code.slice(1).toLowerCase() : "");

/** Current plan + monthly allowance, exactly as resolved by the server. */
function QuotaMeter({ feature, onUpgrade }: { feature: BacktestAIFeatureStatus; onUpgrade: () => void }) {
  if (!feature.access) {
    return (
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-white/[0.06] bg-navy-900/40 px-3 py-2 text-xs">
        <span className="text-muted-foreground">
          Current plan: <span className="font-semibold text-foreground">{planName(feature.current_plan) || "Free"}</span> · AI analysis not included
        </span>
        <Button size="sm" variant="outline" onClick={onUpgrade} className="h-7 rounded-lg px-2 text-xs">See plans</Button>
      </div>
    );
  }
  const pct = feature.limit > 0 ? Math.min(100, Math.round((feature.used / feature.limit) * 100)) : 100;
  const exhausted = feature.remaining <= 0;
  return (
    <div className="rounded-lg border border-white/[0.06] bg-navy-900/40 px-3 py-2">
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-xs">
        <span className="text-muted-foreground">
          <Badge variant="secondary" className="mr-2">{planName(feature.current_plan)} plan</Badge>
          <span className={exhausted ? "font-semibold text-rose-200" : "font-semibold text-foreground"}>{feature.remaining}</span>
          {" "}of {feature.limit} AI analyses left this month
        </span>
        <span className="text-muted-foreground">Used {feature.used}/{feature.limit} · Resets {formatResetDate(feature.resets_at)} (UTC)</span>
      </div>
      <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-white/[0.06]" role="progressbar" aria-valuenow={feature.used} aria-valuemin={0} aria-valuemax={feature.limit} aria-label="Monthly AI analyses used">
        <div className={exhausted ? "h-full bg-rose-400/80" : "h-full bg-gradient-to-r from-brand-purple to-brand-highlight"} style={{ width: `${pct}%` }} />
      </div>
      {feature.charging_enabled ? (
        <p className="mt-1 text-[11px] text-amber-200">
          Analyses in your monthly allowance are included in your plan. {exhausted ? "Each further" : "Beyond it, each"} analysis costs {feature.credits_per_request} credits (refunded automatically if it fails).
        </p>
      ) : null}
    </div>
  );
}

function RegenerateConfirm({ controller, onConfirm, onCancel }: {
  controller: BacktestAIAnalysisController; onConfirm: () => void; onCancel: () => void;
}) {
  const { state, blocker } = controller;
  const feature = state?.feature;
  const cached = controller.record?.is_current !== false;
  return (
    <div className="rounded-xl border border-brand-lavender/30 bg-brand-violet/10 p-4">
      <p className="text-sm font-semibold text-foreground">Regenerate this analysis?</p>
      {blocker ? (
        <p className="mt-1 text-sm text-amber-200">{blocker.title}: {blocker.message}</p>
      ) : (
        <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm text-ink-secondary">
          {feature && feature.remaining > 0 ? (
            <li>
              Uses 1 of your {feature.remaining} remaining AI analyses this month ({feature.used}/{feature.limit} used, resets {formatResetDate(feature.resets_at)} UTC). Included in your plan.
            </li>
          ) : null}
          {feature && feature.remaining <= 0 && feature.charging_enabled ? (
            <li>Your monthly allowance is used up: this analysis costs {feature.credits_per_request} credits; refunded automatically if it fails.</li>
          ) : null}
          {cached ? <li>Your backtest data hasn&apos;t changed, so the result may be similar to the current analysis.</li> : null}
          <li>The current analysis stays visible until the new one is ready.</li>
        </ul>
      )}
      <div className="mt-3 flex flex-wrap gap-2">
        <Button size="sm" onClick={onConfirm} disabled={Boolean(blocker)} className="rounded-lg bg-primary text-primary-foreground hover:bg-primary/90">
          <RefreshCw className="mr-2 h-4 w-4" />
          Regenerate Analysis
        </Button>
        <Button size="sm" variant="outline" onClick={onCancel} className="rounded-lg">Cancel</Button>
      </div>
    </div>
  );
}

function GeneratingState({ tradeCount }: { tradeCount?: number }) {
  return (
    <div className="flex flex-col items-center gap-3 rounded-xl border border-brand-lavender/20 bg-brand-violet/[0.06] px-4 py-10 text-center" role="status" aria-live="polite">
      <Loader2 className="h-8 w-8 animate-spin text-violet-300" />
      <p className="text-sm font-semibold text-foreground">Analyzing {tradeCount ? `${tradeCount} closed trades` : "your backtest"}…</p>
      <p className="max-w-md text-xs text-muted-foreground">
        Metrics are computed on our servers and every finding is checked against them. This usually takes 10–60 seconds; you can keep reviewing the report.
      </p>
    </div>
  );
}

function AnalysisBody({ record, currencySymbol }: { record: BacktestAIAnalysisRecord; currencySymbol?: string | null }) {
  const a = record.analysis!;
  const sample = a.sample_size;
  return (
    <div className="space-y-4">
      {sample.warnings.length ? (
        <div role="note" className={`rounded-xl border p-4 ${sample.insufficient ? "border-rose-400/30 bg-rose-500/[0.07]" : "border-amber-400/25 bg-amber-500/[0.06]"}`}>
          <div className="mb-1 flex items-center gap-2">
            <ShieldAlert className={`h-4 w-4 ${sample.insufficient ? "text-rose-300" : "text-amber-300"}`} />
            <p className="text-sm font-semibold text-foreground">
              {sample.insufficient ? "Insufficient sample size — treat findings as weak hypotheses" : "Sample-size warnings"}
            </p>
          </div>
          <ul className="list-disc space-y-0.5 pl-5 text-sm text-ink-secondary">
            {sample.warnings.map((warning) => <li key={warning}>{warning}</li>)}
          </ul>
        </div>
      ) : null}

      <AISection icon={Sparkles} title="Executive summary">
        <p className="text-sm leading-relaxed text-ink-secondary">{a.summary}</p>
      </AISection>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <AISection icon={TrendingUp} title="Strengths" tone="emerald">
          {a.strengths.length ? (
            <ul className="space-y-2">
              {a.strengths.map((f) => <FindingItem key={f.title} {...f} currencySymbol={currencySymbol} />)}
            </ul>
          ) : <EmptyNote>No verified strengths.</EmptyNote>}
        </AISection>
        <AISection icon={TrendingDown} title="Weaknesses" tone="rose">
          {a.weaknesses.length ? (
            <ul className="space-y-2">
              {a.weaknesses.map((f) => (
                <FindingItem key={f.title} {...f} currencySymbol={currencySymbol}
                  badge={<Badge variant={IMPACT_VARIANT[f.impact] ?? "secondary"} className="capitalize">{f.impact} impact</Badge>} />
              ))}
            </ul>
          ) : <EmptyNote>No verified weaknesses.</EmptyNote>}
        </AISection>
      </div>

      <AISection icon={AlertTriangle} title="Worst performance patterns" tone="amber">
        {a.worst_patterns.length ? (
          <ul className="grid grid-cols-1 gap-2 md:grid-cols-2">
            {a.worst_patterns.map((f) => (
              <FindingItem key={f.title} {...f} currencySymbol={currencySymbol}
                badge={f.affected_trades ? <Badge variant="secondary">{f.affected_trades} trades</Badge> : undefined} />
            ))}
          </ul>
        ) : <EmptyNote>No verified patterns.</EmptyNote>}
      </AISection>

      <AISection icon={Target} title="Recommended improvements" description="Ranked hypotheses to test — not guaranteed improvements or trading instructions.">
        {a.improvement_experiments.length ? (
          <ol className="space-y-2">
            {a.improvement_experiments.map((e) => (
              <li key={e.rank} className="rounded-lg border border-white/[0.06] bg-navy-900/40 p-3">
                <div className="flex items-start gap-3">
                  <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-brand-violet/25 text-xs font-bold text-violet-200">{e.rank}</span>
                  <div className="min-w-0 flex-1">
                    <p className="text-sm font-medium text-foreground">{e.change_to_test}</p>
                    <p className="mt-0.5 text-sm text-ink-secondary"><span className="text-muted-foreground">Hypothesis: </span>{e.hypothesis}</p>
                    <p className="mt-0.5 text-sm text-ink-secondary"><span className="text-muted-foreground">Why: </span>{e.rationale}</p>
                    <EvidenceList evidence={e.evidence} currencySymbol={currencySymbol} />
                  </div>
                </div>
              </li>
            ))}
          </ol>
        ) : <EmptyNote>No verified recommendations.</EmptyNote>}
      </AISection>

      <AISection icon={FlaskConical} title="Validation experiments" tone="sky" description="How to test each idea with new backtests before relying on it.">
        <div className="space-y-3">
          {a.improvement_experiments.length ? (
            <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
              {a.improvement_experiments.map((e) => (
                <div key={e.rank} className="rounded-lg border border-white/[0.06] bg-navy-900/40 p-3 text-sm">
                  <p className="font-medium text-foreground">#{e.rank} · {e.change_to_test}</p>
                  <dl className="mt-1 space-y-1 text-ink-secondary">
                    <div><dt className="inline text-muted-foreground">Test: </dt><dd className="inline">{e.how_to_test}</dd></div>
                    <div><dt className="inline text-muted-foreground">Success if: </dt><dd className="inline">{e.success_criteria}</dd></div>
                    {e.risks ? <div><dt className="inline text-muted-foreground">Risks: </dt><dd className="inline">{e.risks}</dd></div> : null}
                  </dl>
                </div>
              ))}
            </div>
          ) : null}
          {a.validation_plan.length ? (
            <div>
              <p className="mb-1 flex items-center gap-1 text-xs font-medium uppercase tracking-wide text-muted-foreground">
                <ListChecks className="h-3.5 w-3.5" />Validation plan
              </p>
              <ol className="list-decimal space-y-0.5 pl-5 text-sm text-ink-secondary">
                {a.validation_plan.map((step) => <li key={step}>{step}</li>)}
              </ol>
            </div>
          ) : null}
        </div>
      </AISection>

      <AISection icon={Gauge} title="Confidence">
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant={CONFIDENCE_VARIANT[a.confidence]} className="capitalize">{a.confidence} confidence</Badge>
          <Badge variant={SAMPLE_VARIANT[sample.level]}>{SAMPLE_LABEL[sample.level]} · {sample.trade_count} trades</Badge>
          {a.model_confidence && a.model_confidence !== a.confidence ? (
            <span className="text-xs text-muted-foreground">Capped from “{a.model_confidence}” because of sample size.</span>
          ) : null}
        </div>
        <p className="mt-2 text-sm text-ink-secondary">{a.confidence_reason}</p>
        {a.data_gaps.length ? (
          <div className="mt-2">
            <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">Data not available</p>
            <ul className="list-disc pl-5 text-sm text-ink-secondary">{a.data_gaps.map((gap) => <li key={gap}>{gap}</li>)}</ul>
          </div>
        ) : null}
        {a.verification?.items_dropped_unverified ? (
          <p className="mt-2 text-xs text-muted-foreground">
            {a.verification.items_dropped_unverified} AI finding(s) were removed because their supporting metrics could not be verified.
          </p>
        ) : null}
      </AISection>

      <p className="rounded-lg border border-white/[0.06] bg-navy-900/40 p-3 text-xs leading-relaxed text-muted-foreground">{a.disclaimer}</p>
    </div>
  );
}

/** Inline AI analysis panel for the backtest report (no separate page). */
export function AIAnalysisPanel({ controller, currencySymbol, confirmingRegenerate, onConfirmingRegenerateChange, onGenerate, onUpgrade, onClose }: Props) {
  const { phase, record, state, requestError, blocker, loadError } = controller;
  const hasAnalysis = Boolean(record?.analysis);
  const busy = phase === "generating" || phase === "in_progress";
  const feature = state?.feature;
  const needsUpgrade = blocker?.kind === "upgrade";
  // Plan does not include the feature: regeneration goes to the upgrade modal, never to the API.
  const requestRegenerate = () => (needsUpgrade ? onUpgrade() : onConfirmingRegenerateChange(true));

  return (
    <Card id="backtest-ai-analysis" className="scroll-mt-24 rounded-xl border border-brand-lavender/30 bg-gradient-to-br from-brand-purple/[0.12] via-card/40 to-navy-900/60 shadow-xl shadow-brand-purple/10 backdrop-blur-xl">
      <CardHeader className="gap-3 pb-3">
        <div className="flex items-start justify-between gap-3">
          <div className="flex min-w-0 items-start gap-3">
            <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-brand-purple to-brand-highlight shadow-lg shadow-brand-purple/30">
              <Sparkles className="h-5 w-5 text-white" />
            </span>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-lg font-semibold text-foreground">AI Analysis</h2>
                {record?.cached ? <Badge variant="secondary">Saved</Badge> : null}
                {record?.is_current === false ? <Badge variant="warning">Outdated</Badge> : null}
              </div>
              {record?.analysis ? <MetaLine record={record} /> : (
                <p className="text-xs text-muted-foreground">Evidence-based review of this backtest&apos;s saved metrics and trades.</p>
              )}
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {hasAnalysis && !confirmingRegenerate ? (
              <Button size="sm" variant="outline" disabled={busy} onClick={requestRegenerate} className="hidden rounded-lg sm:inline-flex">
                <RefreshCw className="mr-2 h-4 w-4" />Regenerate
              </Button>
            ) : null}
            <Button size="icon" variant="ghost" onClick={onClose} aria-label="Close AI analysis" className="rounded-lg">
              <X className="h-4 w-4" />
            </Button>
          </div>
        </div>
        {hasAnalysis && !confirmingRegenerate ? (
          <Button size="sm" variant="outline" disabled={busy} onClick={requestRegenerate} className="w-full rounded-lg sm:hidden">
            <RefreshCw className="mr-2 h-4 w-4" />Regenerate
          </Button>
        ) : null}
        {feature && feature.enabled ? <QuotaMeter feature={feature} onUpgrade={onUpgrade} /> : null}
      </CardHeader>

      <CardContent className="space-y-4">
        {phase === "loading" ? (
          <div className="space-y-2" aria-busy="true">
            {[0, 1, 2].map((i) => <div key={i} className="h-16 animate-pulse rounded-xl bg-white/[0.04]" />)}
          </div>
        ) : null}

        {phase === "load_error" ? (
          <AINotice tone="rose" notice={{ title: "Couldn't load AI analysis", message: loadError || "Please retry." }} onRetry={() => void controller.refresh()} />
        ) : null}

        {confirmingRegenerate && hasAnalysis && !busy ? (
          <RegenerateConfirm
            controller={controller}
            onCancel={() => onConfirmingRegenerateChange(false)}
            onConfirm={() => {
              onConfirmingRegenerateChange(false);
              onGenerate({ regenerate: true });
            }}
          />
        ) : null}

        {requestError && !busy ? (
          <AINotice
            tone={requestError.kind === "in_progress" ? "sky" : "rose"}
            notice={requestError}
            onRetry={requestError.retryable ? () => onGenerate({ regenerate: hasAnalysis }) : undefined}
          />
        ) : null}

        {busy ? <GeneratingState tradeCount={state?.eligibility.sample_size.trade_count} /> : null}

        {!busy && hasAnalysis && record?.is_current === false ? (
          <AINotice tone="sky" notice={{ title: "Backtest data changed", message: "This analysis was generated from earlier data. Regenerate to analyse the current results." }} />
        ) : null}

        {!busy && hasAnalysis && record ? <AnalysisBody record={record} currencySymbol={currencySymbol} /> : null}

        {!busy && !hasAnalysis && (phase === "idle") ? (
          blocker ? (
            needsUpgrade ? (
              <div className="flex flex-col items-start gap-3 rounded-xl border border-brand-lavender/30 bg-brand-violet/[0.08] p-4 sm:flex-row sm:items-center sm:justify-between">
                <div className="text-sm text-ink-secondary">
                  <p className="font-semibold text-foreground">{blocker.title}</p>
                  <p>{blocker.message}</p>
                </div>
                <Button onClick={onUpgrade} className="shrink-0 rounded-xl bg-primary text-primary-foreground hover:bg-primary/90">
                  <Sparkles className="mr-2 h-4 w-4" />See plans
                </Button>
              </div>
            ) : (
              <AINotice notice={blocker} />
            )
          ) : !requestError ? (
            <div className="flex flex-col items-start gap-3 rounded-xl border border-brand-lavender/20 bg-brand-violet/[0.06] p-4 sm:flex-row sm:items-center sm:justify-between">
              <div className="text-sm text-ink-secondary">
                <p className="font-semibold text-foreground">Get an evidence-based review of this backtest</p>
                <p>Strengths, weaknesses, worst patterns and ranked experiments — each backed by your metrics.</p>
                {state?.eligibility.sample_size.warnings.length ? (
                  <p className="mt-1 text-amber-200">{state.eligibility.sample_size.warnings[0]}</p>
                ) : null}
              </div>
              <Button onClick={() => onGenerate()} className="shrink-0 rounded-xl bg-primary text-primary-foreground hover:bg-primary/90">
                <Sparkles className="mr-2 h-4 w-4" />Analyze with AI
              </Button>
            </div>
          ) : null
        ) : null}
      </CardContent>
    </Card>
  );
}

"use client";

import { AlertTriangle, CheckCircle2, Clock3, Globe2, Loader2, Lock, MinusCircle, ShieldCheck, XCircle } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { formatDateTimeIST } from "@/lib/timezone";
import { cn } from "@/lib/utils";
import type { StrategyVerificationRun, UserStrategyLifecycle, VerificationCheck } from "@/types/strategy-authoring";

const LIFECYCLE_META: Record<UserStrategyLifecycle, { label: string; className: string }> = {
  DRAFT: { label: "Draft · not verified", className: "border-slate-500/30 bg-slate-500/10 text-slate-200" },
  VERIFICATION_PENDING: { label: "Verification queued", className: "border-sky-500/30 bg-sky-500/10 text-sky-200" },
  VERIFICATION_RUNNING: { label: "Verifying…", className: "border-sky-500/30 bg-sky-500/10 text-sky-200" },
  VERIFICATION_FAILED: { label: "Verification failed", className: "border-rose-500/30 bg-rose-500/10 text-rose-200" },
  BACKTEST_READY: { label: "Backtest ready", className: "border-emerald-500/30 bg-emerald-500/10 text-emerald-200" },
  ARCHIVED: { label: "Archived", className: "border-border/60 bg-card/40 text-muted-foreground" },
};

export const VERIFICATION_IN_PROGRESS: ReadonlySet<string> = new Set(["VERIFICATION_PENDING", "VERIFICATION_RUNNING"]);

export function LifecycleBadge({ status }: { status: string }) {
  const meta = LIFECYCLE_META[status as UserStrategyLifecycle] ?? { label: status, className: "border-border/60 bg-card/40 text-muted-foreground" };
  return (
    <Badge className={meta.className}>
      {VERIFICATION_IN_PROGRESS.has(status) ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}
      {status === "BACKTEST_READY" ? <ShieldCheck className="mr-1 h-3 w-3" /> : null}
      {meta.label}
    </Badge>
  );
}

export function VisibilityBadge({ visibility }: { visibility: string }) {
  return visibility === "PUBLIC" ? (
    <Badge className="border-violet-500/30 bg-violet-500/10 text-violet-200">
      <Globe2 className="mr-1 h-3 w-3" /> Public
    </Badge>
  ) : (
    <Badge className="border-border/60 bg-card/40 text-muted-foreground">
      <Lock className="mr-1 h-3 w-3" /> Private
    </Badge>
  );
}

const CHECK_ICON: Record<VerificationCheck["status"], { icon: typeof CheckCircle2; className: string }> = {
  pass: { icon: CheckCircle2, className: "text-emerald-300" },
  fail: { icon: XCircle, className: "text-rose-300" },
  warn: { icon: AlertTriangle, className: "text-amber-300" },
  skip: { icon: MinusCircle, className: "text-muted-foreground" },
};

const RUN_TITLE: Record<string, string> = {
  QUEUED: "Waiting for the verification worker",
  RUNNING: "Running in the isolated sandbox",
  PASSED: "Backtest compatibility verified",
  FAILED: "Verification failed",
  ERROR: "Verification could not complete",
};

/** Result of one verification run: checks, errors and warnings exactly as the server reported them. */
export function VerificationReport({ run, className }: { run: StrategyVerificationRun; className?: string }) {
  const active = run.status === "QUEUED" || run.status === "RUNNING";
  const tone =
    run.status === "PASSED"
      ? "border-emerald-500/30 bg-emerald-500/5"
      : active
        ? "border-sky-500/30 bg-sky-500/5"
        : "border-rose-500/30 bg-rose-500/5";

  return (
    <div className={cn("space-y-3 rounded-xl border p-4", tone, className)}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="flex items-center gap-2 text-sm font-semibold text-foreground">
          {active ? <Loader2 className="h-4 w-4 animate-spin text-sky-300" /> : run.status === "PASSED" ? <ShieldCheck className="h-4 w-4 text-emerald-300" /> : <XCircle className="h-4 w-4 text-rose-300" />}
          {RUN_TITLE[run.status] ?? run.status}
        </p>
        <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
          {!run.isCurrent && !active ? (
            <Badge className="border-amber-500/30 bg-amber-500/10 text-amber-200">
              <Clock3 className="mr-1 h-3 w-3" /> Older version — edited since
            </Badge>
          ) : null}
          <span>{run.contractVersion}</span>
          {run.completedAt ? <span>· {formatDateTimeIST(run.completedAt)}</span> : null}
        </div>
      </div>

      {run.errors.length ? (
        <ul className="space-y-1 rounded-lg border border-rose-500/20 bg-rose-500/10 p-3 text-xs leading-5 text-rose-100">
          {run.errors.map((error, index) => (
            <li key={index} className="whitespace-pre-wrap break-words">• {error}</li>
          ))}
        </ul>
      ) : null}
      {run.warnings.length ? (
        <ul className="space-y-1 rounded-lg border border-amber-500/20 bg-amber-500/10 p-3 text-xs leading-5 text-amber-100">
          {run.warnings.map((warning, index) => (
            <li key={index} className="whitespace-pre-wrap break-words">⚠ {warning}</li>
          ))}
        </ul>
      ) : null}

      {run.checks.length ? (
        <ul className="grid grid-cols-1 gap-1.5 md:grid-cols-2">
          {run.checks.map((check) => {
            const meta = CHECK_ICON[check.status] ?? CHECK_ICON.skip;
            const Icon = meta.icon;
            return (
              <li key={check.id} className="flex items-start gap-2 rounded-lg border border-border/40 bg-card/20 px-3 py-2">
                <Icon className={cn("mt-0.5 h-3.5 w-3.5 shrink-0", meta.className)} />
                <div className="min-w-0">
                  <p className="text-xs font-medium text-foreground">{check.label}</p>
                  {check.detail ? <p className="break-words text-[11px] leading-4 text-muted-foreground">{check.detail}</p> : null}
                </div>
              </li>
            );
          })}
        </ul>
      ) : null}

      {run.status === "PASSED" ? (
        <p className="text-[11px] leading-4 text-muted-foreground">
          Verified for backtesting only. This is not approval for live trading, brokers or deployment.
        </p>
      ) : null}
    </div>
  );
}

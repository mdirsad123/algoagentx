"use client";

import { useMemo } from "react";
import { AlertTriangle, CheckCircle2, Info, XCircle } from "lucide-react";

import { runSourcePreChecks, summarizeChecks, type CheckLevel } from "@/lib/strategy-authoring/python-source";

const ICON: Record<CheckLevel, typeof CheckCircle2> = { pass: CheckCircle2, warn: AlertTriangle, fail: XCircle };
const COLOR: Record<CheckLevel, string> = {
  pass: "text-emerald-300",
  warn: "text-amber-300",
  fail: "text-rose-300",
};

/** Displays local, best-effort contract checks. Never presented as verification. */
export function SourcePreChecks({ source }: { source: string }) {
  const checks = useMemo(() => runSourcePreChecks(source), [source]);
  const overall = summarizeChecks(checks);

  return (
    <div className="rounded-xl border border-border/50 bg-card/20 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold text-foreground">Contract pre-checks</h4>
        <span className={`text-xs font-medium ${COLOR[overall]}`}>
          {overall === "pass" ? "No issues found locally" : overall === "warn" ? "Review warnings" : "Fix before submitting"}
        </span>
      </div>
      <ul className="mt-3 space-y-2">
        {checks.map((check) => {
          const Icon = ICON[check.level];
          return (
            <li key={check.id} className="flex items-start gap-2 text-sm">
              <Icon className={`mt-0.5 h-4 w-4 shrink-0 ${COLOR[check.level]}`} />
              <div className="min-w-0">
                <p className="text-foreground">{check.label}</p>
                {check.detail ? <p className="break-words text-xs text-muted-foreground">{check.detail}</p> : null}
              </div>
            </li>
          );
        })}
      </ul>
      <p className="mt-3 flex items-start gap-2 text-[11px] leading-5 text-muted-foreground">
        <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
        These checks run in your browser and only approximate the server sandbox. They are not a verification or backtest result.
      </p>
    </div>
  );
}

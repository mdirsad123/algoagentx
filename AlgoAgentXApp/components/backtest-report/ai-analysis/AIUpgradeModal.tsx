"use client";

import Link from "next/link";
import { Check, Lock, Sparkles } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import type { BacktestAIAnalysisState } from "@/lib/api/backtests";
import { cn } from "@/lib/utils";

import { accessMessage } from "./ai-analysis-utils";

const planName = (code: string) => code.charAt(0) + code.slice(1).toLowerCase();

/**
 * Shown instead of calling the generation endpoint when the server says the user's plan does not
 * include AI analysis (FREE, expired, cancelled). Allowances come from Admin Pricing Master.
 */
export function AIUpgradeModal({ open, onOpenChange, state }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  state: BacktestAIAnalysisState | null;
}) {
  const feature = state?.feature;
  const { title, message } = accessMessage(feature?.reason, feature?.current_plan);
  const paid = (state?.plans || []).filter((plan) => plan.access && plan.limit > 0);
  const recommended = feature?.recommended_upgrade?.plan_code;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] max-w-lg overflow-y-auto rounded-2xl border border-brand-lavender/30 bg-navy-900/95 text-foreground shadow-2xl shadow-brand-purple/20 backdrop-blur-xl">
        <DialogHeader className="space-y-3 text-left">
          <span className="flex h-11 w-11 items-center justify-center rounded-xl bg-gradient-to-br from-brand-purple to-brand-highlight shadow-lg shadow-brand-purple/30">
            <Sparkles className="h-6 w-6 text-white" />
          </span>
          <DialogTitle className="text-xl">Unlock AI Backtest Analysis</DialogTitle>
          <DialogDescription className="text-sm text-ink-secondary">
            <span className="font-medium text-foreground">{title}.</span> {message}
          </DialogDescription>
        </DialogHeader>

        <ul className="space-y-1.5 text-sm text-ink-secondary">
          {[
            "Strengths, weaknesses and worst performance patterns",
            "Ranked improvement experiments with a validation plan",
            "Every finding backed by your verified backtest metrics",
          ].map((item) => (
            <li key={item} className="flex items-start gap-2"><Check className="mt-0.5 h-4 w-4 shrink-0 text-emerald-300" />{item}</li>
          ))}
        </ul>

        {paid.length ? (
          <div>
            <p className="mb-2 text-xs font-medium uppercase tracking-wide text-muted-foreground">Monthly AI analyses by plan</p>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              {paid.map((plan) => (
                <div
                  key={plan.plan_code}
                  className={cn(
                    "rounded-xl border p-3 text-center",
                    plan.plan_code === recommended ? "border-brand-lavender/60 bg-brand-violet/15" : "border-white/10 bg-navy-800/60",
                  )}
                >
                  <p className="text-xs font-semibold text-foreground">{planName(plan.plan_code)}</p>
                  <p className="mt-1 text-2xl font-bold tabular-nums text-violet-200">{plan.limit}</p>
                  <p className="text-[10px] text-muted-foreground">per month</p>
                  {plan.plan_code === recommended ? <Badge className="mt-1">Recommended</Badge> : null}
                </div>
              ))}
            </div>
            <p className="mt-2 text-xs text-muted-foreground">Allowances reset every UTC calendar month. Annual plans receive the monthly allowance each month.</p>
          </div>
        ) : null}

        <p className="flex items-start gap-2 rounded-lg border border-white/[0.06] bg-navy-800/50 p-3 text-xs text-muted-foreground">
          <Lock className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          Your report metrics, trades, charts, calendar and exports remain fully available on every plan.
        </p>

        <DialogFooter className="gap-2 sm:gap-2">
          <Button variant="outline" onClick={() => onOpenChange(false)} className="rounded-xl">Not now</Button>
          <Button asChild className="rounded-xl bg-primary text-primary-foreground hover:bg-primary/90">
            <Link href="/pricing">View Plans</Link>
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

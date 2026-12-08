"use client";

import { Check, Minus } from "lucide-react";

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import type { AdminPricingPlan } from "@/lib/api/admin";

type Row = { label: string; hint?: string; render: (plan: AdminPricingPlan) => React.ReactNode };

const yes = (on: boolean | null | undefined) =>
  on ? <Check className="mx-auto h-4 w-4 text-emerald-300" aria-label="Included" /> : <Minus className="mx-auto h-4 w-4 text-muted-foreground" aria-label="Not included" />;

const count = (on: boolean | null | undefined, value: number | null | undefined, unit: string) =>
  on ? <span className="tabular-nums text-foreground">{value ?? "—"}<span className="text-muted-foreground"> {unit}</span></span> : <span className="text-muted-foreground">0</span>;

const ROWS: Row[] = [
  { label: "AI Backtest Analysis", hint: "Report AI analysis", render: (p) => yes(p.backtest_ai_analysis_access) },
  { label: "Monthly AI Analysis Limit", hint: "UTC calendar month; annual plans get it every month", render: (p) => count(p.backtest_ai_analysis_access, p.monthly_backtest_ai_analyses, "/ month") },
  { label: "Support AI", render: (p) => yes(p.support_ai_access) },
  { label: "Support AI messages", render: (p) => count(p.support_ai_access, p.support_ai_daily_messages, "/ day") },
  { label: "AI Screener", hint: "Independent of AI analysis", render: (p) => yes(p.ai_screener_access) },
  { label: "AI Screener runs", render: (p) => count(p.ai_screener_access, p.daily_ai_screener_runs, "/ day") },
];

/** Read-only comparison of every plan's AI entitlements (values as resolved by the backend). */
export function AIFeatureComparison({ plans }: { plans: AdminPricingPlan[] }) {
  if (!plans.length) return null;
  return (
    <Card className="rounded-xl border border-border/50 bg-card/30 shadow-xl backdrop-blur-xl">
      <CardHeader>
        <CardTitle className="text-foreground">AI Feature Comparison</CardTitle>
        <CardDescription>
          Effective AI access and limits for every plan. Edit them in the plan rows below; the backend enforces these values.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <div className="admin-table-scroll overflow-x-auto rounded-xl border border-border/50 bg-card/20">
          <Table className="min-w-[720px]">
            <TableHeader>
              <TableRow className="border-border/60 hover:bg-transparent">
                <TableHead className="min-w-[200px]">Feature</TableHead>
                {plans.map((plan) => (
                  <TableHead key={plan.id} className="text-center">
                    <div className="font-semibold text-foreground">{plan.code}</div>
                    <div className="text-[10px] font-normal uppercase tracking-wide text-muted-foreground">
                      {plan.billing_period}{plan.is_active ? "" : " · inactive"}
                    </div>
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {ROWS.map((row) => (
                <TableRow key={row.label} className="border-border/40">
                  <TableCell>
                    <div className="text-sm text-foreground">{row.label}</div>
                    {row.hint ? <div className="text-[11px] text-muted-foreground">{row.hint}</div> : null}
                  </TableCell>
                  {plans.map((plan) => (
                    <TableCell key={plan.id} className="text-center text-sm">{row.render(plan)}</TableCell>
                  ))}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      </CardContent>
    </Card>
  );
}

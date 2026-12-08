"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { Play, ShieldCheck } from "lucide-react";

import FundedBacktestHistoryWorkspace from "@/components/backtest-history/FundedBacktestHistoryWorkspace";
import StandardBacktestHistoryWorkspace from "@/components/backtest-history/StandardBacktestHistoryWorkspace";
import { Button } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/PageHeader";

type HistoryType = "standard" | "funded";

const tabs: Array<{ value: HistoryType; label: string; icon: typeof Play }> = [
  { value: "standard", label: "Standard", icon: Play },
  { value: "funded", label: "Funded", icon: ShieldCheck },
];

export default function BacktestHistoryPage() {
  const router = useRouter();
  const searchParams = useSearchParams();
  // Standard is the default; any other/legacy value (e.g. the removed "all") falls back to it.
  const selectedType: HistoryType = searchParams.get("type") === "funded" ? "funded" : "standard";

  const newRunTarget = selectedType === "funded" ? "/backtest?type=funded" : "/backtest?type=standard";
  const actionLabel = selectedType === "funded" ? "Run Funded Backtest" : "New Backtest";

  return (
    <div className="space-y-4">
      <PageHeader
        title="Backtest History"
        subtitle="Standard and Funded simulations are tracked separately. Open any run to see its full report and daily PnL calendar."
        actions={
          <Button
            onClick={() => router.push(newRunTarget)}
            className="rounded-xl bg-primary text-primary-foreground hover:bg-primary/90"
          >
            {selectedType === "funded" ? <ShieldCheck className="mr-2 h-4 w-4" /> : <Play className="mr-2 h-4 w-4" />}
            {actionLabel}
          </Button>
        }
      />

      <div
        className="inline-flex gap-1 rounded-xl border border-white/10 bg-white/[0.035] p-1"
        role="tablist"
        aria-label="Backtest history type"
      >
        {tabs.map((tab) => {
          const active = selectedType === tab.value;
          const Icon = tab.icon;
          return (
            <button
              key={tab.value}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => router.push(`/backtest-history?type=${tab.value}`)}
              className={[
                "inline-flex min-w-[120px] items-center justify-center gap-2 rounded-lg border px-4 py-2 text-sm font-semibold transition",
                active
                  ? "border-emerald-300/50 bg-emerald-300/10 text-emerald-100 shadow-sm"
                  : "border-transparent text-muted-foreground hover:bg-white/5 hover:text-foreground",
              ].join(" ")}
            >
              <Icon className="h-4 w-4" />
              {tab.label}
            </button>
          );
        })}
      </div>

      {selectedType === "funded" ? <FundedBacktestHistoryWorkspace /> : <StandardBacktestHistoryWorkspace />}
    </div>
  );
}

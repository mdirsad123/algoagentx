"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { PlayCircle, ShieldCheck } from "lucide-react";

import StandardBacktestWorkspace from "@/components/backtest-workspace/StandardBacktestWorkspace";
import FundedBacktestWorkspace from "@/components/backtest-workspace/FundedBacktestWorkspace";

const options = [
  { value: "standard" as const, label: "Standard", hint: "Strategy backtest with normal capital", icon: PlayCircle },
  { value: "funded" as const, label: "Funded / Prop", hint: "Prop-firm rules, phases and drawdown", icon: ShieldCheck },
];

export default function BacktestPage() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const selectedType = searchParams.get("type") === "funded" ? "funded" : "standard";

  const selectType = (next: "standard" | "funded") => {
    if (next === selectedType) return;
    // Each workspace starts with its own isolated form state; switching remounts it.
    router.push(`/backtest?type=${next}`);
  };

  return (
    <div className="mx-auto w-full min-w-0 max-w-[1600px] space-y-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-xl font-bold sm:text-2xl">Backtest Studio</h1>
          <p className="mt-0.5 text-xs text-muted-foreground sm:text-sm">
            {selectedType === "funded"
              ? "Test a strategy against funded-account rules, drawdown limits and challenge phases."
              : "Configure a strategy, preview the data and credit cost, then run in the background."}
          </p>
        </div>
        <div
          role="tablist"
          aria-label="Backtest type"
          className="inline-flex w-full shrink-0 rounded-xl border border-white/10 bg-black/20 p-1 sm:w-auto"
        >
          {options.map((option) => {
            const selected = selectedType === option.value;
            const Icon = option.icon;
            return (
              <button
                key={option.value}
                type="button"
                role="tab"
                aria-selected={selected}
                title={option.hint}
                onClick={() => selectType(option.value)}
                className={[
                  "flex flex-1 items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-medium transition-colors sm:flex-none",
                  selected
                    ? "bg-gradient-to-r from-brand-purple to-brand-violet text-white shadow"
                    : "text-muted-foreground hover:bg-white/[0.06] hover:text-foreground",
                ].join(" ")}
              >
                <Icon className="h-4 w-4" />
                {option.label}
              </button>
            );
          })}
        </div>
      </div>

      {selectedType === "funded" ? <FundedBacktestWorkspace /> : <StandardBacktestWorkspace />}
    </div>
  );
}

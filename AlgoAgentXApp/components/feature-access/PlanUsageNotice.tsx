"use client";

import { useEffect, useState } from "react";
import Link from "next/link";

import { apiGet } from "@/lib/axios";

type PlanUsage = { plan_code: string; limit: number; used: number; remaining: number };

/**
 * Shows "used of limit" for a plan-limited resource (broker connections, active alerts).
 * Display only: the backend enforces the limit and keeps existing items after a downgrade.
 */
export function PlanUsageNotice({ endpoint, noun }: { endpoint: string; noun: string }) {
  const [usage, setUsage] = useState<PlanUsage | null>(null);

  useEffect(() => {
    let cancelled = false;
    apiGet<PlanUsage>(endpoint)
      .then((data) => {
        if (!cancelled) setUsage(data);
      })
      .catch(() => {
        if (!cancelled) setUsage(null);
      });
    return () => {
      cancelled = true;
    };
  }, [endpoint]);

  if (!usage) return null;
  const full = usage.used >= usage.limit;
  return (
    <div
      className={`rounded-xl border px-4 py-2.5 text-sm ${
        full ? "border-amber-400/30 bg-amber-400/10 text-amber-100" : "border-white/10 bg-white/5 text-purple-100/80"
      }`}
    >
      {usage.used} of {usage.limit} {noun} used on your {usage.plan_code} plan.
      {usage.used > usage.limit
        ? " You are above your plan limit: existing items are kept, but new ones are blocked."
        : full
          ? " Limit reached."
          : ` ${usage.remaining} remaining.`}
      {full ? (
        <Link href="/pricing" className="ml-1 font-semibold underline">
          View plans
        </Link>
      ) : null}
    </div>
  );
}

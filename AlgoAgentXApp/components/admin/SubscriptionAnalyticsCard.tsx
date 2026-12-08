"use client";

import { useEffect, useState } from "react";

import { apiGet } from "@/lib/axios";

type SubscriptionAnalytics = {
  window_days: number;
  currency: string;
  users: { total: number; free: number; paid: number; active_by_plan: Record<string, number> };
  revenue: { mrr_inr: number; yearly_subscription_revenue_365d_inr: number };
  movement: { new_paid: number; renewals: number; upgrades: number; downgrades: number };
  lifecycle: Record<string, number>;
  conversion: { ever_paid_users: number; free_to_paid_pct: number };
  credits: { purchased_orders: number; purchased_credits: number; consumed_credits: number };
};

const inr = (value: number) => `₹${Number(value || 0).toLocaleString("en-IN", { maximumFractionDigits: 0 })}`;

/**
 * Aggregate subscription analytics from verified payment records (no personal data).
 * MRR comes from each active subscription's own paid amount net of refunds, not users x price.
 */
export function SubscriptionAnalyticsCard() {
  const [days, setDays] = useState(30);
  const [data, setData] = useState<SubscriptionAnalytics | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setError(null);
    apiGet<SubscriptionAnalytics>("/api/v1/admin/billing/subscription-analytics", { params: { days } })
      .then((res) => {
        if (!cancelled) setData(res);
      })
      .catch(() => {
        if (!cancelled) setError("Subscription analytics are unavailable.");
      });
    return () => {
      cancelled = true;
    };
  }, [days]);

  const tile = (label: string, value: string | number, hint?: string) => (
    <div className="rounded-xl border border-border/50 bg-card/20 p-3">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="text-xl font-semibold text-foreground">{value}</div>
      {hint ? <div className="text-[11px] text-muted-foreground">{hint}</div> : null}
    </div>
  );

  return (
    <section className="space-y-3 rounded-xl border border-border/50 bg-card/30 p-4 shadow-xl backdrop-blur-xl">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-lg font-semibold text-foreground">Subscription Analytics</h2>
          <p className="text-xs text-muted-foreground">From verified payments only, net of processed refunds. Aggregates, no personal data.</p>
        </div>
        <select
          value={days}
          onChange={(e) => setDays(Number(e.target.value))}
          className="rounded-lg border border-border/50 bg-card/20 px-2 py-1 text-sm text-foreground"
          aria-label="Window"
        >
          {[7, 30, 90, 365].map((d) => (
            <option key={d} value={d}>
              Last {d} days
            </option>
          ))}
        </select>
      </div>

      {error ? <p className="text-sm text-rose-300">{error}</p> : null}
      {!data ? (
        !error ? <p className="text-sm text-muted-foreground">Loading…</p> : null
      ) : (
        <>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            {tile("MRR", inr(data.revenue.mrr_inr), "Yearly plans counted ÷ 12")}
            {tile("Yearly revenue (365d)", inr(data.revenue.yearly_subscription_revenue_365d_inr))}
            {tile("Paid / Free users", `${data.users.paid} / ${data.users.free}`)}
            {tile("Free → paid", `${data.conversion.free_to_paid_pct}%`, `${data.conversion.ever_paid_users} ever paid`)}
          </div>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-5">
            {Object.entries(data.users.active_by_plan).map(([plan, count]) => tile(`Active ${plan}`, count))}
          </div>
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            {tile("New paid", data.movement.new_paid)}
            {tile("Renewals", data.movement.renewals)}
            {tile("Upgrades", data.movement.upgrades)}
            {tile("Downgrades", data.movement.downgrades)}
            {tile("Expired", data.lifecycle.expired ?? 0)}
            {tile("Cancelled", data.lifecycle.cancelled ?? 0)}
            {tile("Cancel at period end", data.lifecycle.cancel_at_period_end ?? 0)}
            {tile("Expiring in 7 days", data.lifecycle.expiring_7d ?? 0)}
          </div>
          <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
            {tile("Credit purchases", data.credits.purchased_orders)}
            {tile("Credits purchased", data.credits.purchased_credits.toLocaleString())}
            {tile("Credits consumed (net)", Math.round(data.credits.consumed_credits).toLocaleString())}
          </div>
        </>
      )}
    </section>
  );
}

import { apiGet } from "@/lib/axios";
import type { SubscriptionPlan, SubscriptionPlansGrouped } from "@/lib/api/subscriptions";

/** Public aggregate metrics. `null` means unavailable: hide it, never render it as zero. */
export interface LandingStats {
  total_users: number | null;
  completed_backtests: number | null;
  library_strategies: number | null;
  instruments: Array<{ symbol: string; name?: string | null; asset_class?: string | null }>;
  timeframes: Array<{ code: string; label?: string | null }>;
}

const upper = (value?: string | null) => String(value || "").trim().toUpperCase();

const normalizePlan = (plan: SubscriptionPlan): SubscriptionPlan => {
  const code = upper(plan?.code);
  const billingPeriod = upper(plan?.billing_period);
  return { ...plan, code, billing_period: billingPeriod, plan_key: plan?.plan_key || `${code}::${billingPeriod}` };
};

const toCount = (value: unknown): number | null => {
  if (value === null || value === undefined) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
};

export const landingApi = {
  getStats: async (): Promise<LandingStats> => {
    const data = await apiGet<Partial<LandingStats>>("/api/v1/public/landing-stats", { auth: false } as any);
    return {
      total_users: toCount(data?.total_users),
      completed_backtests: toCount(data?.completed_backtests),
      library_strategies: toCount(data?.library_strategies),
      instruments: Array.isArray(data?.instruments) ? data!.instruments : [],
      timeframes: Array.isArray(data?.timeframes) ? data!.timeframes : [],
    };
  },

  /** Same public endpoint used by subscriptionsApi.getPlans, without auth handling. */
  getPlans: async (): Promise<SubscriptionPlansGrouped> => {
    const grouped = await apiGet<SubscriptionPlansGrouped>("/api/v1/subscriptions/plans", { auth: false } as any);
    return {
      free: Array.isArray(grouped?.free) ? grouped.free.map(normalizePlan) : [],
      monthly: Array.isArray(grouped?.monthly) ? grouped.monthly.map(normalizePlan) : [],
      yearly: Array.isArray(grouped?.yearly) ? grouped.yearly.map(normalizePlan) : [],
    };
  },
};

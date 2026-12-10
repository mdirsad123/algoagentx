/**
 * Display-only funded target metrics. Backend target-reached/qualification logic is unchanged;
 * this only fixes how progress is presented. Example: initial 5,000, target 5,400, equity 4,811.82
 * => progress 0%, account return -3.76%, profit required 588.18 (not "-47% progress").
 */
export interface TargetMetrics {
  progressPct: number | null;      // 0..100, 0 while at/below the initial size, capped at 100
  accountReturnPct: number | null; // (measured - initial) / initial * 100, may be negative
  profitRequired: number | null;   // target - measured, never negative
  reached: boolean;
}

const n = (v: unknown): number | null => {
  if (v === null || v === undefined || v === "") return null;
  const x = Number(v);
  return Number.isFinite(x) ? x : null;
};

export function targetMetrics(initialSize: unknown, targetValue: unknown, measured: unknown): TargetMetrics {
  const initial = n(initialSize), target = n(targetValue), value = n(measured);
  if (initial === null || initial <= 0 || value === null) return { progressPct: null, accountReturnPct: null, profitRequired: null, reached: false };
  const accountReturnPct = ((value - initial) / initial) * 100;
  if (target === null || target <= initial) return { progressPct: null, accountReturnPct, profitRequired: null, reached: false };
  const progressPct = value <= initial ? 0 : Math.min(100, ((value - initial) / (target - initial)) * 100);
  return { progressPct, accountReturnPct, profitRequired: Math.max(0, target - value), reached: value >= target };
}

/** Value measured by the saved target metric: BALANCE uses balance, EQUITY uses equity. */
export function measuredForMetric(metric: unknown, balance: unknown, equity: unknown): unknown {
  return String(metric || "").toUpperCase() === "BALANCE" ? balance : equity;
}

export const fmtPct = (v: number | null, digits = 1) => (v === null ? "—" : `${v.toFixed(digits)}%`);
export const fmtSignedPct = (v: number | null, digits = 2) => (v === null ? "—" : `${v > 0 ? "+" : ""}${v.toFixed(digits)}%`);

/** Metrics for an account-level funded lifecycle view, using its saved target metric. */
export function accountTargetMetrics(account: { initial_account_size?: string | null; verified?: { balance?: string | null; equity?: string | null } | null;
  target?: { required?: boolean; evaluable?: boolean; metric?: string | null; value?: string | null } | null } | null | undefined): TargetMetrics & { metric: string | null } {
  const t = account?.target;
  const metric = t?.metric ? String(t.metric).toUpperCase() : null;
  const measured = measuredForMetric(metric, account?.verified?.balance, account?.verified?.equity);
  return { ...targetMetrics(account?.initial_account_size, t?.evaluable ? t.value : null, measured), metric };
}

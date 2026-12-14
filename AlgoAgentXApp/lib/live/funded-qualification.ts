import type { FundedLiveStatus } from "@/types/live-trading";

export const NEEDS_ATTENTION = "NEEDS ATTENTION";

function daysUnverified(funded?: FundedLiveStatus | null): boolean {
  const q = funded?.account?.qualification;
  return !q || q.status === "UNVERIFIED" || q.history_verified === false;
}

/** Required days are a rule of the frozen profile/phase, so they never depend on broker history. */
export function requiredDaysOf(funded?: FundedLiveStatus | null): number | null {
  const q = funded?.account?.qualification;
  const raw = q?.required_days ?? q?.minimum_trading_days ?? funded?.phase?.minimum_trading_days;
  if (raw === null || raw === undefined || raw === "") return null;
  return Number.isFinite(Number(raw)) ? Number(raw) : null;
}

/** Unique funded dates with closed broker trades. */
export function tradingDaysLabel(funded?: FundedLiveStatus | null): string {
  if (daysUnverified(funded)) return "UNVERIFIED";
  return String(funded?.account?.qualification?.trading_days ?? funded?.guard?.trading_days ?? "—");
}

/** Progress against the profile requirement, or just the requirement while progress is unknown. */
export function qualifyingDaysLabel(funded?: FundedLiveStatus | null): string {
  const required = requiredDaysOf(funded);
  const done = daysUnverified(funded) ? null : funded?.account?.qualification?.qualifying_days ?? funded?.guard?.qualifying_days ?? null;
  if (required === null) return done === null ? "Not defined in profile" : String(done);
  return done === null ? `${required} required` : `${done} / ${required} required`;
}

export interface EngineStatus {
  label: string;
  attention: string[];
}

/** Engine execution is separate from entry authorization and qualification progress. */
export function engineStatusOf(status?: string | null, funded?: FundedLiveStatus | null): EngineStatus {
  const engine = String(status || "—").toUpperCase();
  const attention: string[] = [];
  if (funded && daysUnverified(funded)) {
    attention.push("Trading days are UNVERIFIED because broker closed-trade history is unavailable. Candles and signals continue; this does not block entries.");
  }
  const entries = funded?.entry_eligibility;
  if (entries && entries.allowed === false) {
    attention.push(`New entries are blocked: ${entries.reasons?.[0] || "the funded guard has not authorized them"}`);
  }
  return { label: engine === "RUNNING" && attention.length ? `RUNNING — ${NEEDS_ATTENTION}` : engine, attention };
}

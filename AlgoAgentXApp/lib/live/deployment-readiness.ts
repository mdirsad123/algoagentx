import type { BrokerAccount, DeploymentReadiness } from "@/types/live-trading";

export const READINESS_MAX_AGE_MS = 5 * 60_000;

export interface ReadinessRecord {
  key: string;
  result: DeploymentReadiness;
}

/** Display values from the server's verified, timestamped broker view.
 *  TradeLocker equity is projectedBalance; legacy last_test.equity is always empty for it,
 *  so equity is never taken from last_test (and never filled from balance). */
export function brokerFinancialsOf(broker?: BrokerAccount | null) {
  const fin: any = broker?.financial || null;
  const meta: any = broker?.metadata_json || {};
  const info: any = meta.last_test || meta.account_info || meta.selected_account || meta.mt5_selected_account || {};
  return {
    balance: fin?.balance ?? info.balance ?? null,
    equity: fin?.equity ?? null,
    currency: fin?.currency ?? info.currency ?? null,
    synced_at: (fin?.snapshot_at ?? info.synced_at ?? null) as string | null,
    stale: fin ? Boolean(fin.snapshot_stale) : true,
  };
}

/** Fields whose change can alter the server verdict. */
export function readinessKeyOf(form: Record<string, any>): string {
  return JSON.stringify({
    b: form.broker_account_id, m: form.mode, p: form.account_policy_type, s: form.strategy_id, i: form.instrument,
    fp: form.funded_profile_id, ph: form.funded_phase_number, am: form.funded_attach_mode, ij: form.funded_initialization_json,
    rm: form.funded_risk_mode, fr: form.funded_fixed_risk_pct, sb: form.funded_safety_buffer_pct, mr: form.funded_configured_max_risk_pct,
  });
}

export function isReadinessCurrent(readiness: ReadinessRecord | null, key: string, now = Date.now()): boolean {
  if (!readiness || readiness.key !== key) return false;
  const checked = new Date(readiness.result.checked_at).getTime();
  return Number.isFinite(checked) && now - checked >= 0 && now - checked <= READINESS_MAX_AGE_MS;
}

/** FUNDED create is allowed only on a current, server-confirmed READY verdict for exactly this form. */
export function fundedCreateAllowed(policy: string, readiness: ReadinessRecord | null, key: string, now = Date.now()): boolean {
  if (policy !== "FUNDED") return true;
  return isReadinessCurrent(readiness, key, now) && Boolean(readiness?.result.ready);
}

export type ReadinessState = "CHECKING" | "READY" | "NOT_CHECKED" | "OUTDATED" | "BLOCKED";

/** One compact status for the readiness badge. Only a current server READY verdict is READY. */
export function readinessStateOf(loading: boolean, readiness: ReadinessRecord | null, key: string, now = Date.now()): ReadinessState {
  if (loading) return "CHECKING";
  if (!readiness) return "NOT_CHECKED";
  if (!isReadinessCurrent(readiness, key, now)) return "OUTDATED";
  return readiness.result.ready ? "READY" : "BLOCKED";
}

/** First sentence of a server reason, trimmed for a one-line summary; the full text stays in the details. */
export function summarizeReason(reason: string | null | undefined, max = 110): string {
  const text = String(reason || "").replace(/\s+/g, " ").trim();
  if (!text) return "The server did not confirm readiness.";
  const first = text.split(/(?<=[.;])\s/)[0] || text;
  return first.length > max ? `${first.slice(0, max - 1).trimEnd()}…` : first;
}

/** The account is bound to a different funded profile/version/phase (releasable when flat and unused). */
export function isAssignmentConflict(reason: string | null | undefined): boolean {
  return /conflicting funded assignment/i.test(String(reason || ""));
}

function money(value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : null;
}

/** Compact guard numbers from the server verdict (shared account budget), omitting what the server did not supply. */
export function readinessGuardStats(result: DeploymentReadiness | null | undefined): Array<{ label: string; value: string }> {
  const g: any = result?.guard || null;
  if (!g) return [];
  const pct = Number(g.effective_risk_pct);
  const rows: Array<[string, string | null]> = [
    ["Daily room", money(g.remaining_daily_capacity)],
    ["Max DD room", money(g.remaining_max_capacity)],
    ["Effective risk", money(g.effective_risk_amount) && `${money(g.effective_risk_amount)}${Number.isFinite(pct) && pct > 0 ? ` (${(pct * 100).toFixed(2)}%)` : ""}`],
    ["Limiting rule", g.limiting_rule ? String(g.limiting_rule) : null],
  ];
  return rows.filter((r): r is [string, string] => Boolean(r[1])).map(([label, value]) => ({ label, value }));
}

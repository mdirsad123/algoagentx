// Copy Trading follower drafts (Settings). Pure helpers: percent inputs → server fractions, local
// completeness checks and account filtering. The server re-validates everything on check/save.
import type { FundedAccountProfile } from "@/lib/api/funded-backtests";
import type { BrokerAccount, FundedFollower, FundedFollowerRiskMode, FundedFollowerSpec } from "@/types/live-trading";

export interface FollowerDraft {
  key: string;
  /** The saved follower this row edits; absent for a new one. */
  saved?: FundedFollower;
  broker_account_id: string;
  funded_profile_id: string;
  funded_phase_number: number | null;
  /** DYNAMIC (default): the follower's own profile risk tiers on its own balance. FIXED: fixed_risk below. */
  risk_mode: FundedFollowerRiskMode;
  /** Percent strings as typed (e.g. "0.5" = 0.5%). fixed_risk is used only for FIXED. */
  fixed_risk: string;
  safety_buffer: string;
  max_risk: string;
}

let seq = 0;
export function newDraft(): FollowerDraft {
  seq += 1;
  return { key: `draft-${Date.now()}-${seq}`, broker_account_id: "", funded_profile_id: "", funded_phase_number: null,
    risk_mode: "DYNAMIC", fixed_risk: "0.5", safety_buffer: "5", max_risk: "" };
}

function percentText(fraction: string | number | null | undefined): string {
  if (fraction === null || fraction === undefined || fraction === "") return "";
  const n = Number(fraction) * 100;
  return Number.isFinite(n) ? String(Number(n.toFixed(6))) : "";
}

/** A saved follower as an editable row; saving it unchanged sends back exactly what is stored. */
export function draftFromFollower(f: FundedFollower): FollowerDraft {
  return { key: f.id, saved: f, broker_account_id: f.broker_account_id, funded_profile_id: f.funded_profile_id,
    funded_phase_number: f.phase_number ?? null, risk_mode: f.risk_mode, fixed_risk: percentText(f.fixed_risk_pct) || "0.5",
    safety_buffer: percentText(f.safety_buffer_pct), max_risk: percentText(f.configured_max_risk_pct) };
}

/** The follower list differs from what is saved. */
export function followersChanged(drafts: FollowerDraft[], saved: FundedFollower[]): boolean {
  const specs = (rows: FollowerDraft[]) => JSON.stringify(rows.map(draftToSpec));
  return specs(drafts) !== specs(saved.map(draftFromFollower));
}

function pct(value: string): number | null {
  if (value.trim() === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? Number((n / 100).toFixed(8)) : NaN;
}

export function isInstant(profile: FundedAccountProfile | null | undefined): boolean {
  return String(profile?.challenge_type || "").toUpperCase() === "INSTANT";
}

/** Account/profile/phase completeness: what the server eligibility preflight needs. */
export function selectionIssues(draft: FollowerDraft, profile: FundedAccountProfile | null | undefined, others: FollowerDraft[] = []): string[] {
  const issues: string[] = [];
  if (!draft.broker_account_id) issues.push("Select a broker account");
  else if (others.some((o) => o.key !== draft.key && o.broker_account_id === draft.broker_account_id)) issues.push("Broker account selected twice");
  if (!draft.funded_profile_id) issues.push("Select a funded profile");
  else if (profile && !isInstant(profile) && !draft.funded_phase_number) issues.push("Select a phase");
  return issues;
}

/** Risk inputs, validated locally (never trigger a server check). Fixed risk only matters for FIXED. */
export function riskIssues(draft: FollowerDraft): string[] {
  const issues: string[] = [];
  if (draft.risk_mode === "FIXED") {
    const fixed = pct(draft.fixed_risk);
    if (fixed === null || !(fixed > 0 && fixed <= 0.02)) issues.push("Fixed risk must be > 0% and ≤ 2.00%");
  }
  const buffer = pct(draft.safety_buffer);
  if (buffer !== null && !(buffer >= 0 && buffer < 1)) issues.push("Safety buffer must be 0–99%");
  const max = pct(draft.max_risk);
  if (max !== null && !(max > 0 && max <= 0.02)) issues.push("Max risk must be > 0% and ≤ 2.00%");
  return issues;
}

/** Local completeness issues (shown before a server check is attempted). */
export function draftIssues(draft: FollowerDraft, profile: FundedAccountProfile | null | undefined, others: FollowerDraft[] = []): string[] {
  return [...selectionIssues(draft, profile, others), ...riskIssues(draft)];
}

/** Preflight identity: selection fields only, so typing risk values never re-runs the server check. */
export function preflightSignature(draft: FollowerDraft): string {
  return JSON.stringify([draft.broker_account_id, draft.funded_profile_id, draft.funded_phase_number,
    draft.risk_mode]);
}

/** Spec for the eligibility preflight: selection only; risk values are checked locally and again at Save. */
export function preflightSpec(draft: FollowerDraft): FundedFollowerSpec {
  return {
    broker_account_id: draft.broker_account_id,
    funded_profile_id: draft.funded_profile_id,
    funded_phase_number: draft.funded_phase_number,
    funded_risk_mode: draft.risk_mode,
    funded_fixed_risk_pct: null,
    funded_safety_buffer_pct: 0.05,
    funded_configured_max_risk_pct: null,
  };
}

export function draftToSpec(draft: FollowerDraft): FundedFollowerSpec {
  const fixed = draft.risk_mode === "FIXED";
  return {
    broker_account_id: draft.broker_account_id,
    funded_profile_id: draft.funded_profile_id,
    funded_phase_number: draft.funded_phase_number,
    funded_risk_mode: draft.risk_mode,
    funded_fixed_risk_pct: fixed ? (pct(draft.fixed_risk) as number) : null,
    funded_safety_buffer_pct: pct(draft.safety_buffer) ?? 0.05,
    funded_configured_max_risk_pct: pct(draft.max_risk),
  };
}

/** Connected accounts this row can use: never the source account or one that another follower row already has. */
export function followerAccountChoices(accounts: BrokerAccount[], sourceAccountId: string | null | undefined,
  drafts: FollowerDraft[] = [], rowKey?: string): BrokerAccount[] {
  const taken = new Set(drafts.filter((d) => d.key !== rowKey && d.broker_account_id).map((d) => d.broker_account_id));
  return accounts.filter((a) => a.id !== sourceAccountId && !taken.has(a.id) && String(a.status || "").toUpperCase() === "CONNECTED");
}

export function activeProfiles(profiles: FundedAccountProfile[]): FundedAccountProfile[] {
  return profiles.filter((p) => p.is_active !== false);
}

export function fmtPctFraction(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value) * 100;
  return Number.isFinite(n) ? `${Number(n.toFixed(3))}%` : "—";
}

/** Risk column for an existing follower: "DYNAMIC (profile tiers)" or "FIXED 0.5%". */
export function followerRiskLabel(riskMode: string | null | undefined, fixedRiskPct: string | number | null | undefined): string {
  const mode = String(riskMode || "").toUpperCase();
  if (mode === "FIXED") return `FIXED ${fmtPctFraction(fixedRiskPct)}`;
  if (mode === "DYNAMIC") return "DYNAMIC (profile tiers)";
  return "—";
}

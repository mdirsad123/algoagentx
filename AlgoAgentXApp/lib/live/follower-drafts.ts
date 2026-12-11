// Copy Trading follower drafts (Settings). Pure helpers: percent inputs → server fractions, local
// completeness checks and account filtering. The server re-validates everything on check/apply.
import type { FundedAccountProfile } from "@/lib/api/funded-backtests";
import type { BrokerAccount, FundedAttachMode, FundedFollowerRiskMode, FundedFollowerSpec } from "@/types/live-trading";

export interface FollowerDraft {
  key: string;
  broker_account_id: string;
  funded_profile_id: string;
  funded_phase_number: number | null;
  funded_attach_mode: FundedAttachMode;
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
    funded_attach_mode: "NEW_OR_RESET_ACCOUNT", risk_mode: "DYNAMIC", fixed_risk: "0.5", safety_buffer: "5", max_risk: "" };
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
export function selectionIssues(draft: FollowerDraft, profile: FundedAccountProfile | null | undefined, others: FollowerDraft[] = [],
                                mappedAccountIds: string[] = []): string[] {
  const issues: string[] = [];
  if (!draft.broker_account_id) issues.push("Select a broker account");
  else if (mappedAccountIds.includes(draft.broker_account_id)) issues.push("This broker account is already a follower");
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
    if (fixed === null || !(fixed > 0 && fixed <= 0.1)) issues.push("Fixed risk must be > 0% and ≤ 10%");
  }
  const buffer = pct(draft.safety_buffer);
  if (buffer !== null && !(buffer >= 0 && buffer < 1)) issues.push("Safety buffer must be 0–99%");
  const max = pct(draft.max_risk);
  if (max !== null && !(max > 0 && max <= 0.1)) issues.push("Max risk must be > 0% and ≤ 10%");
  return issues;
}

/** Local completeness issues (shown before a server check is attempted). */
export function draftIssues(draft: FollowerDraft, profile: FundedAccountProfile | null | undefined, others: FollowerDraft[] = [],
                            mappedAccountIds: string[] = []): string[] {
  return [...selectionIssues(draft, profile, others, mappedAccountIds), ...riskIssues(draft)];
}

/** Preflight identity: selection fields only, so typing risk values never re-runs the server check. */
export function preflightSignature(draft: FollowerDraft): string {
  return JSON.stringify([draft.broker_account_id, draft.funded_profile_id, draft.funded_phase_number,
    draft.funded_attach_mode, draft.risk_mode]);
}

/** Spec for the eligibility preflight: selection only; risk values are checked locally and again at Save. */
export function preflightSpec(draft: FollowerDraft): FundedFollowerSpec {
  return {
    broker_account_id: draft.broker_account_id,
    funded_profile_id: draft.funded_profile_id,
    funded_phase_number: draft.funded_phase_number,
    funded_attach_mode: draft.funded_attach_mode,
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
    funded_attach_mode: draft.funded_attach_mode,
    funded_risk_mode: draft.risk_mode,
    funded_fixed_risk_pct: fixed ? (pct(draft.fixed_risk) as number) : null,
    funded_safety_buffer_pct: pct(draft.safety_buffer) ?? 0.05,
    funded_configured_max_risk_pct: pct(draft.max_risk),
  };
}

/** Connected accounts the user could use as followers (never the source account). */
export function followerAccountChoices(accounts: BrokerAccount[], sourceAccountId: string | null | undefined): BrokerAccount[] {
  return accounts.filter((a) => a.id !== sourceAccountId && String(a.status || "").toUpperCase() === "CONNECTED");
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

"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, Loader2, Plus, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/shared/toast";
import { fundedBacktestsApi, type FundedAccountProfile } from "@/lib/api/funded-backtests";
import { liveTradingApi } from "@/lib/api/live-trading";
import {
  activeProfiles, draftFromFollower, draftIssues, draftToSpec, followerAccountChoices, followersChanged, isInstant, newDraft,
  preflightSignature, preflightSpec, selectionIssues, type FollowerDraft,
} from "@/lib/live/follower-drafts";
import type { BrokerAccount, FundedFollower, FundedFollowerCheck, FundedFollowersSaveError } from "@/types/live-trading";

// Funded Copy Trading: one primary deployment trades every account listed here. A follower is only
// configuration (account, funded profile/phase, own risk); saving never creates a deployment or a runner.
// New rows get a lightweight server eligibility check; the server validates the whole list again on Save.

const MAX_FOLLOWERS = 20;
const inputClass = "h-9 w-full rounded-lg border border-white/10 bg-[#120d24] px-2 text-sm text-purple-50 focus:border-cyan-400/50 focus:outline-none";
const labelClass = "text-[11px] font-medium uppercase tracking-wide text-purple-300/80";

function errorDetail(error: unknown): unknown {
  const data = (error as { response?: { data?: { detail?: unknown; message?: unknown } } })?.response?.data;
  return data?.detail ?? data?.message;
}

function errorMessage(error: unknown, fallback: string): string {
  const value = errorDetail(error);
  if (typeof value === "string") return value;
  const message = (value as { message?: unknown } | null)?.message;
  return typeof message === "string" ? message : fallback;
}

function money(value: string | number | null | undefined, currency?: string | null): string {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  return Number.isFinite(n) ? `${n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${currency ? ` ${currency}` : ""}` : "—";
}

function ReadyBadge({ state }: { state: "saved" | "eligible" | "blocked" | "checking" | "verifying" | "pending" }) {
  const map = {
    saved: ["Ready", "border-emerald-400/30 bg-emerald-400/15 text-emerald-100"],
    eligible: ["Eligible", "border-emerald-400/30 bg-emerald-400/15 text-emerald-100"],
    blocked: ["Blocked", "border-red-400/30 bg-red-400/15 text-red-100"],
    checking: ["Checking…", "border-white/15 bg-white/10 text-purple-100"],
    verifying: ["Verifying", "border-cyan-400/30 bg-cyan-400/15 text-cyan-100"],
    pending: ["Incomplete", "border-amber-400/30 bg-amber-400/15 text-amber-100"],
  } as const;
  return <Badge className={map[state][1]}>{map[state][0]}</Badge>;
}

function Stat({ label, value }: { label: string; value: string }) {
  return <span className="min-w-0"><span className="block text-[10px] uppercase tracking-wide text-purple-300/70">{label}</span><span className="block truncate text-xs text-purple-50">{value}</span></span>;
}

export function FundedFollowersPanel({ deploymentId, sourceBrokerAccountId }: { deploymentId: string; sourceBrokerAccountId?: string | null }) {
  const { showToast } = useToast();
  const [saved, setSaved] = useState<FundedFollower[]>([]);
  const [drafts, setDrafts] = useState<FollowerDraft[]>([]);
  const [checks, setChecks] = useState<Record<string, FundedFollowerCheck & { sig: string }>>({});
  const [checking, setChecking] = useState<Record<string, boolean>>({});
  // Reasons from the last Save, shown until that row is edited.
  const [saveErrors, setSaveErrors] = useState<Record<string, string[]>>({});
  // Saved followers are one line each; View opens the details. A new follower is always open.
  const [opened, setOpened] = useState<Record<string, boolean>>({});
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [profiles, setProfiles] = useState<FundedAccountProfile[]>([]);
  const [enabled, setEnabled] = useState(false);
  const [available, setAvailable] = useState(true);
  const [unavailableReason, setUnavailableReason] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const timers = useRef<Record<string, ReturnType<typeof setTimeout>>>({});

  const applySaved = useCallback((rows: FundedFollower[]) => {
    setSaved(rows);
    setDrafts(rows.map(draftFromFollower));
    setEnabled(rows.length > 0);
    setChecks({});
    setSaveErrors({});
  }, []);

  useEffect(() => {
    let active = true;
    setLoading(true);
    Promise.all([
      liveTradingApi.getFundedFollowers(deploymentId),
      liveTradingApi.listBrokerAccounts().catch(() => [] as BrokerAccount[]),
      fundedBacktestsApi.listProfiles().catch(() => [] as FundedAccountProfile[]),
    ]).then(([result, brokerRows, profileRows]) => {
      if (!active) return;
      setAvailable(result.available);
      setUnavailableReason(result.reason || null);
      applySaved(result.followers || []);
      setAccounts(brokerRows);
      setProfiles(activeProfiles(profileRows));
    }).catch((error) => {
      if (active) { setAvailable(false); setUnavailableReason(errorMessage(error, "Funded copy trading is unavailable.")); }
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [deploymentId, applySaved]);

  const profileOf = (id: string) => profiles.find((p) => p.id === id) || null;
  const accountOf = (id: string) => accounts.find((a) => a.id === id) || null;
  const issuesOf = (d: FollowerDraft) => draftIssues(d, profileOf(d.funded_profile_id), drafts);
  const selectionIssuesOf = (d: FollowerDraft) => selectionIssues(d, profileOf(d.funded_profile_id), drafts);

  // Lightweight eligibility preflight per new follower, only when the account/profile/phase/mode selection
  // changes (never on risk keystrokes). No broker history or deployment dry run is involved.
  useEffect(() => {
    for (const draft of drafts) {
      const sig = preflightSignature(draft);
      if (draft.saved || selectionIssuesOf(draft).length || checks[draft.key]?.sig === sig) continue;
      clearTimeout(timers.current[draft.key]);
      timers.current[draft.key] = setTimeout(() => {
        setChecking((prev) => ({ ...prev, [draft.key]: true }));
        liveTradingApi.checkFundedFollower(deploymentId, preflightSpec(draft))
          .then((res) => setChecks((prev) => ({ ...prev, [draft.key]: { ...res, sig } })))
          .catch((error) => setChecks((prev) => ({ ...prev, [draft.key]: { ready: false, reasons: [errorMessage(error, "Check failed")], sig } })))
          .finally(() => setChecking((prev) => ({ ...prev, [draft.key]: false })));
      }, 300);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [drafts, deploymentId, profiles]);

  const updateDraft = (key: string, patch: Partial<FollowerDraft>) => {
    setDrafts((prev) => prev.map((d) => d.key === key ? { ...d, ...patch } : d));
    setSaveErrors((prev) => (prev[key] ? Object.fromEntries(Object.entries(prev).filter(([k]) => k !== key)) : prev));
  };
  const selectProfile = (key: string, profileId: string) => {
    const profile = profileOf(profileId);
    updateDraft(key, { funded_profile_id: profileId, funded_phase_number: !profile || isInstant(profile) ? null : (profile.phases?.[0]?.phase_number ?? null) });
  };

  const removed = saved.filter((f) => !enabled || !drafts.some((d) => d.broker_account_id === f.broker_account_id));
  const blocked = enabled && drafts.some((d) => issuesOf(d).length > 0);
  const dirty = enabled ? followersChanged(drafts, saved) : saved.length > 0;

  const save = async () => {
    setSaving(true);
    try {
      const result = await liveTradingApi.saveFundedFollowers(deploymentId, enabled ? drafts.map(draftToSpec) : []);
      applySaved(result.followers || []);
      showToast("Followers saved", "success");
    } catch (error) {
      // Nothing was saved. Show each account's own reasons and keep every row for correction.
      const results = (errorDetail(error) as FundedFollowersSaveError | null)?.results;
      if (Array.isArray(results)) {
        setSaveErrors(Object.fromEntries(drafts.map((d) => [d.key, results.filter((r) => r.broker_account_id === d.broker_account_id).flatMap((r) => r.reasons)])));
        showToast("Followers were not saved. Fix the marked accounts and save again.", "error");
      } else {
        showToast(errorMessage(error, "Could not save followers."), "error");
      }
    } finally {
      setSaving(false);
    }
  };

  if (loading) return <p className="mt-3 flex items-center gap-2 text-xs text-purple-200"><Loader2 className="h-4 w-4 animate-spin" />Loading followers…</p>;
  if (!available) return <p className="mt-3 rounded-lg border border-amber-300/20 bg-amber-500/10 p-3 text-xs text-amber-100">{unavailableReason || "Funded copy trading is unavailable."}</p>;

  return (
    <div className="mt-3 space-y-3">
      <label className="flex items-center gap-2 text-sm text-purple-50">
        <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
        Enable Copy Trading
      </label>

      {enabled && (
        <>
          <p className="text-xs text-purple-200/80">One strategy signal from this deployment is executed on every account below. Each account uses its own funded rules, balance, risk and lot size, and one account&apos;s failure never stops the others.</p>
          {drafts.map((d) => {
            const issues = issuesOf(d);
            const check = checks[d.key];
            const follower = d.saved;
            const profile = profileOf(d.funded_profile_id);
            const account = accountOf(d.broker_account_id);
            const fresh = check && check.sig === preflightSignature(d) ? check : undefined;
            const saveError = saveErrors[d.key] || [];
            const state = issues.length ? "pending" : saveError.length ? "blocked"
              : follower ? (!follower.eligible ? "blocked" : follower.verification_pending ? "verifying" : "saved")
                : checking[d.key] || !fresh ? "checking" : fresh.ready ? "eligible" : "blocked";
            const balance = follower?.balance ?? check?.broker?.balance ?? account?.financial?.balance;
            const equity = follower?.equity ?? check?.broker?.equity ?? account?.financial?.equity;
            const currency = follower?.currency ?? check?.broker?.currency ?? account?.financial?.currency ?? profile?.account_currency;
            const blockers = [...issues, ...(follower && !follower.eligible ? follower.reasons : []), ...(!follower && fresh && !fresh.ready ? fresh.reasons : []), ...saveError];
            const verifyNote = follower?.verification_pending
              ? `Broker history is being verified automatically. This account cannot trade until that completes.${follower.initialization_reason ? ` ${follower.initialization_reason}` : ""}`
              : !follower && fresh?.ready && !blockers.length ? "Eligible. Broker history and drawdown state are verified automatically after saving; the account cannot trade until then." : null;
            const open = !follower || !!opened[d.key];
            return (
              <div key={d.key} className="rounded-xl border border-cyan-300/20 bg-cyan-500/[0.04] p-3">
                <div className="flex items-center gap-2">
                  <strong className="min-w-0 flex-1 truncate text-sm text-purple-50">{follower ? [follower.broker_label, follower.provider, follower.mode].filter(Boolean).join(" · ") : "New follower"}</strong>
                  <ReadyBadge state={state} />
                  {follower && (
                    <Button type="button" size="sm" variant="ghost" aria-expanded={open} aria-label={`${open ? "Hide" : "View"} details of ${follower.broker_label || "follower"}`} className="h-7 px-2 text-xs text-cyan-100 hover:text-white" onClick={() => setOpened((prev) => ({ ...prev, [d.key]: !open }))}>
                      {open ? "Hide" : "View"}<ChevronDown className={`ml-1 h-3.5 w-3.5 transition-transform ${open ? "rotate-180" : ""}`} />
                    </Button>
                  )}
                  <Button type="button" size="sm" variant="ghost" aria-label="Remove follower" className="h-7 px-2 text-red-200 hover:text-red-100" onClick={() => setDrafts((prev) => prev.filter((x) => x.key !== d.key))}><Trash2 className="h-3.5 w-3.5" /></Button>
                </div>
                {open && (<>
                {follower ? (
                  <div className="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-4">
                    <Stat label="Profile" value={`${follower.profile_name || "—"}${follower.phase_number ? ` · Phase ${follower.phase_number}` : ""}`} />
                    <Stat label="Account status" value={follower.account_status || "—"} />
                    <Stat label="Daily floor" value={money(follower.daily_floor, currency)} />
                    <Stat label="Max loss floor" value={money(follower.max_loss_floor, currency)} />
                  </div>
                ) : <div className="mt-2 grid gap-2 sm:grid-cols-2">
                  <label className="space-y-1"><span className={labelClass}>Broker account</span>
                    <select className={inputClass} value={d.broker_account_id} onChange={(e) => updateDraft(d.key, { broker_account_id: e.target.value })}>
                      <option value="">Select account</option>
                      {followerAccountChoices(accounts, sourceBrokerAccountId, drafts, d.key).map((a) => <option key={a.id} value={a.id}>{a.account_label} · {a.broker_code || a.broker_name} · {a.mode}</option>)}
                    </select>
                  </label>
                  <label className="space-y-1"><span className={labelClass}>Funded profile</span>
                    <select className={inputClass} value={d.funded_profile_id} onChange={(e) => selectProfile(d.key, e.target.value)}>
                      <option value="">Select profile</option>
                      {profiles.map((p) => <option key={p.id} value={p.id}>{p.name}{p.ownership === "TEMPLATE" || p.is_template ? " (template)" : ""}</option>)}
                    </select>
                  </label>
                  {profile && !isInstant(profile) && (
                    <label className="space-y-1"><span className={labelClass}>Phase</span>
                      <select className={inputClass} value={d.funded_phase_number ?? ""} onChange={(e) => updateDraft(d.key, { funded_phase_number: Number(e.target.value) })}>
                        {(profile.phases || []).map((p) => <option key={p.phase_number} value={p.phase_number}>{p.phase_name || `Phase ${p.phase_number}`}</option>)}
                      </select>
                    </label>
                  )}
                </div>}
                <div className="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-4">
                  <label className="space-y-1"><span className={labelClass}>Risk mode</span>
                    <select className={inputClass} value={d.risk_mode} onChange={(e) => updateDraft(d.key, { risk_mode: e.target.value as FollowerDraft["risk_mode"] })}>
                      <option value="DYNAMIC">Dynamic (profile tiers)</option>
                      <option value="FIXED">Fixed %</option>
                    </select>
                  </label>
                  {d.risk_mode === "FIXED" && (
                    <label className="space-y-1"><span className={labelClass}>Fixed risk %</span><input className={inputClass} inputMode="decimal" value={d.fixed_risk} onChange={(e) => updateDraft(d.key, { fixed_risk: e.target.value })} /></label>
                  )}
                  <label className="space-y-1"><span className={labelClass}>Safety buffer %</span><input className={inputClass} inputMode="decimal" value={d.safety_buffer} onChange={(e) => updateDraft(d.key, { safety_buffer: e.target.value })} /></label>
                  <label className="space-y-1"><span className={labelClass}>Max risk %</span><input className={inputClass} inputMode="decimal" placeholder="Profile" value={d.max_risk} onChange={(e) => updateDraft(d.key, { max_risk: e.target.value })} /></label>
                </div>
                {(account || follower) && (
                  <div className="mt-2 grid grid-cols-3 gap-2">
                    <Stat label="Balance" value={money(balance, currency)} />
                    <Stat label="Equity" value={money(equity, currency)} />
                    <Stat label="Currency" value={currency || "—"} />
                  </div>
                )}
                {d.risk_mode === "DYNAMIC" && <p className="mt-2 text-[11px] text-purple-300/80">Risk follows this follower&apos;s own profile risk tiers and its own balance; the primary&apos;s lot size and risk are never copied.</p>}
                </>)}
                {!follower && fresh?.existing_assignment && (
                  <p className="mt-2 text-xs text-cyan-100">This account is already in use with {fresh.existing_assignment.profile_name || "another profile"}{fresh.existing_assignment.phase_number ? ` · Phase ${fresh.existing_assignment.phase_number}` : ""}. This follower will use that profile, and the account&apos;s loss limits are shared by everything trading on it.</p>
                )}
                {blockers.length > 0 && <p className="mt-2 text-xs text-amber-100">{blockers.join(" · ")}</p>}
                {open && verifyNote && <p className="mt-2 text-[11px] text-emerald-100/80">{verifyNote}</p>}
              </div>
            );
          })}

          <Button type="button" size="sm" variant="outline" disabled={drafts.length >= MAX_FOLLOWERS} onClick={() => setDrafts((prev) => [...prev, newDraft()])}><Plus className="mr-1 h-3.5 w-3.5" />Add Follower</Button>
        </>
      )}

      {removed.length > 0 && (
        <p className="text-xs text-amber-100">Saving removes {removed.map((f) => f.broker_label || "an account").join(", ")}. No new entries will be sent there; a position that is still open keeps its broker SL/TP and still receives the strategy&apos;s exit.</p>
      )}
      {dirty && (
        <Button type="button" size="sm" disabled={saving || blocked} onClick={save}>
          {saving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}Save Followers
        </Button>
      )}
      <p className="text-[11px] text-purple-300/80">Saving followers does not change Auto Trade. While this deployment is running with Auto Trade on, verified followers trade from the next signal.</p>
    </div>
  );
}

"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Loader2, Plus, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/shared/toast";
import { fundedBacktestsApi, type FundedAccountProfile } from "@/lib/api/funded-backtests";
import { liveTradingApi } from "@/lib/api/live-trading";
import {
  activeProfiles, draftIssues, draftToSpec, fmtPctFraction, followerAccountChoices, followerRiskLabel, isInstant, newDraft,
  preflightSignature, preflightSpec, selectionIssues, type FollowerDraft,
} from "@/lib/live/follower-drafts";
import type { BrokerAccount, FundedFollowerCheck, FundedFollowerOption } from "@/types/live-trading";

// Funded Copy Trading: each follower is its own FUNDED deployment (own account, profile/phase, frozen
// version, own DYNAMIC tiers or FIXED %, reservations). Selection runs a lightweight server eligibility
// preflight (no broker history); the full funded validation runs once, server-side, on Save.

const inputClass = "h-9 w-full rounded-lg border border-white/10 bg-[#120d24] px-2 text-sm text-purple-50 focus:border-cyan-400/50 focus:outline-none";
const labelClass = "text-[11px] font-medium uppercase tracking-wide text-purple-300/80";

function errorMessage(error: unknown, fallback: string): string {
  const data = (error as { response?: { data?: { detail?: unknown; message?: unknown } } })?.response?.data;
  const value = data?.detail ?? data?.message;
  return typeof value === "string" ? value : fallback;
}

function money(value: string | number | null | undefined, currency?: string | null): string {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  return Number.isFinite(n) ? `${n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${currency ? ` ${currency}` : ""}` : "—";
}

function ReadyBadge({ state }: { state: "ready" | "eligible" | "blocked" | "checking" | "pending" }) {
  const map = {
    ready: ["Ready", "border-emerald-400/30 bg-emerald-400/15 text-emerald-100"],
    eligible: ["Eligible", "border-emerald-400/30 bg-emerald-400/15 text-emerald-100"],
    blocked: ["Blocked", "border-red-400/30 bg-red-400/15 text-red-100"],
    checking: ["Checking…", "border-white/15 bg-white/10 text-purple-100"],
    pending: ["Incomplete", "border-amber-400/30 bg-amber-400/15 text-amber-100"],
  } as const;
  return <Badge className={map[state][1]}>{map[state][0]}</Badge>;
}

function Stat({ label, value }: { label: string; value: string }) {
  return <span className="min-w-0"><span className="block text-[10px] uppercase tracking-wide text-purple-300/70">{label}</span><span className="block truncate text-xs text-purple-50">{value}</span></span>;
}

export function FundedFollowersPanel({ deploymentId, sourceBrokerAccountId }: { deploymentId: string; sourceBrokerAccountId?: string | null }) {
  const { showToast } = useToast();
  const [options, setOptions] = useState<FundedFollowerOption[]>([]);
  const [keep, setKeep] = useState<string[]>([]);
  const [drafts, setDrafts] = useState<FollowerDraft[]>([]);
  const [checks, setChecks] = useState<Record<string, FundedFollowerCheck & { sig: string }>>({});
  const [checking, setChecking] = useState<Record<string, boolean>>({});
  // Reasons from the last Save (full server validation), shown until that draft is edited.
  const [applyErrors, setApplyErrors] = useState<Record<string, string[]>>({});
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [profiles, setProfiles] = useState<FundedAccountProfile[]>([]);
  const [enabled, setEnabled] = useState(false);
  const [available, setAvailable] = useState(true);
  const [unavailableReason, setUnavailableReason] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const timers = useRef<Record<string, ReturnType<typeof setTimeout>>>({});

  const applyOptions = useCallback((rows: FundedFollowerOption[]) => {
    setOptions(rows);
    const mapped = rows.filter((o) => o.selected).map((o) => o.deployment_id);
    setKeep(mapped);
    return mapped;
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
      setEnabled(applyOptions(result.options || []).length > 0);
      setAccounts(brokerRows);
      setProfiles(activeProfiles(profileRows));
    }).catch((error) => {
      if (active) { setAvailable(false); setUnavailableReason(errorMessage(error, "Funded copy trading is unavailable.")); }
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [deploymentId, applyOptions]);

  const accountChoices = useMemo(() => followerAccountChoices(accounts, sourceBrokerAccountId), [accounts, sourceBrokerAccountId]);
  const kept = options.filter((o) => keep.includes(o.deployment_id));
  const attachable = options.filter((o) => !keep.includes(o.deployment_id) && o.eligible);
  const mappedAccountIds = kept.map((o) => o.broker_account_id || "").filter(Boolean);
  const profileOf = (id: string) => profiles.find((p) => p.id === id) || null;
  const accountOf = (id: string) => accounts.find((a) => a.id === id) || null;
  const issuesOf = (d: FollowerDraft) => draftIssues(d, profileOf(d.funded_profile_id), drafts, mappedAccountIds);
  const selectionIssuesOf = (d: FollowerDraft) => selectionIssues(d, profileOf(d.funded_profile_id), drafts, mappedAccountIds);

  // Lightweight eligibility preflight per draft, only when the account/profile/phase/mode selection
  // changes (never on risk keystrokes). No broker history or deployment dry run is involved.
  useEffect(() => {
    for (const draft of drafts) {
      const sig = preflightSignature(draft);
      if (selectionIssuesOf(draft).length || checks[draft.key]?.sig === sig) continue;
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
  }, [drafts, deploymentId, profiles, keep]);

  const updateDraft = (key: string, patch: Partial<FollowerDraft>) => {
    setDrafts((prev) => prev.map((d) => d.key === key ? { ...d, ...patch } : d));
    setApplyErrors((prev) => (prev[key] ? Object.fromEntries(Object.entries(prev).filter(([k]) => k !== key)) : prev));
  };
  const selectProfile = (key: string, profileId: string) => {
    const profile = profileOf(profileId);
    updateDraft(key, { funded_profile_id: profileId, funded_phase_number: !profile || isInstant(profile) ? null : (profile.phases?.[0]?.phase_number ?? null) });
  };

  const removedCount = options.filter((o) => o.selected && !keep.includes(o.deployment_id)).length;
  const draftsBlocked = drafts.some((d) => issuesOf(d).length > 0);
  const dirty = removedCount > 0 || drafts.length > 0 || options.some((o) => !o.selected && keep.includes(o.deployment_id));

  const save = async () => {
    setSaving(true);
    try {
      const sendDrafts = enabled ? drafts : [];
      const result = await liveTradingApi.applyFundedFollowers(deploymentId, enabled ? keep : [], sendDrafts.map(draftToSpec));
      applyOptions(result.options || []);
      const results = result.results || [];
      // Created drafts leave the list (they now show as followers, or as attachable if not mapped);
      // failed drafts stay with the server's reasons so the user can fix them.
      const failed = new Map(results.filter((r) => !r.created && sendDrafts[r.index]).map((r) => [sendDrafts[r.index].key, r.reasons]));
      const remaining = sendDrafts.filter((d) => failed.has(d.key));
      setDrafts(remaining);
      setChecks((prev) => Object.fromEntries(remaining.filter((d) => prev[d.key]).map((d) => [d.key, prev[d.key]])));
      setApplyErrors(Object.fromEntries(remaining.map((d) => [d.key, failed.get(d.key) || []])));
      const created = results.filter((r) => r.created).length;
      const unmapped = results.filter((r) => r.created && r.mapped === false).length;
      const problems = failed.size + unmapped;
      showToast(problems ? `${created} follower(s) created; ${problems} need attention` : "Followers saved", problems ? "error" : "success");
    } catch (error) {
      showToast(errorMessage(error, "Could not save followers."), "error");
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

      {!enabled && removedCount + kept.length > 0 && (
        <p className="text-xs text-amber-100">Saving removes {kept.length} follower(s). Follower deployments are not deleted.</p>
      )}

      {enabled && (
        <>
          {kept.map((o) => {
            const state = o.eligible ? "ready" : "blocked";
            const fixedMode = String(o.risk_mode || "").toUpperCase() === "FIXED";
            const running = String(o.deployment_status || "").toUpperCase() === "RUNNING" && o.auto_trade_enabled;
            return (
              <div key={o.deployment_id} className="rounded-xl border border-white/10 bg-white/[0.04] p-3">
                <div className="flex flex-wrap items-center gap-2">
                  <strong className="min-w-0 flex-1 truncate text-sm text-purple-50">{o.broker_label || o.name}</strong>
                  <ReadyBadge state={state} />
                  {!running && <Badge className="border-white/15 bg-white/10 text-purple-100">{o.deployment_status || "Stopped"}{o.auto_trade_enabled ? "" : " · Auto Trade off"}</Badge>}
                  <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-red-200 hover:text-red-100" onClick={() => setKeep((prev) => prev.filter((id) => id !== o.deployment_id))}><Trash2 className="h-3.5 w-3.5" /></Button>
                </div>
                <div className="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-4">
                  <Stat label="Balance" value={money(o.balance, o.currency)} />
                  <Stat label="Equity" value={money(o.equity, o.currency)} />
                  <Stat label="Profile" value={`${o.profile_name || "—"}${o.phase_number ? ` · P${o.phase_number}` : ""}`} />
                  <Stat label="Risk / Buffer / Max" value={`${followerRiskLabel(o.risk_mode, fixedMode ? o.fixed_risk_pct : null)} / ${fmtPctFraction(o.safety_buffer_pct)} / ${o.configured_max_risk_pct ? fmtPctFraction(o.configured_max_risk_pct) : "Profile"}`} />
                </div>
                {!o.eligible && o.reasons.length > 0 && <p className="mt-2 text-xs text-amber-100">{o.reasons.join(" · ")}</p>}
                {o.eligible && o.verification_pending && <p className="mt-2 text-[11px] text-cyan-100/80">Existing in-progress account: broker history is verified when you start this follower.</p>}
              </div>
            );
          })}

          {drafts.map((d) => {
            const issues = issuesOf(d);
            const check = checks[d.key];
            const profile = profileOf(d.funded_profile_id);
            const account = accountOf(d.broker_account_id);
            const selectionPending = selectionIssuesOf(d).length > 0;
            const fresh = check && check.sig === preflightSignature(d) ? check : undefined;
            const applyError = applyErrors[d.key] || [];
            const state = selectionPending ? "pending" : checking[d.key] || !fresh ? "checking"
              : !fresh.ready || applyError.length ? "blocked" : issues.length ? "pending" : "eligible";
            const balance = check?.broker?.balance ?? account?.financial?.balance;
            const equity = check?.broker?.equity ?? account?.financial?.equity;
            const currency = check?.broker?.currency ?? account?.financial?.currency ?? profile?.account_currency;
            const blockers = [...issues, ...(fresh && !fresh.ready ? fresh.reasons : []), ...applyError];
            const verifyNote = fresh?.ready && !issues.length && !applyError.length
              ? d.funded_attach_mode === "EXISTING_IN_PROGRESS"
                ? "Eligible. Saving is quick; broker history and drawdown state are verified once when you start this follower."
                : "Eligible. Live balance and drawdown floors are verified once when you save."
              : null;
            return (
              <div key={d.key} className="rounded-xl border border-cyan-300/20 bg-cyan-500/[0.04] p-3">
                <div className="flex items-center gap-2">
                  <strong className="flex-1 text-sm text-purple-50">New follower</strong>
                  <ReadyBadge state={state} />
                  <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-red-200 hover:text-red-100" onClick={() => setDrafts((prev) => prev.filter((x) => x.key !== d.key))}><Trash2 className="h-3.5 w-3.5" /></Button>
                </div>
                <div className="mt-2 grid gap-2 sm:grid-cols-2">
                  <label className="space-y-1"><span className={labelClass}>Broker account</span>
                    <select className={inputClass} value={d.broker_account_id} onChange={(e) => updateDraft(d.key, { broker_account_id: e.target.value })}>
                      <option value="">Select account</option>
                      {accountChoices.map((a) => <option key={a.id} value={a.id}>{a.account_label} · {a.broker_code || a.broker_name} · {a.mode}</option>)}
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
                  <label className="space-y-1"><span className={labelClass}>Account state</span>
                    <select className={inputClass} value={d.funded_attach_mode} onChange={(e) => updateDraft(d.key, { funded_attach_mode: e.target.value as FollowerDraft["funded_attach_mode"] })}>
                      <option value="NEW_OR_RESET_ACCOUNT">New / Reset</option>
                      <option value="EXISTING_IN_PROGRESS">Existing In-Progress</option>
                    </select>
                  </label>
                </div>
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
                {account && (
                  <div className="mt-2 grid grid-cols-3 gap-2">
                    <Stat label="Balance" value={money(balance, currency)} />
                    <Stat label="Equity" value={money(equity, currency)} />
                    <Stat label="Currency" value={currency || "—"} />
                  </div>
                )}
                {d.risk_mode === "DYNAMIC" && <p className="mt-2 text-[11px] text-purple-300/80">Risk follows this follower&apos;s own profile risk tiers and its own balance; the primary&apos;s lot size and risk are never copied.</p>}
                {blockers.length > 0 && <p className="mt-2 text-xs text-amber-100">{blockers.join(" · ")}</p>}
                {verifyNote && <p className="mt-2 text-[11px] text-emerald-100/80">{verifyNote}</p>}
              </div>
            );
          })}

          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" size="sm" variant="outline" disabled={drafts.length >= 10} onClick={() => setDrafts((prev) => [...prev, newDraft()])}><Plus className="mr-1 h-3.5 w-3.5" />Add Follower</Button>
            {attachable.length > 0 && (
              <select className={`${inputClass} h-8 w-auto`} value="" onChange={(e) => e.target.value && setKeep((prev) => [...new Set([...prev, e.target.value])])}>
                <option value="">Attach existing deployment…</option>
                {attachable.map((o) => <option key={o.deployment_id} value={o.deployment_id}>{o.name}</option>)}
              </select>
            )}
          </div>
        </>
      )}

      {(dirty || (!enabled && kept.length > 0)) && (
        <Button type="button" size="sm" disabled={saving || (enabled && draftsBlocked)} onClick={save}>
          {saving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}Save Followers
        </Button>
      )}
    </div>
  );
}

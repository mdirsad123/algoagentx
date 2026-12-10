"use client";

import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { FundedAccountLifecycle } from "@/types/live-trading";
import { accountTargetMetrics, fmtPct } from "@/lib/live/target-metrics";

// Funded V1 Phase 6: the broker account's frozen profile assignment, account readiness and an
// explicit "apply new profile version" action. Display-only except that one confirmed action; the
// server re-validates everything. Only a not-yet-verified (PENDING_VERIFICATION) account can adopt it.

const STALE_AFTER_SECONDS = 300; // matches live_account_snapshot_stale_seconds default

const num = (v?: string | null) => (v === null || v === undefined || v === "" ? null : Number(v));
const money = (v: number | null, ccy?: string | null) => (v === null || Number.isNaN(v) ? "—" : `${v.toLocaleString(undefined, { maximumFractionDigits: 2 })}${ccy ? ` ${ccy}` : ""}`);

function Cell({ label, value, tone }: { label: string; value: string; tone?: "good" | "bad" | "warn" }) {
  const color = tone === "good" ? "text-emerald-100" : tone === "bad" ? "text-red-100" : tone === "warn" ? "text-amber-100" : "text-white";
  return (
    <div className="min-w-0 rounded-xl border border-white/10 bg-white/5 p-3">
      <p className="text-xs text-purple-300">{label}</p>
      <p className={`mt-1 break-words text-sm font-semibold [overflow-wrap:anywhere] ${color}`}>{value}</p>
    </div>
  );
}

export function fundedSnapshotAge(at?: string | null, now: number = Date.now()): number | null {
  if (!at) return null;
  const ms = Date.parse(at);
  return Number.isNaN(ms) ? null : Math.max(0, Math.round((now - ms) / 1000));
}

export function FundedAssignmentPanel({ deploymentId, account, currency, deploymentRunning, onUpdated }: {
  deploymentId: string;
  account: FundedAccountLifecycle;
  currency?: string | null;
  deploymentRunning?: boolean;
  onUpdated?: () => void;
}) {
  const { showToast } = useToast();
  const [busy, setBusy] = useState(false);
  const a = account.assignment;
  const v = account.profile_versions;
  const equity = num(account.verified?.equity);
  const dailyFloor = num(account.daily?.floor);
  const maxFloor = num(account.max_drawdown?.floor);
  const age = fundedSnapshotAge(account.verified?.broker_snapshot_at);
  const fresh = age !== null && age <= STALE_AFTER_SECONDS;
  const pendingRevalidation = account.status === "PENDING_VERIFICATION";

  async function applyVersion() {
    if (!v) return;
    const text = `Apply profile version ${v.latest_version} (currently v${v.deployment_version}) to this broker account and every funded deployment on it?\n\n`
      + "Only an account that is not verified yet can adopt a new version. All funded deployments on this account must be stopped and the account must have no open positions or pending orders. "
      + "Entries stay blocked until a fresh verified broker snapshot re-validates the account (Start or Refresh).";
    if (!window.confirm(text)) return;
    setBusy(true);
    try {
      await liveTradingApi.applyFundedProfileVersion(deploymentId);
      showToast(`Profile version ${v.latest_version} applied. Start or refresh the deployment to re-validate the account.`, "success");
      onUpdated?.();
    } catch (err: any) {
      showToast(err?.response?.data?.detail || err?.message || "Could not apply the profile version", "error");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mt-5 rounded-2xl border border-white/10 bg-slate-950/30 p-4" data-testid="funded-assignment-panel">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-base font-bold text-white">Funded Account Assignment</h3>
        <Badge className={account.entries_allowed ? "border-emerald-400/30 bg-emerald-400/20 text-emerald-100" : "border-red-400/30 bg-red-400/20 text-red-100"}>
          {account.status} · {account.entries_allowed ? "ready for entries" : "entries blocked"}
        </Badge>
      </div>
      <div className="mt-4 grid grid-cols-2 gap-3 md:grid-cols-4">
        <Cell label="Profile" value={a ? `${a.profile_name || "Profile"} v${a.profile_version}` : "Not assigned"} />
        <Cell label="Phase" value={a ? `Phase ${a.phase_number}` : "—"} />
        <Cell label="Template Source" value={a?.source_template_id ? `Template v${a.source_template_version ?? "?"}` : "Private / custom"} />
        <Cell label="Rules Frozen" value={a?.frozen_at ? new Date(a.frozen_at).toLocaleString() : "—"} />
        <Cell label="Balance / Equity" value={`${money(num(account.verified?.balance), currency)} / ${money(equity, currency)}`} />
        <Cell label="Snapshot Freshness" value={age === null ? "No verified snapshot" : `${fresh ? "Fresh" : "Stale"} · ${age}s old`} tone={age === null ? "bad" : fresh ? "good" : "warn"} />
        <Cell label="Daily DD Remaining" value={equity !== null && dailyFloor !== null ? money(equity - dailyFloor, currency) : "—"} tone={equity !== null && dailyFloor !== null && equity - dailyFloor <= 0 ? "bad" : undefined} />
        <Cell label="Max DD Remaining" value={equity !== null && maxFloor !== null ? money(equity - maxFloor, currency) : "—"} tone={equity !== null && maxFloor !== null && equity - maxFloor <= 0 ? "bad" : undefined} />
        <Cell label="Target Progress" value={account.target?.required === false ? "Not required" : fmtPct(accountTargetMetrics(account).progressPct)} />
        <Cell label="Protection" value={account.protection ? account.protection.status : "None"} tone={account.protection && account.protection.status !== "VERIFIED_FLAT" ? "warn" : undefined} />
        <Cell label="Lock" value={account.lock_reason || (account.entries_allowed ? "Unlocked" : account.status)} tone={account.entries_allowed ? "good" : "bad"} />
      </div>
      {pendingRevalidation && (
        <p className="mt-3 rounded-xl border border-amber-400/20 bg-amber-500/10 p-3 text-xs text-amber-100">Revalidation required: the account needs a fresh verified broker balance/equity snapshot (Start or Refresh) before entries are allowed.</p>
      )}
      {v?.update_available && (
        <div className="mt-3 rounded-xl border border-cyan-300/20 bg-cyan-500/10 p-3 text-xs text-cyan-100" data-testid="funded-version-update">
          <p>Profile <strong>{v.profile_name || ""}</strong> has a newer version (v{v.latest_version}); this deployment still uses its frozen v{v.deployment_version}. Nothing changes until you apply it.</p>
          {pendingRevalidation ? (
            <Button type="button" size="sm" className="mt-2" disabled={busy || deploymentRunning} onClick={applyVersion}>
              {deploymentRunning ? "Stop the deployment to apply" : `Apply version ${v.latest_version} & revalidate`}
            </Button>
          ) : (
            <p className="mt-2 text-cyan-200/80">This account is already verified ({account.status}); its rules are immutable. Use a new funded account to trade the new version.</p>
          )}
        </div>
      )}
      {v && !v.profile_active && <p className="mt-3 text-xs text-purple-200">The profile has been deactivated. This account keeps its frozen rules; new deployments cannot select it.</p>}
    </div>
  );
}

"use client";

import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { FundedAccountLifecycle } from "@/types/live-trading";
import { accountTargetMetrics, fmtPct, fmtSignedPct } from "@/lib/live/target-metrics";

// Account-level funded lifecycle + protection (Phase 4). Read-only except the two explicit,
// manual confirmations; nothing here enables trading, assigns a phase or creates a broker account.

const STATUS_TONE: Record<string, string> = {
  ACTIVE: "border-emerald-400/30 bg-emerald-400/20 text-emerald-100",
  TARGET_PENDING_QUALIFICATION: "border-cyan-400/30 bg-cyan-400/20 text-cyan-100",
  PASS_READY: "border-lime-400/30 bg-lime-400/20 text-lime-100",
  TARGET_REACHED: "border-lime-400/30 bg-lime-400/20 text-lime-100",
  OFFICIALLY_CONFIRMED_PASS: "border-emerald-400/30 bg-emerald-400/20 text-emerald-100",
  PHASE_TRANSITION_PENDING: "border-emerald-400/30 bg-emerald-400/20 text-emerald-100",
  DAY_PAUSED: "border-yellow-400/30 bg-yellow-400/20 text-yellow-100",
  LOCKED: "border-orange-400/30 bg-orange-400/20 text-orange-100",
  BREACHED: "border-red-400/30 bg-red-400/20 text-red-100",
  VERIFIED_FLAT: "border-emerald-400/30 bg-emerald-400/20 text-emerald-100",
  IN_PROGRESS: "border-cyan-400/30 bg-cyan-400/20 text-cyan-100",
  PENDING: "border-cyan-400/30 bg-cyan-400/20 text-cyan-100",
  MANUAL_ACTION_REQUIRED: "border-red-400/30 bg-red-400/20 text-red-100",
  UNSUPPORTED: "border-red-400/30 bg-red-400/20 text-red-100",
};

function Tone({ value }: { value?: string | null }) {
  return <Badge className={STATUS_TONE[value || ""] || "border-purple-300/30 bg-purple-400/20 text-purple-100"}>{value || "—"}</Badge>;
}

function Cell({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0 rounded-xl border border-white/10 bg-white/5 p-3">
      <p className="text-xs text-purple-300">{label}</p>
      <p className="mt-1 break-words text-sm font-semibold text-white [overflow-wrap:anywhere]">{value}</p>
    </div>
  );
}

const money = (v?: string | null, ccy?: string | null) => (v === null || v === undefined || v === "" ? "—" : `${Number(v).toLocaleString(undefined, { maximumFractionDigits: 2 })}${ccy ? ` ${ccy}` : ""}`);
const when = (v?: string | null) => (v ? new Date(v).toLocaleString() : "—");

export function FundedAccountProtectionPanel({ deploymentId, account, currency, onUpdated }: {
  deploymentId: string;
  account: FundedAccountLifecycle;
  currency?: string | null;
  onUpdated?: () => void;
}) {
  const { showToast } = useToast();
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const p = account.protection;
  const q = account.qualification;
  const t = account.target;
  const tm = accountTargetMetrics(account);

  async function run(kind: "confirm" | "transition") {
    const text = kind === "confirm"
      ? "Confirm that the prop firm has OFFICIALLY passed this phase (checked in the firm portal)? This changes nothing else."
      : "Mark this account as moving to the next phase? You will add the new broker account and select its profile/phase manually; nothing is created or enabled automatically.";
    if (!window.confirm(text)) return;
    setBusy(true);
    try {
      if (kind === "confirm") await liveTradingApi.confirmFundedOfficialPass(deploymentId, note);
      else await liveTradingApi.startFundedPhaseTransition(deploymentId);
      showToast(kind === "confirm" ? "Official pass confirmed" : "Phase transition pending", "success");
      onUpdated?.();
    } catch (err: any) {
      showToast(err?.response?.data?.detail || err?.message || "Request failed", "error");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mt-5 rounded-2xl border border-white/10 bg-slate-950/30 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-base font-bold text-white">Funded Account Lifecycle</h3>
        <Tone value={account.status} />
        <Badge className={account.entries_allowed ? "border-emerald-400/30 bg-emerald-400/20 text-emerald-100" : "border-red-400/30 bg-red-400/20 text-red-100"}>
          {account.entries_allowed ? "Entries allowed" : "Entries blocked"}
        </Badge>
      </div>
      {account.lock_reason && !account.entries_allowed && (
        <p className="mt-3 rounded-xl border border-orange-400/20 bg-orange-500/10 p-3 text-xs text-orange-100">Lock reason: {account.lock_reason}</p>
      )}
      {account.breach && (
        <p className="mt-3 rounded-xl border border-red-400/20 bg-red-500/10 p-3 text-xs text-red-100">
          Breach: {account.breach.rule} — measured {account.breach.metric?.toLowerCase()} {money(account.breach.measured_value, currency)} vs floor {money(account.breach.threshold, currency)} at {when(account.breach.at)}. Permanent for this phase.
        </p>
      )}

      <div className="mt-4 grid grid-cols-2 gap-3 md:grid-cols-4">
        <Cell label="Target" value={!t?.required ? "Not required" : t.evaluable ? `${money(t.value, currency)} (${t.metric})` : `Undefined: ${t.issue}`} />
        <Cell label="Target Progress" value={!t?.required ? "Not required" : fmtPct(tm.progressPct)} />
        <Cell label="Account Return" value={fmtSignedPct(tm.accountReturnPct)} />
        <Cell label="Profit Required to Target" value={!t?.required || tm.profitRequired === null ? "—" : money(String(tm.profitRequired.toFixed(2)), currency)} />
        <Cell label="Qualification" value={!q ? "UNVERIFIED" : q.status === "UNVERIFIED" || q.history_verified === false
          ? `${q.required_days ?? q.minimum_trading_days ?? "—"} ${q.mode === "MIN_PROFIT_DAY" ? "qualifying" : "trading"} days required · progress UNVERIFIED${q.issue ? ` · ${q.issue}` : ""}`
          : q.evaluable ? `${q.days_completed}/${q.minimum_trading_days} ${q.mode === "MIN_PROFIT_DAY" ? "qualifying" : "trading"} days${q.met ? " ✓" : ""}` : `Undefined: ${q.issue}`} />
        <Cell label="Target Reached" value={when(t?.reached_at)} />
        <Cell label="Daily Floor" value={`${money(account.daily?.floor, currency)} · ${account.daily?.drawdown_mode || "—"}`} />
        <Cell label="Max DD Floor" value={`${money(account.max_drawdown?.floor, currency)} · ${account.max_drawdown?.mode || "—"}`} />
        <Cell label="Verified Equity" value={money(account.verified?.equity, currency)} />
        <Cell label="Verified At" value={when(account.verified?.broker_snapshot_at)} />
      </div>

      {p && (
        <div className="mt-4 rounded-xl border border-white/10 bg-white/5 p-3">
          <div className="flex flex-wrap items-center gap-2 text-sm text-white">
            <span className="font-semibold">Protection</span><Tone value={p.status} />
            <span className="text-xs text-purple-200">trigger {p.trigger} · origin {p.origin} · {p.provider_code || "—"} · cycles {p.cycles}</span>
          </div>
          <div className="mt-3 grid grid-cols-2 gap-3 md:grid-cols-4">
            <Cell label="Open Positions" value={String(p.positions_open ?? "—")} />
            <Cell label="Pending Entry Orders" value={String(p.entry_orders_open ?? "—")} />
            <Cell label="SL/TP / Leftover Orders" value={String(p.protective_orders_open ?? "—")} />
            <Cell label="Flat Verified" value={p.flat_verified_at ? when(p.flat_verified_at) : "Not yet"} />
          </div>
          {p.manual_reason && p.status !== "VERIFIED_FLAT" && <p className="mt-3 rounded-xl border border-red-400/20 bg-red-500/10 p-3 text-xs text-red-100">Manual intervention: {p.manual_reason}</p>}
          {p.last_error && <p className="mt-2 text-xs text-yellow-200">Last error: {p.last_error}{p.next_attempt_at ? ` · next retry ${when(p.next_attempt_at)}` : ""}</p>}
          {p.actions.length > 0 && (
            <div className="mt-3 overflow-x-auto">
              <table className="w-full text-left text-xs text-purple-100">
                <thead className="text-purple-300"><tr><th className="py-1 pr-3">Action</th><th className="pr-3">Broker ref</th><th className="pr-3">Class</th><th className="pr-3">Status</th><th className="pr-3">Attempts</th><th>Error</th></tr></thead>
                <tbody>
                  {p.actions.map((a) => (
                    <tr key={`${a.type}:${a.broker_ref}`} className="border-t border-white/5">
                      <td className="py-1 pr-3">{a.type === "CLOSE_POSITION" ? "Close position" : "Cancel order"}</td>
                      <td className="pr-3">{a.broker_ref}</td><td className="pr-3">{a.order_class || "—"}</td>
                      <td className="pr-3"><Tone value={a.status} /></td><td className="pr-3">{a.attempts}</td>
                      <td className="max-w-xs truncate" title={a.last_error || ""}>{a.last_error || "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {(account.can_confirm_official_pass || account.can_start_phase_transition || account.official_pass?.confirmed_at) && (
        <div className="mt-4 rounded-xl border border-emerald-400/20 bg-emerald-500/5 p-3 text-xs text-emerald-100">
          <p>PASS_READY / TARGET_REACHED is a calculation, not the firm&apos;s decision. Check the firm portal, then confirm here. Next phase: add the new broker account, select its profile and phase, review, and start it yourself.</p>
          {account.official_pass?.confirmed_at && <p className="mt-2">Official pass confirmed {when(account.official_pass.confirmed_at)}{account.official_pass.phase_transition_pending_at ? ` · transition pending since ${when(account.official_pass.phase_transition_pending_at)}` : ""}</p>}
          {account.can_confirm_official_pass && (
            <div className="mt-3 flex flex-wrap items-center gap-2">
              <input value={note} onChange={(e) => setNote(e.target.value)} maxLength={500} placeholder="Optional note (e.g. firm confirmation reference)"
                className="h-9 min-w-[240px] flex-1 rounded-lg border border-white/10 bg-slate-950/40 px-3 text-xs text-white" />
              <button type="button" disabled={busy} onClick={() => run("confirm")} className="h-9 rounded-full border border-emerald-400/40 bg-emerald-400/10 px-4 font-semibold disabled:opacity-40">Confirm official pass</button>
            </div>
          )}
          {account.can_start_phase_transition && (
            <button type="button" disabled={busy} onClick={() => run("transition")} className="mt-3 h-9 rounded-full border border-emerald-400/40 bg-emerald-400/10 px-4 font-semibold disabled:opacity-40">Start next-phase setup</button>
          )}
        </div>
      )}
    </div>
  );
}

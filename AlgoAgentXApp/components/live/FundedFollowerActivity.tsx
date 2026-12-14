"use client";

import { GlassCard } from "@/components/ui/GlassCard";
import { Badge } from "@/components/ui/badge";
import { fmtPctFraction, followerRiskLabel } from "@/lib/live/follower-drafts";
import type { FundedCopyDispatch, FundedFollower } from "@/types/live-trading";

// Every follower account of this primary deployment and what each one did with each signal.

const STATUS_STYLE: Record<string, string> = {
  SUBMITTED: "border-emerald-400/30 bg-emerald-400/15 text-emerald-100",
  UNKNOWN: "border-amber-400/30 bg-amber-400/15 text-amber-100",
  RETRY: "border-amber-400/30 bg-amber-400/15 text-amber-100",
  REJECTED: "border-red-400/30 bg-red-400/15 text-red-100",
  FAILED: "border-red-400/30 bg-red-400/15 text-red-100",
};
const NEUTRAL = "border-white/15 bg-white/10 text-purple-100";

function amount(value: string | number | null | undefined, currency?: string | null): string {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  return Number.isFinite(n) ? `${n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${currency ? ` ${currency}` : ""}` : "—";
}

function time(value?: string | null): string {
  return value ? new Date(value).toLocaleString() : "—";
}

export function followerState(f: FundedFollower): { label: string; style: string } {
  if (!f.enabled) return { label: "Removed · position open", style: NEUTRAL };
  if (!f.eligible) return { label: "Blocked", style: STATUS_STYLE.REJECTED };
  if (f.verification_pending) return { label: "Verifying", style: STATUS_STYLE.UNKNOWN };
  return { label: f.account_status || "Ready", style: STATUS_STYLE.SUBMITTED };
}

export function FundedFollowerActivity({ followers, dispatches }: { followers: FundedFollower[]; dispatches: FundedCopyDispatch[] }) {
  if (!followers.length && !dispatches.length) return null;
  const currencyOf = new Map(followers.map((f) => [f.broker_account_id, f.currency]));
  return (
    <GlassCard className="mb-6 p-6" hoverEffect={false}>
      <h2 className="text-xl font-bold text-white">Follower Accounts ({followers.filter((f) => f.enabled).length})</h2>
      <p className="mt-1 text-sm text-purple-200">Every account receives this deployment&apos;s signals and trades them with its own funded rules, risk and lot size. One account&apos;s result never affects another.</p>

      {followers.length > 0 && (
        <div className="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {followers.map((f) => {
            const state = followerState(f);
            return (
              <div key={f.id} className="rounded-xl border border-white/10 bg-white/[0.04] p-4 text-sm text-purple-50">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0"><strong className="block truncate">{f.broker_label || "Follower account"}</strong><span className="text-xs text-purple-200">{[f.provider, f.mode].filter(Boolean).join(" · ")}</span></div>
                  <Badge className={state.style}>{state.label}</Badge>
                </div>
                <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-2 text-xs">
                  {([
                    ["Profile", `${f.profile_name || "—"}${f.phase_number ? ` · Phase ${f.phase_number}` : ""}`],
                    ["Risk", followerRiskLabel(f.risk_mode, f.fixed_risk_pct)],
                    ["Balance", amount(f.balance, f.currency)],
                    ["Equity", amount(f.equity, f.currency)],
                    ["Daily floor", amount(f.daily_floor, f.currency)],
                    ["Max loss floor", amount(f.max_loss_floor, f.currency)],
                    ["Open positions", String(f.open_positions ?? 0)],
                    ["Open P&L", amount(f.open_pnl, f.currency)],
                    ["Closed P&L today", amount(f.day_realized_pnl, f.currency)],
                  ] as const).map(([label, value]) => <div key={label} className="min-w-0"><dt className="text-purple-300/80">{label}</dt><dd className="truncate" title={value}>{value}</dd></div>)}
                </dl>
                {f.enabled && f.reasons.length > 0 && <p className="mt-3 text-xs text-amber-100">{f.reasons.join(" · ")}</p>}
              </div>
            );
          })}
        </div>
      )}

      <h3 className="mb-2 mt-6 text-sm font-bold uppercase tracking-wide text-purple-200">Follower Orders and Positions</h3>
      {dispatches.length === 0 ? <p className="rounded-xl border border-white/10 bg-white/5 p-4 text-sm text-purple-200">No signal has been sent to a follower account yet.</p> : (
        <>
          <p className="mb-2 text-xs text-purple-200">UNKNOWN means the broker may have received the order. It is checked against the broker and never sent again.</p>
          <div className="responsive-table-wrapper max-h-[420px] overflow-auto">
            <table className="w-full min-w-[1360px] text-left text-sm">
              <thead className="sticky top-0 bg-purple-950 text-purple-200">
                <tr><th className="p-3">Time</th><th>Account</th><th>Broker</th><th>Signal</th><th>Risk Mode</th><th>Actual Risk</th><th>Lots</th><th>Status</th><th>Broker Order ID</th><th>Position ID</th><th>Position</th><th>P&amp;L</th><th>Reason</th></tr>
              </thead>
              <tbody className="divide-y divide-white/10">
                {dispatches.map((d) => {
                  const currency = currencyOf.get(d.broker_account_id || "");
                  return (
                    <tr key={d.id} className="text-purple-50">
                      <td className="p-3">{time(d.created_at)}</td>
                      <td>{d.broker_label || "Removed account"}</td>
                      <td>{[d.provider, d.mode].filter(Boolean).join(" · ") || "—"}</td>
                      <td>{[d.signal_type, d.symbol].filter(Boolean).join(" ")}</td>
                      <td>{d.risk_mode ? `${d.risk_mode}${d.risk_tier ? ` (${d.risk_tier})` : ""}` : "—"}</td>
                      <td>{d.risk_pct ? `${fmtPctFraction(d.risk_pct)} · ${amount(d.risk_amount, currency)}` : "—"}</td>
                      <td>{d.quantity ? String(Number(d.quantity)) : "—"}</td>
                      <td><Badge className={STATUS_STYLE[d.status] || NEUTRAL}>{d.status}</Badge>{d.order_status ? <span className="ml-2 text-xs text-purple-200">{d.order_status}</span> : null}</td>
                      <td>{d.broker_order_id || "—"}</td>
                      <td>{d.broker_position_id || "—"}</td>
                      <td>{d.position_status || "—"}</td>
                      <td>{amount(d.pnl, currency)}</td>
                      <td className="max-w-[320px] truncate" title={d.reason || undefined}>{d.reason || "—"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
    </GlassCard>
  );
}

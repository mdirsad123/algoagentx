"use client";

import { useEffect, useState } from "react";
import { Activity, AlertTriangle, RefreshCw, ShieldAlert } from "lucide-react";
import { Button } from "@/components/ui/button";
import { GlassCard } from "@/components/ui/GlassCard";
import { liveTradingApi } from "@/lib/api/live-trading";
import { formatDateTimeIST } from "@/lib/timezone";
import type { TradingOperationsOverview as Overview } from "@/types/live-trading";

// Every value shown here comes from GET /admin/live/operations-overview, which reads existing
// monitoring tables and worker heartbeats. A source that cannot be read is shown as unavailable.

const ms = (value: number | null | undefined) => (value === null || value === undefined ? "No samples" : `${Math.round(value)} ms`);

function Stat({ label, value, tone }: { label: string; value: React.ReactNode; tone?: "bad" | "warn" | "good" }) {
  const color = tone === "bad" ? "text-red-300" : tone === "warn" ? "text-yellow-200" : tone === "good" ? "text-emerald-200" : "text-white";
  return (
    <div className="rounded-xl border border-white/10 bg-white/5 p-3">
      <div className="text-xs text-purple-200">{label}</div>
      <div className={`mt-1 text-lg font-semibold ${color}`}>{value}</div>
    </div>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div>
      <h3 className="mb-2 text-sm font-semibold uppercase tracking-wide text-purple-200">{title}</h3>
      <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">{children}</div>
    </div>
  );
}

export function TradingOperationsOverview() {
  const [data, setData] = useState<Overview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const load = async () => {
    try {
      setLoading(true);
      setError(null);
      setData(await liveTradingApi.getTradingOperationsOverview());
    } catch (err: any) {
      setError(err?.message || "Trading operations overview could not be loaded.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { load(); }, []);

  const ks = data?.kill_switch;
  const workers = data?.runner_health.workers;

  return (
    <GlassCard className="mb-6 p-6" hoverEffect={false}>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2 text-xl font-bold text-white"><Activity className="h-5 w-5" />Trading Operations Overview</div>
        <div className="flex items-center gap-3 text-xs text-purple-200">
          {data && <span>Updated {formatDateTimeIST(data.generated_at)}</span>}
          <Button onClick={load} disabled={loading} variant="outline" className="gap-2 border-white/10 bg-white/5 text-white hover:bg-white/10"><RefreshCw className="h-4 w-4" />Refresh</Button>
        </div>
      </div>

      {error && <div className="rounded-xl border border-red-400/30 bg-red-500/10 p-4 text-sm text-red-100">{error}</div>}
      {!data && !error && <div className="text-sm text-purple-100">Loading operations data...</div>}

      {data && (
        <div className="space-y-5">
          <div className={`flex items-center gap-3 rounded-xl border p-3 text-sm ${!ks?.verified ? "border-yellow-400/40 bg-yellow-500/10 text-yellow-50" : ks.active ? "border-red-400/40 bg-red-500/15 text-red-50" : "border-emerald-400/30 bg-emerald-500/10 text-emerald-50"}`}>
            <ShieldAlert className="h-4 w-4" />
            {!ks?.verified ? (ks?.reason || "Kill switch state could not be verified; new orders are blocked.")
              : ks.active ? "Global kill switch is ACTIVE: new orders and copy submissions are blocked. Existing positions stay open and monitored."
              : "Global kill switch is off. New orders follow the normal safety checks."}
          </div>

          <Section title="Deployments">
            <Stat label="Active (running)" value={data.deployments.active} tone="good" />
            <Stat label="Active DEMO" value={data.deployments.active_demo} />
            <Stat label="Active LIVE" value={data.deployments.active_live} />
            <Stat label="Active funded" value={data.deployments.active_funded} />
            <Stat label="Paused" value={data.deployments.paused} />
            <Stat label="Error" value={data.deployments.error} tone={data.deployments.error ? "bad" : undefined} />
          </Section>

          <Section title="Brokers and positions">
            <Stat label="Broker accounts" value={data.brokers.total} />
            <Stat label="Connected" value={data.brokers.connected} tone="good" />
            <Stat label="Not connected" value={data.brokers.not_connected} tone={data.brokers.not_connected ? "warn" : undefined} />
            <Stat label="Used by running, not connected" value={data.brokers.used_by_running_not_connected} tone={data.brokers.used_by_running_not_connected ? "bad" : undefined} />
            <Stat label="Open positions" value={data.positions.open} />
            <Stat label="Unrealized PnL" value={data.positions.unrealized_pnl.toFixed(2)} />
          </Section>

          <Section title={`Orders (last ${data.orders.window_hours}h)`}>
            <Stat label="Successful" value={data.orders.successful} tone="good" />
            <Stat label="Pending" value={data.orders.pending} />
            <Stat label="Failed" value={data.orders.failed} tone={data.orders.failed ? "bad" : undefined} />
            <Stat label="Rejected" value={data.orders.rejected} tone={data.orders.rejected ? "warn" : undefined} />
            <Stat label="Awaiting broker confirmation" value={data.orders.pending_confirmations.awaiting_broker_confirmation} />
            <Stat label="Unconfirmed over 5 min" value={data.orders.pending_confirmations.older_than_5m} tone={data.orders.pending_confirmations.older_than_5m ? "bad" : undefined} />
          </Section>

          <Section title="Runner health and latency">
            <Stat label="Auto runners on" value={data.runner_health.runner_enabled} />
            <Stat label={`Runner stale (>${data.runner_health.stale_after_seconds}s)`} value={data.runner_health.runner_stale} tone={data.runner_health.runner_stale ? "bad" : undefined} />
            <Stat label="Runner errors" value={data.runner_health.runner_errors} tone={data.runner_health.runner_errors ? "warn" : undefined} />
            <Stat label="Broker sync errors" value={data.runner_health.sync_errors} tone={data.runner_health.sync_errors ? "warn" : undefined} />
            <Stat label={`Exec → broker accept p95 (${data.execution_latency.samples} samples)`} value={ms(data.execution_latency.execution_to_broker_accept_ms.p95)} />
            <Stat label="Candle close → accept p95" value={ms(data.execution_latency.candle_close_to_broker_accept_ms.p95)} />
          </Section>

          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <div className="rounded-xl border border-white/10 bg-white/5 p-4 text-sm text-purple-100">
              <div className="mb-2 font-semibold text-white">Worker heartbeats</div>
              {!workers?.available ? (
                <div className="text-yellow-200">{workers?.reason || "Worker heartbeats are unavailable."}</div>
              ) : (
                <ul className="space-y-1">
                  {Object.entries(workers.roles).map(([role, info]) => (
                    <li key={role} className="flex justify-between gap-3">
                      <span>{role}</span>
                      <span className={info.reporting ? "text-emerald-200" : "text-red-300"}>{info.reporting ? `Reporting ${info.heartbeat_at ? formatDateTimeIST(info.heartbeat_at) : ""}` : "No heartbeat"}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <div className="rounded-xl border border-white/10 bg-white/5 p-4 text-sm text-purple-100">
              <div className="mb-2 font-semibold text-white">Copy trading (last {data.copy_trading.window_hours}h)</div>
              <div>Platform copy trading: {data.copy_trading.platform_enabled ? "enabled" : "disabled"} · Deployments with copy on: {data.copy_trading.deployments_enabled}</div>
              <div>Account results: {data.copy_trading.account_results} · Failures: <span className={data.copy_trading.failures ? "text-red-300" : ""}>{data.copy_trading.failures}</span></div>
              {data.copy_trading.recent_failures.length > 0 && (
                <ul className="mt-2 space-y-1">
                  {data.copy_trading.recent_failures.map((f, i) => (
                    <li key={i} className="flex gap-2 text-xs"><AlertTriangle className="h-3 w-3 shrink-0 text-red-300" />{formatDateTimeIST(f.created_at)} · {f.event_type}: {f.message}</li>
                  ))}
                </ul>
              )}
            </div>
          </div>

          <div className="rounded-xl border border-white/10 bg-white/5 p-4 text-sm text-purple-100">
            <div className="mb-2 font-semibold text-white">Risk controls enforced by the execution engine</div>
            <div className="grid grid-cols-1 gap-1 md:grid-cols-2">
              {data.risk_controls.map((c) => (
                <div key={c.key} className="flex justify-between gap-3">
                  <span>{c.label} <span className="text-xs text-purple-300">({c.scope})</span></span>
                  <span className={c.supported ? "text-right text-emerald-200" : "text-right text-purple-300"}>{c.supported ? c.hard_limit : "Not supported by the engine"}</span>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </GlassCard>
  );
}

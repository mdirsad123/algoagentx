"use client"

import { useCallback, useEffect, useState } from "react"
import { AlertTriangle, RefreshCw } from "lucide-react"
import { PageHeader } from "@/components/ui/PageHeader"
import { adminApi, type PlatformOperationsSnapshot, type PlatformSection, type PlatformStatus } from "@/lib/api/admin"
import { formatDateTimeIST } from "@/lib/timezone"

// Read-only platform monitoring (AC-6). Every value comes from the backend snapshot; a source that
// could not be read is shown as "unavailable", never as healthy. No restart or command actions.

const REFRESH_MS = 30_000

const STATUS_STYLE: Record<PlatformStatus, string> = {
  healthy: "bg-emerald-500/15 text-emerald-300",
  degraded: "bg-amber-500/15 text-amber-200",
  stale: "bg-orange-500/15 text-orange-200",
  not_reporting: "bg-rose-500/15 text-rose-300",
  unhealthy: "bg-rose-500/20 text-rose-200",
  unavailable: "bg-slate-500/25 text-slate-200",
  not_configured: "bg-slate-500/15 text-slate-300",
  not_deployed: "bg-slate-500/10 text-slate-400",
}

const when = (value?: string | null) => (value ? formatDateTimeIST(value) : "—")
const pct = (value?: number | null) => (value === null || value === undefined ? "—" : `${value}%`)
const gb = (bytes?: number | null) => (bytes ? `${(bytes / 1024 ** 3).toFixed(1)} GB` : "—")

function Badge({ status }: { status?: PlatformStatus | string }) {
  const key = (status || "unavailable") as PlatformStatus
  return (
    <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${STATUS_STYLE[key] || STATUS_STYLE.unavailable}`}>
      {String(key).replace(/_/g, " ")}
    </span>
  )
}

function Row({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex justify-between gap-3">
      <span className="text-purple-200/80">{label}</span>
      <span className="text-right">{value}</span>
    </div>
  )
}

function Card({ title, section, children }: { title: string; section?: PlatformSection; children?: React.ReactNode }) {
  return (
    <div className="rounded-2xl border border-white/10 bg-slate-950/40 p-4">
      <div className="mb-2 flex items-center justify-between gap-2">
        <span className="text-xs font-semibold uppercase tracking-wide text-purple-200/80">{title}</span>
        <Badge status={section?.status} />
      </div>
      <div className="space-y-1 text-sm text-white">
        {section?.error ? <Row label="Error" value={<span className="text-rose-300">{section.error}</span>} /> : null}
        {children}
        {section?.note ? <div className="pt-1 text-xs text-purple-200/50">{section.note}</div> : null}
        <div className="pt-1 text-xs text-purple-200/50">Checked {when(section?.checked_at)}</div>
      </div>
    </div>
  )
}

export default function PlatformOperationsPage() {
  const [data, setData] = useState<PlatformOperationsSnapshot | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const load = useCallback(async () => {
    try {
      setLoading(true)
      setData(await adminApi.getPlatformOperations())
      setError(null)
    } catch (err: any) {
      // Keep the last snapshot visible but flag that it is no longer current.
      setError(err?.response?.data?.detail || err?.message || "Platform status could not be loaded")
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    load()
    const timer = setInterval(load, REFRESH_MS)
    return () => clearInterval(timer)
  }, [load])

  const refresh = (
    <button onClick={load} disabled={loading} className="inline-flex items-center gap-1 rounded-lg border border-white/10 px-3 py-1.5 text-sm text-white hover:bg-white/10 disabled:opacity-50">
      <RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} />Refresh
    </button>
  )

  return (
    <div className="space-y-4 p-4 md:p-6">
      <PageHeader title="Platform Operations" subtitle="Read-only health of the API, database, Redis, workers, jobs, AI, market data and email" actions={refresh} />

      {error ? (
        <div className="rounded-xl border border-rose-400/20 bg-rose-500/10 p-3 text-sm text-rose-200">
          {String(error)}{data ? ` · showing the snapshot from ${when(data.generated_at)}` : ""}
        </div>
      ) : null}
      {!data ? (!error ? <div className="text-sm text-purple-200">Loading platform status...</div> : null) : (
        <>
          <div className="flex flex-wrap items-center gap-3 rounded-2xl border border-white/10 bg-slate-950/40 p-4 text-sm text-white">
            <span className="text-purple-200/80">Overall</span>
            <Badge status={data.overall} />
            <span className="text-xs text-purple-200/60">Snapshot {when(data.generated_at)} · auto-refresh every 30s</span>
          </div>

          {data.alerts.length ? (
            <div className="space-y-1 rounded-2xl border border-amber-400/20 bg-amber-500/10 p-4 text-sm">
              {data.alerts.map((a) => (
                <div key={a.key} className={a.severity === "critical" ? "text-rose-200" : "text-amber-100"}>
                  <AlertTriangle className="mr-1 inline h-4 w-4" />{a.title}: {a.message}
                </div>
              ))}
              <div className="text-xs text-purple-200/60">Admins are notified once per condition per cooldown by the alert worker.</div>
            </div>
          ) : null}

          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            <Card title="API" section={data.api}>
              <Row label="Snapshot time" value={`${data.api.response_ms ?? "—"} ms`} />
            </Card>
            <Card title="PostgreSQL" section={data.database}>
              <Row label="Query latency" value={data.database.latency_ms !== undefined ? `${data.database.latency_ms} ms` : "—"} />
            </Card>
            <Card title="Redis" section={data.redis}>
              <Row label="Ping latency" value={data.redis.latency_ms !== undefined ? `${data.redis.latency_ms} ms` : "—"} />
              <Row label="Memory used" value={data.redis.used_memory_human || "—"} />
              <Row label="Max memory" value={data.redis.max_memory_bytes ? gb(data.redis.max_memory_bytes) : "no limit"} />
            </Card>
            <Card title="Jobs" section={data.jobs}>
              <Row label="Pending / running" value={`${data.jobs.pending ?? "—"} / ${data.jobs.running ?? "—"}`} />
              <Row label="Retrying" value={data.jobs.retrying ?? "—"} />
              <Row label="Failed (1h / 24h)" value={`${data.jobs.failed_last_hour ?? "—"} / ${data.jobs.failed_last_24h ?? "—"}`} />
              <Row label="Retry failures (24h)" value={data.jobs.retry_failures_last_24h ?? "—"} />
              <Row label="Stuck running" value={data.jobs.stale_running ?? "—"} />
            </Card>
            <Card title="Queues" section={data.queues}>
              {Object.entries(data.queues.queues || {}).map(([q, depth]) => (
                <Row key={q} label={q} value={<span className={(data.queues.backlogged || []).includes(q) ? "text-amber-200" : ""}>{depth}</span>} />
              ))}
            </Card>
            <Card title="AI providers" section={data.ai}>
              {(data.ai.providers || []).map((p: any) => (
                <Row key={p.name} label={`${p.name}${p.default_primary ? " (primary)" : ""}`} value={p.configured ? p.model : "not configured"} />
              ))}
              <Row label="Last hour ok / failed" value={`${data.ai.last_hour?.success ?? "—"} / ${data.ai.last_hour?.failed ?? "—"}`} />
              {(data.ai.recent_errors || []).slice(0, 5).map((e: any, i: number) => (
                <div key={i} className="text-xs text-rose-200/80">{when(e.at)} · {e.provider} · {e.feature} · {e.error_kind || "error"}</div>
              ))}
            </Card>
            <Card title="Market data sync" section={data.market_data}>
              <Row label="Last successful sync" value={when(data.market_data.last_successful_sync_at)} />
              <Row label="Last failed sync" value={when(data.market_data.last_failed_sync_at)} />
              <Row label="Failing / enabled feeds" value={`${data.market_data.failing_feeds ?? "—"} / ${data.market_data.enabled_feeds ?? "—"}`} />
            </Card>
            <Card title="Email delivery" section={data.email}>
              <Row label="Enabled" value={data.email.enabled ? "Yes" : "No"} />
              <Row label="Failures (24h)" value={data.email.failures_last_24h ?? "—"} />
              <Row label="Sent (24h)" value={data.email.sent_last_24h ?? "—"} />
              <Row label="Last failure" value={when(data.email.last_failure_at)} />
            </Card>
            <Card title="Server (API container)" section={data.server}>
              <Row label="Disk used" value={`${pct(data.server.disk?.used_pct)} of ${gb(data.server.disk?.total_bytes)}`} />
              <Row label="Memory used" value={data.server.memory?.used_pct !== undefined ? `${pct(data.server.memory.used_pct)} of ${gb(data.server.memory.total_bytes)}` : "unavailable"} />
              <Row label="Load average" value={data.server.load_average ? data.server.load_average.join(" / ") : "—"} />
            </Card>
          </div>

          <div className="rounded-2xl border border-white/10 bg-slate-950/40 p-4">
            <div className="mb-2 flex items-center justify-between">
              <span className="text-xs font-semibold uppercase tracking-wide text-purple-200/80">Workers</span>
              <Badge status={data.workers.status} />
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm text-white">
                <thead className="text-xs text-purple-200/70">
                  <tr><th className="py-1 pr-3">Worker</th><th className="pr-3">Source</th><th className="pr-3">Status</th><th className="pr-3">Ping</th><th className="pr-3">Last heartbeat</th><th>Checked</th></tr>
                </thead>
                <tbody>
                  {data.workers.workers.map((w) => (
                    <tr key={`${w.kind}:${w.name}`} className="border-t border-white/5">
                      <td className="py-1 pr-3">{w.name}</td>
                      <td className="pr-3 text-purple-200/70">{w.source}</td>
                      <td className="pr-3"><Badge status={w.status} /></td>
                      <td className="pr-3">{w.responding ? "answered" : "—"}</td>
                      <td className="pr-3">{when(w.last_heartbeat_at)}</td>
                      <td className="text-purple-200/60">{when(w.checked_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="pt-2 text-xs text-purple-200/50">
              Ping {data.workers.ping_available ? "available" : "unavailable"} · heartbeats {data.workers.heartbeats_available ? "available" : "unavailable"}
              {data.workers.not_observable?.length ? ` · not observable: ${data.workers.not_observable.join(", ")}` : ""}
              {" "}· A worker is healthy when either its ping answers or its heartbeat is fresh; stale = heartbeat older than its TTL; not reporting = no heartbeat and no ping reply; not deployed = this environment does not run the worker (not counted or alerted).
            </div>
          </div>
        </>
      )}
    </div>
  )
}

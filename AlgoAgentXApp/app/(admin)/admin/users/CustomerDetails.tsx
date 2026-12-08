"use client"

import { useEffect, useState } from "react"
import { RefreshCw } from "lucide-react"
import { adminApi, type AdminUserOverview } from "@/lib/api/admin"
import { formatDateTimeIST } from "@/lib/timezone"

// Read-only customer overview. Credits, subscriptions and feature access are changed only through
// the existing audited actions (Credits dialog, Pricing/Subscriptions, Feature Access dialog).

const when = (value?: string | null) => (value ? formatDateTimeIST(value) : "—")

const STATE_STYLE: Record<string, string> = {
  available: "bg-emerald-500/15 text-emerald-300",
  upgrade_required: "bg-amber-500/15 text-amber-200",
  access_restricted: "bg-rose-500/15 text-rose-300",
  unavailable: "bg-slate-500/20 text-slate-300",
}

function Card({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="rounded-2xl border border-white/10 bg-slate-950/40 p-4">
      <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-purple-200/80">{title}</div>
      <div className="space-y-1 text-sm text-white">{children}</div>
    </div>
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

function List<T>({ items, empty, render }: { items: T[]; empty: string; render: (item: T) => React.ReactNode }) {
  if (!items.length) return <div className="text-xs text-purple-200/60">{empty}</div>
  return <ul className="max-h-48 space-y-1 overflow-y-auto text-xs">{items.map(render)}</ul>
}

export default function CustomerDetails({ userId }: { userId: string }) {
  const [data, setData] = useState<AdminUserOverview | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const load = async () => {
    try {
      setLoading(true)
      setError(null)
      setData(await adminApi.getUserOverview(userId))
    } catch (err: any) {
      setError(err?.response?.data?.detail || err?.message || "Unable to load customer details")
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { load() }, [userId])

  if (error) return <div className="rounded-xl border border-rose-400/20 bg-rose-500/10 p-3 text-sm text-rose-200">{String(error)}</div>
  if (!data) return <div className="p-3 text-sm text-purple-200">Loading customer details...</div>

  const { account, subscription, credits, backtests, ai, feature_access, support } = data
  const aiLabel: Record<string, string> = { backtest_ai_analysis: "Backtest AI", support_ai: "AI Support" }

  return (
    <div className="space-y-4 p-2">
      <div className="flex items-center justify-between text-xs text-purple-200/70">
        <span>Read-only view · generated {when(data.generated_at)}</span>
        <button onClick={load} disabled={loading} className="inline-flex items-center gap-1 rounded-lg border border-white/10 px-2 py-1 hover:bg-white/10"><RefreshCw className="h-3 w-3" />Refresh</button>
      </div>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-4">
        <Card title="Account">
          <Row label="Status" value={account.is_active ? "Active" : "Inactive"} />
          <Row label="Email verified" value={account.email_verified ? "Yes" : "No"} />
          <Row label="Sign-in" value={account.auth_provider || "local"} />
          <Row label="Last login" value={when(account.last_login_at)} />
          <Row label="Failed logins" value={account.failed_login_count} />
          <Row label="Joined" value={when(account.created_at)} />
        </Card>

        <Card title="Subscription">
          <Row label="Plan" value={`${subscription.plan_code} · ${subscription.billing_period}`} />
          <Row label="Status" value={subscription.active ? subscription.status : subscription.lapse || subscription.status || "NONE"} />
          <Row label="Expires" value={when(subscription.end_at)} />
          <Row label="Renews" value={subscription.renews === null || subscription.renews === undefined ? "—" : subscription.renews ? "Yes" : "No"} />
          <Row label="Included credits left" value={subscription.included_credits_remaining ?? "—"} />
        </Card>

        <Card title="Usage">
          <Row label="Backtests today" value={`${backtests.standard.used_today} / ${backtests.standard.daily_limit}`} />
          <Row label="Running backtests" value={`${backtests.standard.active} / ${backtests.standard.max_concurrent}`} />
          <Row label="Funded today" value={backtests.funded.daily_limit ? `${backtests.funded.used_today ?? 0} / ${backtests.funded.daily_limit}` : `${backtests.funded.used_today ?? 0} (no limit)`} />
          <Row label="Total backtests" value={`${backtests.standard.total} standard · ${backtests.funded.total} funded`} />
          {Object.entries(ai.usage).map(([key, u]) => (
            <Row key={key} label={`${aiLabel[key] || key} (${u.limit_period || "period"})`}
              value={u.unavailable ? "Unavailable" : u.access ? `${u.used ?? 0} / ${u.limit ?? 0}` : `Not included${u.reason ? ` (${u.reason})` : ""}`} />
          ))}
        </Card>

        <Card title="Credits">
          <Row label="Balance" value={credits.balance} />
          <List items={credits.transactions} empty="No credit transactions" render={(t) => (
            <li key={t.id} className="flex justify-between gap-2">
              <span className="truncate">{when(t.created_at)} · {t.description || t.type}</span>
              <span className={(t.amount ?? 0) < 0 ? "text-rose-300" : "text-emerald-300"}>{t.amount ?? "—"}</span>
            </li>
          )} />
        </Card>
      </div>

      <Card title={`Effective feature access${feature_access.plan?.code ? ` (plan ${feature_access.plan.code})` : ""}`}>
        <div className="flex flex-wrap gap-1">
          {Object.entries(feature_access.effective_details || {}).map(([key, st]) => (
            <span key={key} title={String(st.message || st.state || "")} className={`rounded-full px-2 py-0.5 text-xs ${STATE_STYLE[String(st.state)] || STATE_STYLE.unavailable}`}>
              {key.replace(/_/g, " ")}: {String(st.state || "unknown").replace(/_/g, " ")}
            </span>
          ))}
        </div>
        <div className="text-xs text-purple-200/60">Change individual access with the Feature Access button (reason, optional expiry and history).</div>
      </Card>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
        <Card title="Recent backtests">
          <List items={backtests.standard.recent} empty="No backtests" render={(b) => (
            <li key={b.id}>{when(b.created_at)} · {b.strategy_id} · {b.timeframe} · {b.status} · {b.total_trades ?? 0} trades</li>
          )} />
        </Card>
        <Card title="Funded backtests">
          <List items={backtests.funded.recent} empty="No funded backtests" render={(b) => (
            <li key={b.id}>{when(b.created_at)} · {b.strategy_id} · {b.timeframe} · {b.status}</li>
          )} />
        </Card>
        <Card title="AI analyses">
          <List items={ai.recent_analyses} empty="No AI analyses" render={(a) => (
            <li key={a.id}>{when(a.created_at)} · {a.status}</li>
          )} />
        </Card>
        <Card title="Subscription history">
          <List items={subscription.history} empty="No subscriptions" render={(h) => (
            <li key={h.id}>{when(h.created_at)} · {h.plan_code} {h.billing_period} · {h.status} · until {when(h.end_at)}</li>
          )} />
        </Card>
        <Card title={`Support tickets (${support.total})`}>
          <List items={support.recent} empty="No support tickets" render={(t) => (
            <li key={t.id}>{when(t.created_at)} · {t.subject} · {t.status}{t.priority ? ` · ${t.priority}` : ""}</li>
          )} />
        </Card>
      </div>
    </div>
  )
}

"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { Download, Gauge, Info, Loader2, Timer, Users } from "lucide-react";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { toast } from "sonner";

import { formatMinutes, formatPct } from "@/components/admin/kb/kb-logic";
import { Denied, Empty, inputClass, Panel, selectClass, Stat } from "@/components/admin/kb/ui";
import { CATEGORY_OPTIONS, categoryLabel, cx, errorMessage, formatDate, PRIORITY_OPTIONS, STATUS_OPTIONS } from "@/components/admin/support/shared";
import { Button } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/PageHeader";
import { AdminPerformance, AnalyticsQuery, BreakdownRow, SLAPolicy, SupportAnalytics, supportAnalyticsApi } from "@/lib/api/admin-kb";
import { parseApiError } from "@/lib/api/error";

// Categorical slots validated for the dark navy surface (dataviz validator: all checks pass).
const SERIES = { created: "#338ced", resolved: "#00a888", reopened: "#e76624" };
const PRIORITIES = ["low", "medium", "high", "urgent"];
const RANGES = [7, 30, 90];

function localTz(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

export default function SupportAnalyticsPage() {
  const [query, setQuery] = useState<AnalyticsQuery>({ days: 30, tz: "UTC" });
  const [custom, setCustom] = useState({ from: "", to: "" });
  const [data, setData] = useState<SupportAnalytics | null>(null);
  const [performance, setPerformance] = useState<AdminPerformance | null>(null);
  const [loading, setLoading] = useState(true);
  const [denied, setDenied] = useState(false);
  const [exporting, setExporting] = useState(false);

  useEffect(() => setQuery((q) => ({ ...q, tz: localTz() })), []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const report = await supportAnalyticsApi.get(query);
      setData(report);
      if (report.permissions.view_performance) {
        const { status: _status, assigned_admin_id: _admin, ...perfQuery } = query;
        setPerformance(await supportAnalyticsApi.performance(perfQuery));
      } else setPerformance(null);
    } catch (err) {
      if (parseApiError(err)?.status === 403) setDenied(true);
      else toast.error(errorMessage(err, "Could not load analytics."));
    } finally {
      setLoading(false);
    }
  }, [query]);
  useEffect(() => { load(); }, [load]);

  const exportCsv = async () => {
    setExporting(true);
    try {
      const blob = await supportAnalyticsApi.exportCsv(query);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `support-analytics-${new Date().toISOString().slice(0, 10)}.csv`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      toast.error(errorMessage(err, "Export failed."));
    } finally {
      setExporting(false);
    }
  };

  const adminOptions = useMemo(() => performance?.admins.map((a) => ({ id: a.admin_id, name: a.name })) || [], [performance]);

  if (denied) {
    return (
      <div className="space-y-5">
        <PageHeader title="Support Analytics" subtitle="Ticket volume, response times and SLA" />
        <Denied title="You do not have access to support analytics" />
      </div>
    );
  }

  const set = (patch: Partial<AnalyticsQuery>) => setQuery((q) => ({ ...q, ...patch }));
  const sla = data?.cohort.sla;

  return (
    <div className="space-y-5">
      <PageHeader
        title="Support Analytics"
        subtitle="Computed from every ticket on the server (not a page of results). Aggregates only: no ticket text or internal notes."
        actions={<Button size="sm" variant="outline" onClick={exportCsv} disabled={exporting || !data}>{exporting ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Download className="mr-1 h-4 w-4" />} Export CSV</Button>}
      />

      {/* Filters: one row above the charts */}
      <div className="flex flex-wrap items-end gap-2 rounded-2xl border border-white/10 bg-white/[0.03] p-3">
        <div className="flex gap-1" role="group" aria-label="Date range">
          {RANGES.map((d) => (
            <button key={d} type="button" onClick={() => { setCustom({ from: "", to: "" }); set({ days: d, from: undefined, to: undefined }); }}
              className={cx("rounded-lg px-3 py-2 text-sm", !query.from && query.days === d ? "bg-brand-violet/80 text-white" : "bg-white/[0.05] text-purple-100/70 hover:text-white")}>
              {d}d
            </button>
          ))}
        </div>
        <label className="text-xs text-purple-100/60">From<input type="date" value={custom.from} onChange={(e) => setCustom({ ...custom, from: e.target.value })} className={cx(inputClass, "w-40")} /></label>
        <label className="text-xs text-purple-100/60">To<input type="date" value={custom.to} onChange={(e) => setCustom({ ...custom, to: e.target.value })} className={cx(inputClass, "w-40")} /></label>
        <Button size="sm" variant="outline" disabled={!custom.from || !custom.to} onClick={() => set({ from: custom.from, to: custom.to })}>Apply</Button>
        <select aria-label="Category" value={query.category || ""} onChange={(e) => set({ category: e.target.value || undefined })} className={cx(selectClass, "w-40")}>
          <option value="">All categories</option>
          {CATEGORY_OPTIONS.map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}
        </select>
        <select aria-label="Priority" value={query.priority || ""} onChange={(e) => set({ priority: e.target.value || undefined })} className={cx(selectClass, "w-36")}>
          <option value="">All priorities</option>
          {PRIORITY_OPTIONS.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
        </select>
        <select aria-label="Status" value={query.status || ""} onChange={(e) => set({ status: e.target.value || undefined })} className={cx(selectClass, "w-36")}>
          <option value="">All statuses</option>
          {STATUS_OPTIONS.map((s) => <option key={s.value} value={s.value}>{s.label}</option>)}
        </select>
        <select aria-label="Assigned admin" value={query.assigned_admin_id || ""} onChange={(e) => set({ assigned_admin_id: e.target.value || undefined })} className={cx(selectClass, "w-44")}>
          <option value="">Any assignee</option>
          <option value="unassigned">Unassigned</option>
          {adminOptions.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
        </select>
        {loading && <Loader2 className="mb-2.5 h-4 w-4 animate-spin text-purple-100/60" />}
      </div>

      {!data ? null : (
        <>
          <p className="flex items-center gap-1.5 text-xs text-purple-100/55">
            <Info className="h-3.5 w-3.5" /> {data.period.label} · {formatDate(data.period.start)} – {formatDate(data.period.end)} · time zone {data.period.timezone}. Period figures cover tickets created in the period; “now” figures ignore the period.
          </p>

          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4 2xl:grid-cols-8">
            <Stat label="Open backlog (now)" value={data.snapshot.open} />
            <Stat label="Waiting on admin (now)" value={data.snapshot.waiting_admin} tone={data.snapshot.waiting_admin ? "warn" : undefined} />
            <Stat label="Waiting on user (now)" value={data.snapshot.waiting_user} />
            <Stat label="Unassigned (now)" value={data.snapshot.unassigned} tone={data.snapshot.unassigned ? "warn" : undefined} />
            <Stat label="Urgent open (now)" value={data.snapshot.urgent} tone={data.snapshot.urgent ? "bad" : undefined} />
            <Stat label="Overdue (now)" value={data.snapshot.overdue ?? "—"} hint={data.sla_configured ? undefined : "SLA not configured"} tone={data.snapshot.overdue ? "bad" : undefined} />
            <Stat label="Total tickets (all time)" value={data.snapshot.total} />
            <Stat label="Resolved / closed (all time)" value={data.snapshot.resolved_or_closed} />
          </div>

          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <Stat label="Created in period" value={data.cohort.created} />
            <Stat label="Resolution rate" value={formatPct(data.cohort.resolution_rate_pct)} hint={`${data.cohort.resolved} of ${data.cohort.created} resolved`} />
            <Stat label="Avg first response" value={formatMinutes(data.cohort.avg_first_response_minutes)} hint={`median ${formatMinutes(data.cohort.median_first_response_minutes)} · ${data.cohort.awaiting_first_response} awaiting`} />
            <Stat label="Avg resolution" value={formatMinutes(data.cohort.avg_resolution_minutes)} hint={`median ${formatMinutes(data.cohort.median_resolution_minutes)}${data.cohort.resolution_time_unknown ? ` · ${data.cohort.resolution_time_unknown} without timestamp` : ""}`} />
            <Stat label="Resolved in period" value={data.activity.resolved_in_period} hint="any creation date" />
            <Stat label="Reopened in period" value={data.activity.reopened_in_period} hint={`${data.cohort.reopened_tickets} new tickets reopened`} />
            <Stat label="SLA first response" value={sla ? formatPct(sla.first_response.compliance_pct) : "Not configured"} hint={sla ? `${sla.first_response.met} met · ${sla.first_response.breached} breached · ${sla.first_response.pending} pending` : undefined} />
            <Stat label="Customer satisfaction" value="Not collected" hint={data.csat.reason} />
          </div>

          <Panel title="Daily trend" icon={<Gauge className="h-4 w-4 text-purple-200" />} description={`Tickets created, resolved and reopened per day (${data.period.timezone}).`}>
            {data.daily.every((d) => !d.created && !d.resolved && !d.reopened) ? (
              <Empty>No ticket activity in this period.</Empty>
            ) : (
              <div className="h-72" role="img" aria-label="Daily created, resolved and reopened tickets">
                <ResponsiveContainer width="100%" height="100%">
                  <LineChart data={data.daily} margin={{ top: 8, right: 16, bottom: 0, left: -12 }}>
                    <CartesianGrid stroke="rgba(255,255,255,0.06)" vertical={false} />
                    <XAxis dataKey="date" tick={{ fill: "rgba(233,226,255,0.55)", fontSize: 11 }} tickLine={false} axisLine={false} minTickGap={24} />
                    <YAxis allowDecimals={false} tick={{ fill: "rgba(233,226,255,0.55)", fontSize: 11 }} tickLine={false} axisLine={false} />
                    <Tooltip cursor={{ stroke: "rgba(255,255,255,0.25)" }} contentStyle={{ background: "#0f1530", border: "1px solid rgba(255,255,255,0.12)", borderRadius: 12, color: "#fff", fontSize: 12 }} />
                    <Legend wrapperStyle={{ fontSize: 12, color: "rgba(233,226,255,0.75)" }} />
                    <Line type="monotone" dataKey="created" name="Created" stroke={SERIES.created} strokeWidth={2} dot={false} activeDot={{ r: 4 }} />
                    <Line type="monotone" dataKey="resolved" name="Resolved" stroke={SERIES.resolved} strokeWidth={2} dot={false} activeDot={{ r: 4 }} />
                    <Line type="monotone" dataKey="reopened" name="Reopened" stroke={SERIES.reopened} strokeWidth={2} strokeDasharray="4 3" dot={false} activeDot={{ r: 4 }} />
                  </LineChart>
                </ResponsiveContainer>
              </div>
            )}
          </Panel>

          <div className="grid gap-5 xl:grid-cols-2">
            <BreakdownTable title="By category" rows={data.by_category} keyName="category" />
            <BreakdownTable title="By priority" rows={data.by_priority} keyName="priority" />
          </div>

          {performance && <PerformanceTable data={performance} />}
          <SlaPanel canEdit={data.permissions.configure_sla} policy={data.sla_policy} onSaved={load} />
        </>
      )}
    </div>
  );
}

function BreakdownTable({ title, rows, keyName }: { title: string; rows: BreakdownRow[]; keyName: "category" | "priority" }) {
  return (
    <Panel title={title}>
      {rows.length === 0 ? (
        <Empty>No tickets in this period.</Empty>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="text-purple-100/55"><tr><th className="py-2 pr-3">{keyName === "category" ? "Category" : "Priority"}</th><th className="pr-3 text-right">Created</th><th className="pr-3 text-right">Open</th><th className="pr-3 text-right">Resolved</th><th className="pr-3 text-right">Avg 1st resp.</th><th className="pr-3 text-right">Avg resolution</th><th className="text-right">Reopened</th></tr></thead>
            <tbody className="divide-y divide-white/5 text-purple-50">
              {rows.map((r) => (
                <tr key={String(r[keyName])}>
                  <td className="py-2 pr-3 capitalize">{keyName === "category" ? categoryLabel(r.category) : r.priority}</td>
                  <td className="pr-3 text-right tabular-nums">{r.created}</td>
                  <td className="pr-3 text-right tabular-nums">{r.open}</td>
                  <td className="pr-3 text-right tabular-nums">{r.resolved} <span className="text-purple-100/50">({formatPct(r.resolution_rate_pct)})</span></td>
                  <td className="pr-3 text-right tabular-nums">{formatMinutes(r.avg_first_response_minutes)}</td>
                  <td className="pr-3 text-right tabular-nums">{formatMinutes(r.avg_resolution_minutes)}</td>
                  <td className="text-right tabular-nums">{r.reopened_tickets}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}

function PerformanceTable({ data }: { data: AdminPerformance }) {
  return (
    <Panel title="Admin workload & response" icon={<Users className="h-4 w-4 text-purple-200" />} description={data.note}>
      {data.admins.length === 0 ? (
        <Empty>No assigned tickets in this period.</Empty>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs" data-testid="performance-table">
            <thead className="text-purple-100/55"><tr><th className="py-2 pr-3">Admin</th><th className="pr-3 text-right">Assigned</th><th className="pr-3 text-right">Resolved</th><th className="pr-3 text-right">Outstanding now</th><th className="pr-3 text-right">Urgent/high share</th><th className="pr-3 text-right">Avg 1st resp.</th><th className="pr-3 text-right">Avg resolution</th><th className="pr-3 text-right">Reopened</th><th className="text-right">SLA 1st resp.</th></tr></thead>
            <tbody className="divide-y divide-white/5 text-purple-50">
              {data.admins.map((r) => (
                <tr key={r.admin_id}>
                  <td className="py-2 pr-3">{r.name}</td>
                  <td className="pr-3 text-right tabular-nums">{r.assigned}</td>
                  <td className="pr-3 text-right tabular-nums">{r.resolved}</td>
                  <td className="pr-3 text-right tabular-nums">{r.outstanding}</td>
                  <td className="pr-3 text-right tabular-nums">{formatPct(r.urgent_or_high_share_pct)}</td>
                  <td className="pr-3 text-right tabular-nums">{formatMinutes(r.avg_first_response_minutes)}</td>
                  <td className="pr-3 text-right tabular-nums">{formatMinutes(r.avg_resolution_minutes)}</td>
                  <td className="pr-3 text-right tabular-nums">{r.reopened_tickets}</td>
                  <td className="text-right tabular-nums">{data.sla_configured ? formatPct(r.sla_first_response_pct) : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}

function SlaPanel({ canEdit, policy, onSaved }: { canEdit: boolean; policy: SLAPolicy; onSaved: () => void }) {
  const initial = (): SLAPolicy => ({
    enabled: policy.enabled,
    targets: Object.fromEntries(PRIORITIES.map((p) => [p, policy.targets[p] || { first_response_minutes: p === "urgent" ? 60 : p === "high" ? 240 : 480, resolution_minutes: p === "urgent" ? 480 : p === "high" ? 1440 : 2880 }])),
  });
  const [draft, setDraft] = useState<SLAPolicy>(initial);
  const [saving, setSaving] = useState(false);
  useEffect(() => setDraft(initial()), [policy]); // eslint-disable-line react-hooks/exhaustive-deps

  const save = async () => {
    setSaving(true);
    try {
      await supportAnalyticsApi.saveSla(draft);
      toast.success("SLA policy saved");
      onSaved();
    } catch (err) {
      const parsed = parseApiError(err);
      toast.error(parsed?.code === "ADMIN_REAUTH_REQUIRED" ? "Please sign in again (password + OTP) to change the SLA." : parsed?.message || "Could not save.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Panel title="SLA policy" icon={<Timer className="h-4 w-4 text-purple-200" />} description="Calendar-minute targets per priority. Without an enabled policy, SLA compliance and overdue counts are not shown.">
      <label className="mb-3 flex items-center gap-2 text-sm text-purple-50">
        <input type="checkbox" disabled={!canEdit} checked={draft.enabled} onChange={(e) => setDraft({ ...draft, enabled: e.target.checked })} className="h-4 w-4 accent-purple-500" />
        SLA tracking enabled
      </label>
      <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
        {PRIORITIES.map((p) => (
          <fieldset key={p} disabled={!canEdit} className="rounded-2xl border border-white/10 bg-white/[0.04] p-3">
            <legend className="px-1 text-xs font-semibold capitalize text-purple-100/70">{p}</legend>
            {(["first_response_minutes", "resolution_minutes"] as const).map((field) => (
              <label key={field} className="mt-1 block text-[11px] text-purple-100/60">
                {field === "first_response_minutes" ? "First response (min)" : "Resolution (min)"}
                <input type="number" min={5} value={draft.targets[p]?.[field] ?? ""} onChange={(e) => setDraft({ ...draft, targets: { ...draft.targets, [p]: { ...draft.targets[p], [field]: Number(e.target.value) } } })} className={cx(inputClass, "h-9")} />
              </label>
            ))}
          </fieldset>
        ))}
      </div>
      {canEdit ? (
        <Button className="mt-3" size="sm" onClick={save} disabled={saving}>{saving && <Loader2 className="mr-1 h-4 w-4 animate-spin" />} Save SLA policy</Button>
      ) : (
        <p className="mt-3 text-xs text-purple-100/50">Only AI settings managers can change the SLA policy.</p>
      )}
    </Panel>
  );
}

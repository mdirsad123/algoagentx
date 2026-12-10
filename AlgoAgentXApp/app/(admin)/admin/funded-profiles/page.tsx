"use client";

import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import {
  ChevronLeft, ChevronRight, Edit3, Eye, History, Loader2, Lock, Plus, Power, PowerOff, RefreshCcw, Search, ShieldCheck,
} from "lucide-react";
import { toast } from "sonner";

import { ProfileDialog } from "@/components/backtest-workspace/FundedBacktestWorkspace";
import { formatPercent } from "@/components/funded-backtest/funded-utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { PageHeader } from "@/components/ui/PageHeader";
import { parseApiError } from "@/lib/api/error";
import {
  adminFundedProfilesApi,
  type AdminFundedAssignment,
  type AdminFundedProfileDetail,
  type AdminFundedProfileFilters,
  type AdminFundedProfilePage,
  type AdminFundedTemplate,
  type FundedAccountProfile,
  type FundedProfileVersion,
} from "@/lib/api/funded-backtests";
import { formatDateTimeIST } from "@/lib/timezone";

type Tab = "templates" | "users";

const fieldClass =
  "w-full rounded-xl border border-border/60 bg-card/25 px-3 py-2.5 text-sm text-foreground outline-none transition-colors placeholder:text-muted-foreground focus:border-primary/50 focus:ring-2 focus:ring-primary/35";
const cardClass = "rounded-xl border border-border/50 bg-card/30 shadow-xl backdrop-blur-xl";

const challengeLabel = (value?: string | null) =>
  ({ ONE_STEP: "1-Step", TWO_STEP: "2-Step", INSTANT: "Instant", CUSTOM: "Custom" } as Record<string, string>)[String(value || "")] || value || "—";
const modeLabel = (value?: string | null) => String(value || "—").replace(/_/g, " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
const formatDate = (value?: string | null) => (value ? formatDateTimeIST(value) : "—");
const formatMoney = (value: unknown, currency?: string | null) => {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const code = String(currency || "").toUpperCase();
  try {
    if (/^[A-Z]{3}$/.test(code)) return new Intl.NumberFormat("en-US", { style: "currency", currency: code, maximumFractionDigits: 2 }).format(n);
  } catch { /* unknown ISO code */ }
  return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
};
const pct = (value: unknown) => (value === null || value === undefined || value === "" ? "—" : formatPercent(value as number, 2));

function StatusBadge({ active }: { active: boolean }) {
  return active
    ? <Badge className="border-emerald-400/30 bg-emerald-500/15 text-emerald-100">Active</Badge>
    : <Badge className="border-white/15 bg-white/10 text-white/70">Inactive</Badge>;
}

function TypeBadge({ type }: { type: "TEMPLATE" | "PRIVATE" }) {
  return type === "TEMPLATE"
    ? <Badge variant="outline" className="border-cyan-400/30 text-cyan-100">Admin Global Template</Badge>
    : <Badge variant="outline" className="border-purple-300/30 text-purple-100">User Private Profile</Badge>;
}

function RuleBadge({ status }: { status: string }) {
  return <Badge variant="outline" className={status === "COMPLETE" ? "border-emerald-400/25 text-emerald-100" : "border-red-400/30 text-red-100"}>{status === "COMPLETE" ? "Rules complete" : "Rules incomplete"}</Badge>;
}

function AccountStateBadge({ status }: { status?: string | null }) {
  if (!status) return <span className="text-muted-foreground">—</span>;
  const tone = status === "ACTIVE" ? "border-emerald-400/30 text-emerald-100"
    : ["BREACHED", "LOCKED", "CLOSED"].includes(status) ? "border-red-400/30 text-red-100"
      : status === "PENDING_VERIFICATION" ? "border-amber-300/30 text-amber-100" : "border-white/20 text-white/80";
  return <Badge variant="outline" className={tone}>{modeLabel(status)}</Badge>;
}

function AccountCell({ a, extra }: { a: AdminFundedAssignment | null; extra?: number }) {
  if (!a) return <span className="text-muted-foreground">Not assigned</span>;
  return <div className="min-w-0">
    <p className="truncate">{a.broker_name || "Broker"} · {a.account_label || "Account"}</p>
    <p className="text-xs text-muted-foreground">{a.account_number_masked || "—"} · {a.account_mode || "—"}{extra && extra > 1 ? ` · +${extra - 1} more` : ""}</p>
  </div>;
}

function Stat({ label, value, hint }: { label: string; value: ReactNode; hint?: string }) {
  return <Card className={cardClass}><CardContent className="p-4"><p className="text-xs uppercase tracking-wide text-muted-foreground">{label}</p><p className="mt-1 text-2xl font-semibold">{value}</p>{hint && <p className="mt-0.5 text-xs text-muted-foreground">{hint}</p>}</CardContent></Card>;
}

function VersionList({ versions }: { versions: FundedProfileVersion[] }) {
  if (!versions.length) return <p className="text-xs text-muted-foreground">No saved versions.</p>;
  return <ul className="space-y-1 text-xs">{versions.map((v) => <li key={v.version} className="flex flex-wrap items-center gap-2">
    <span className="font-semibold">v{v.version}</span>
    {v.current && <Badge variant="outline" className="border-emerald-400/30 text-emerald-100">current</Badge>}
    <RuleBadge status={v.rule_status} />
    <span className="text-muted-foreground">{formatDate(v.created_at)}</span>
  </li>)}</ul>;
}

function PhaseTable({ profile }: { profile: FundedAccountProfile }) {
  if (!profile.phases?.length) return <p className="text-xs text-muted-foreground">No challenge phases (instant account).</p>;
  return <div className="overflow-x-auto"><table className="w-full min-w-[640px] text-left text-xs">
    <thead className="text-muted-foreground"><tr><th className="py-1.5 pr-3">Phase</th><th className="pr-3">Target</th><th className="pr-3">Daily DD</th><th className="pr-3">Max DD</th><th className="pr-3">Min days</th><th>Qualifying day</th></tr></thead>
    <tbody>{[...profile.phases].sort((a, b) => a.sequence - b.sequence).map((p) => <tr key={p.phase_number} className="border-t border-white/[0.06]">
      <td className="py-1.5 pr-3 font-medium">{p.phase_name}</td>
      <td className="pr-3">{p.profit_target_required ? pct(p.profit_target_pct) : "Not required"}</td>
      <td className="pr-3">{pct(p.daily_drawdown_pct)} · {modeLabel(p.daily_drawdown_mode)}</td>
      <td className="pr-3">{pct(p.max_drawdown_pct)} · {modeLabel(p.max_drawdown_mode)}</td>
      <td className="pr-3">{p.minimum_trading_days}</td>
      <td>{p.qualifying_day_mode === "MIN_PROFIT_DAY" ? `≥ ${pct(p.minimum_qualifying_day_profit_pct)}` : "Any trading day"}</td>
    </tr>)}</tbody>
  </table></div>;
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return <section className="space-y-2"><h3 className="border-b border-white/[0.07] pb-1.5 text-sm font-semibold text-white/90">{title}</h3>{children}</section>;
}

function ProfileDetailDialog({ profileId, onClose }: { profileId: string | null; onClose: () => void }) {
  const [detail, setDetail] = useState<AdminFundedProfileDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!profileId) { setDetail(null); return; }
    let cancelled = false;
    setLoading(true); setError(null);
    adminFundedProfilesApi.getProfile(profileId)
      .then((d) => { if (!cancelled) setDetail(d); })
      .catch((err) => { if (!cancelled) setError(parseApiError(err).message); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [profileId]);
  const profile = detail?.profile;
  const rules = (profile?.rules_json || {}) as Record<string, any>;
  return <Dialog open={Boolean(profileId)} onOpenChange={(open) => { if (!open) onClose(); }}>
    <DialogContent data-testid="admin-funded-profile-detail" className="flex max-h-[85vh] w-[calc(100vw-1.5rem)] max-w-[980px] flex-col gap-0 overflow-hidden border-white/10 bg-navy-800 p-0 text-foreground sm:p-0">
      <DialogHeader className="shrink-0 space-y-1.5 border-b border-white/10 px-5 py-4 pr-12 text-left sm:px-6">
        <DialogTitle>{profile?.name || "Funded profile"}</DialogTitle>
        {detail && <div className="flex flex-wrap items-center gap-1.5 text-xs">
          <TypeBadge type={detail.summary.profile_type} /><StatusBadge active={detail.summary.is_active} />
          <Badge variant="outline">Version {detail.summary.version}</Badge><RuleBadge status={detail.summary.rule_status} />
          <span className="text-muted-foreground">{detail.owner ? `${detail.owner.name || "—"} · ${detail.owner.email}` : "Global (admin)"}</span>
        </div>}
      </DialogHeader>
      <div className="min-h-0 flex-1 space-y-6 overflow-y-auto px-5 py-5 sm:px-6">
        {loading && <p className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />Loading profile…</p>}
        {error && <p className="text-sm text-red-200">{error}</p>}
        {detail && profile && <>
          {detail.read_only && <div className="flex items-start gap-2 rounded-xl border border-amber-300/20 bg-amber-500/5 p-3 text-xs text-amber-100"><Lock className="mt-0.5 h-3.5 w-3.5 shrink-0" /><span>Read-only oversight. This is the user's private profile: admins can inspect it but cannot edit it or its account assignments here. This view is recorded in the admin audit log.</span></div>}
          <Section title="Profile">
            <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-2 lg:grid-cols-3">
              {([
                ["Provider", profile.provider_name || "—"], ["Challenge", `${challengeLabel(profile.challenge_type)} · ${profile.phases?.length || 0} phase(s)`],
                ["Account size", formatMoney(profile.account_size, profile.account_currency)], ["Rule timezone", rules.rule_timezone || "—"],
                ["Daily reset", rules.daily_reset_time || "—"], ["Profit target on", rules.profit_target_metric || "—"],
                ["Created", formatDate(profile.created_at)], ["Last updated", formatDate(profile.updated_at)],
                ["Lineage", profile.source_template_id ? `Copied from template v${profile.source_template_version ?? "?"}` : "Original"],
              ] as Array<[string, string]>).map(([k, v]) => <div key={k}><dt className="text-xs text-muted-foreground">{k}</dt><dd>{v}</dd></div>)}
            </dl>
            {profile.description && <p className="text-xs text-muted-foreground">{profile.description}</p>}
          </Section>
          <Section title="Challenge phases"><PhaseTable profile={profile} /></Section>
          {profile.risk_tiers?.length > 0 && <Section title="Risk ladder">
            <div className="flex flex-wrap gap-2 text-xs">{profile.risk_tiers.map((t) => <Badge key={t.sort_order} variant="outline">{t.name}: {pct(t.risk_percent)} ({t.min_account_return_pct == null ? "below" : pct(t.min_account_return_pct)} → {t.max_account_return_pct == null ? "above" : pct(t.max_account_return_pct)})</Badge>)}</div>
          </Section>}
          <Section title={`Version history (${detail.versions.length})`}><VersionList versions={detail.versions} /></Section>
          <Section title={`Assigned funded broker accounts (${detail.accounts.length})`}>
            {detail.accounts.length === 0 ? <p className="text-xs text-muted-foreground">No funded broker account is assigned to this profile.</p> :
              <div className="overflow-x-auto"><table className="w-full min-w-[820px] text-left text-xs">
                <thead className="text-muted-foreground"><tr><th className="py-1.5 pr-3">Owner</th><th className="pr-3">Account</th><th className="pr-3">Frozen version / phase</th><th className="pr-3">State</th><th className="pr-3">Protection</th><th className="pr-3">Balance / Equity</th><th>Last snapshot</th></tr></thead>
                <tbody>{detail.accounts.map((a) => <tr key={a.account_state_id} className="border-t border-white/[0.06] align-top">
                  <td className="py-2 pr-3">{a.owner_name || "—"}<p className="text-muted-foreground">{a.owner_email}</p></td>
                  <td className="pr-3"><AccountCell a={a} /></td>
                  <td className="pr-3">v{a.frozen_profile_version} · Phase {a.phase_number}{a.phase_name ? ` (${a.phase_name})` : ""}{a.behind_current_version && <p className="text-amber-200">Profile is now v{detail.summary.version}; account keeps v{a.frozen_profile_version}</p>}</td>
                  <td className="pr-3"><AccountStateBadge status={a.status} />{(a.lock_reason || a.breach_rule) && <p className="mt-1 max-w-[200px] text-muted-foreground">{a.breach_rule || a.lock_reason}</p>}</td>
                  <td className="pr-3">{a.protection_status ? <AccountStateBadge status={a.protection_status} /> : <span className="text-muted-foreground">None</span>}</td>
                  <td className="pr-3">{formatMoney(a.last_verified_balance, a.account_currency)}<p className="text-muted-foreground">{formatMoney(a.last_verified_equity, a.account_currency)}</p></td>
                  <td>{formatDate(a.broker_snapshot_at)}<p className="text-muted-foreground">Frozen {formatDate(a.snapshot_taken_at)}</p></td>
                </tr>)}</tbody>
              </table></div>}
          </Section>
          {detail.deployments.length > 0 && <Section title={`Funded deployments (${detail.deployments.length})`}>
            <ul className="space-y-1 text-xs">{detail.deployments.map((d) => <li key={d.id} className="flex flex-wrap items-center gap-2"><span className="font-medium">{d.name}</span><Badge variant="outline">{d.status}</Badge><span className="text-muted-foreground">{d.mode || "—"} · Phase {d.phase_number ?? "—"} · frozen v{d.frozen_profile_version}</span></li>)}</ul>
          </Section>}
        </>}
      </div>
      <div className="flex shrink-0 justify-end border-t border-white/10 px-5 py-3 sm:px-6"><Button variant="outline" onClick={onClose}>Close</Button></div>
    </DialogContent>
  </Dialog>;
}

function TemplatesTab({ reloadKey, onCreate, onEdit, onView }: { reloadKey: number; onCreate: () => void; onEdit: (t: AdminFundedTemplate) => void; onView: (id: string) => void }) {
  const [templates, setTemplates] = useState<AdminFundedTemplate[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [historyId, setHistoryId] = useState<string | null>(null);
  const [versions, setVersions] = useState<Record<string, FundedProfileVersion[]>>({});

  const load = useCallback(async () => {
    setLoading(true);
    try { setTemplates(await adminFundedProfilesApi.listTemplates()); }
    catch (err) { toast.error(parseApiError(err).message); }
    finally { setLoading(false); }
  }, []);
  useEffect(() => { void load(); }, [load, reloadKey]);

  const toggleActive = async (t: AdminFundedTemplate) => {
    if (t.is_active && !window.confirm(`Deactivate "${t.name}"? It will no longer be offered for new backtests or account assignments. Existing accounts keep their frozen snapshots.`)) return;
    setBusyId(t.id);
    try {
      if (t.is_active) await adminFundedProfilesApi.deactivateTemplate(t.id); else await adminFundedProfilesApi.activateTemplate(t.id);
      toast.success(t.is_active ? "Template deactivated." : "Template activated and available to all users.");
      await load();
    } catch (err) { toast.error(parseApiError(err).message); }
    finally { setBusyId(null); }
  };
  const toggleHistory = async (id: string) => {
    if (historyId === id) { setHistoryId(null); return; }
    setHistoryId(id);
    if (!versions[id]) {
      try { const v = await adminFundedProfilesApi.templateVersions(id); setVersions((prev) => ({ ...prev, [id]: v })); }
      catch (err) { toast.error(parseApiError(err).message); }
    }
  };

  const active = templates.filter((t) => t.is_active);
  const copies = templates.reduce((n, t) => n + (t.usage?.copy_count || 0), 0);
  const accounts = templates.reduce((n, t) => n + (t.usage?.assigned_account_count || 0), 0);
  return <div className="space-y-4">
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <Stat label="Active templates" value={active.length} hint="Offered to every user" />
      <Stat label="Inactive" value={templates.length - active.length} hint="Hidden from new assignments" />
      <Stat label="User copies" value={copies} hint="Private duplicates" />
      <Stat label="Assigned accounts" value={accounts} hint="Frozen to a template version" />
    </div>
    <Card className={cardClass}>
      <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0">
        <div><CardTitle>Global Templates</CardTitle><CardDescription>Firm challenge templates shared with all users. Edits create a new version; user copies and assigned accounts never change.</CardDescription></div>
        <Button className="rounded-xl" onClick={onCreate} data-testid="new-global-template"><Plus className="mr-2 h-4 w-4" />New Template</Button>
      </CardHeader>
      <CardContent>
        {loading ? <div className="h-32 animate-pulse rounded-xl bg-card/20" /> : templates.length === 0 ? <p className="py-8 text-center text-sm text-muted-foreground">No global templates yet. Create one to offer it to every user.</p> :
          <div className="overflow-x-auto"><table className="w-full min-w-[900px] text-left text-sm">
            <thead className="text-xs uppercase tracking-wide text-muted-foreground"><tr><th className="py-2 pr-3">Template</th><th className="pr-3">Challenge</th><th className="pr-3">Account</th><th className="pr-3">Version</th><th className="pr-3">Status</th><th className="pr-3">Usage</th><th className="pr-3">Updated</th><th className="text-right">Actions</th></tr></thead>
            <tbody>{templates.map((t) => <FragmentRow key={t.id}>
              <tr className="border-t border-white/[0.06] align-top">
                <td className="py-3 pr-3"><p className="font-medium">{t.name}</p><p className="text-xs text-muted-foreground">{t.provider_name || "—"}</p></td>
                <td className="pr-3">{challengeLabel(t.challenge_type)}<p className="text-xs text-muted-foreground">{t.phases?.length || 0} phase(s)</p></td>
                <td className="pr-3">{formatMoney(t.account_size, t.account_currency)}<p className="text-xs text-muted-foreground">{String((t.rules_json as any)?.rule_timezone || "—")} · reset {String((t.rules_json as any)?.daily_reset_time || "—")}</p></td>
                <td className="pr-3">v{t.version ?? 1}<div className="mt-1"><RuleBadge status={t.rule_validation?.status || "RULES_INCOMPLETE"} /></div></td>
                <td className="pr-3"><StatusBadge active={t.is_active} /></td>
                <td className="pr-3 text-xs text-muted-foreground">{t.usage?.copy_count || 0} copies · {t.usage?.assigned_account_count || 0} accounts · {t.usage?.deployment_count || 0} deployments</td>
                <td className="pr-3 text-xs text-muted-foreground">{formatDate(t.updated_at)}</td>
                <td className="text-right"><div className="flex flex-wrap justify-end gap-1">
                  <Button size="sm" variant="ghost" onClick={() => onEdit(t)}><Edit3 className="mr-1 h-4 w-4" />Edit</Button>
                  <Button size="sm" variant="ghost" onClick={() => void toggleHistory(t.id)}><History className="mr-1 h-4 w-4" />History</Button>
                  <Button size="sm" variant="ghost" onClick={() => onView(t.id)}><Eye className="mr-1 h-4 w-4" />Usage</Button>
                  <Button size="sm" variant="ghost" className={t.is_active ? "text-red-300" : "text-emerald-300"} disabled={busyId === t.id} onClick={() => void toggleActive(t)}>
                    {busyId === t.id ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : t.is_active ? <PowerOff className="mr-1 h-4 w-4" /> : <Power className="mr-1 h-4 w-4" />}{t.is_active ? "Deactivate" : "Activate"}
                  </Button>
                </div></td>
              </tr>
              {historyId === t.id && <tr><td colSpan={8} className="pb-3"><div className="rounded-lg border border-white/10 bg-black/10 p-3">{versions[t.id] ? <VersionList versions={versions[t.id]} /> : <Loader2 className="h-4 w-4 animate-spin" />}<p className="mt-2 text-[11px] text-muted-foreground">Saved versions never change. Accounts and backtests keep the version they were frozen with.</p></div></td></tr>}
            </FragmentRow>)}</tbody>
          </table></div>}
      </CardContent>
    </Card>
  </div>;
}

function FragmentRow({ children }: { children: ReactNode }) {
  return <>{children}</>;
}

const PAGE_SIZE = 25;

function UserProfilesTab({ reloadKey, onView }: { reloadKey: number; onView: (id: string) => void }) {
  const [filters, setFilters] = useState<AdminFundedProfileFilters>({ profile_type: "ALL", status: "ALL", assignment: "ALL", challenge_type: "" });
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const [data, setData] = useState<AdminFundedProfilePage | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => { const t = window.setTimeout(() => { setQuery(search.trim()); setPage(1); }, 300); return () => window.clearTimeout(t); }, [search]);
  const load = useCallback(async () => {
    setLoading(true);
    try { setData(await adminFundedProfilesApi.listProfiles({ ...filters, q: query || undefined, page, page_size: PAGE_SIZE })); }
    catch (err) { toast.error(parseApiError(err).message); }
    finally { setLoading(false); }
  }, [filters, query, page]);
  useEffect(() => { void load(); }, [load, reloadKey]);

  const setFilter = (patch: Partial<AdminFundedProfileFilters>) => { setFilters((prev) => ({ ...prev, ...patch })); setPage(1); };
  const pages = Math.max(1, Math.ceil((data?.total || 0) / PAGE_SIZE));
  return <div className="space-y-4">
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-3">
      <Stat label="User private profiles" value={data?.totals.private ?? "—"} />
      <Stat label="Global templates" value={data?.totals.templates ?? "—"} />
      <Stat label="Matching filters" value={data?.total ?? "—"} />
    </div>
    <Card className={cardClass}>
      <CardHeader><CardTitle>User Profiles — Admin Oversight</CardTitle><CardDescription>Funded profiles across all users. Read-only: private profiles and account assignments can only be changed by their owners.</CardDescription></CardHeader>
      <CardContent className="space-y-4">
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-5">
          <div className="relative xl:col-span-2"><Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" /><input className={`${fieldClass} pl-9`} value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search user, email, user ID, profile or firm" data-testid="funded-profile-search" /></div>
          <select className={fieldClass} aria-label="Profile type" value={filters.profile_type} onChange={(e) => setFilter({ profile_type: e.target.value as AdminFundedProfileFilters["profile_type"] })}><option value="ALL">All types</option><option value="PRIVATE">User private profiles</option><option value="TEMPLATE">Admin global templates</option></select>
          <select className={fieldClass} aria-label="Challenge type" value={filters.challenge_type} onChange={(e) => setFilter({ challenge_type: e.target.value })}><option value="">All challenges</option><option value="ONE_STEP">1-Step</option><option value="TWO_STEP">2-Step</option><option value="INSTANT">Instant</option><option value="CUSTOM">Custom</option></select>
          <div className="grid grid-cols-2 gap-3">
            <select className={fieldClass} aria-label="Profile status" value={filters.status} onChange={(e) => setFilter({ status: e.target.value as AdminFundedProfileFilters["status"] })}><option value="ALL">Any status</option><option value="ACTIVE">Active</option><option value="INACTIVE">Inactive</option></select>
            <select className={fieldClass} aria-label="Assignment" value={filters.assignment} onChange={(e) => setFilter({ assignment: e.target.value as AdminFundedProfileFilters["assignment"] })}><option value="ALL">Any assignment</option><option value="ASSIGNED">Assigned</option><option value="UNASSIGNED">Unassigned</option></select>
          </div>
        </div>
        {loading && !data ? <div className="h-40 animate-pulse rounded-xl bg-card/20" /> : !data || data.items.length === 0 ? <p className="py-8 text-center text-sm text-muted-foreground">No funded profiles match these filters.</p> :
          <div className={`overflow-x-auto ${loading ? "opacity-60" : ""}`}><table className="w-full min-w-[1100px] text-left text-sm" data-testid="admin-funded-profiles-table">
            <thead className="text-xs uppercase tracking-wide text-muted-foreground"><tr><th className="py-2 pr-3">User</th><th className="pr-3">Profile</th><th className="pr-3">Type</th><th className="pr-3">Challenge</th><th className="pr-3">Version</th><th className="pr-3">Broker account</th><th className="pr-3">Phase / stage</th><th className="pr-3">Assignment</th><th className="pr-3">Status</th><th className="pr-3">Updated</th><th /></tr></thead>
            <tbody>{data.items.map((row) => <tr key={row.id} className="border-t border-white/[0.06] align-top">
              <td className="py-3 pr-3">{row.owner ? <><p className="font-medium">{row.owner.name || "—"}</p><p className="text-xs text-muted-foreground">{row.owner.email}</p><p className="font-mono text-[10px] text-white/40" title={row.owner.id}>{row.owner.id.slice(0, 8)}</p></> : <span className="text-cyan-100">Global (admin)</span>}</td>
              <td className="pr-3"><p className="font-medium">{row.name}</p><p className="text-xs text-muted-foreground">{row.provider_name || "—"}</p>{row.source_template_id && <p className="text-[11px] text-white/50">From template v{row.source_template_version ?? "?"}</p>}</td>
              <td className="pr-3"><TypeBadge type={row.profile_type} /></td>
              <td className="pr-3">{challengeLabel(row.challenge_type)}<p className="text-xs text-muted-foreground">{formatMoney(row.account_size, row.account_currency)}</p></td>
              <td className="pr-3">v{row.version}</td>
              <td className="max-w-[220px] pr-3"><AccountCell a={row.primary_assignment} extra={row.assigned_account_count} /></td>
              <td className="pr-3">{row.primary_assignment ? <>Phase {row.primary_assignment.phase_number}<div className="mt-1"><AccountStateBadge status={row.primary_assignment.status} /></div>{row.primary_assignment.frozen_profile_version !== row.version && <p className="mt-1 text-[11px] text-amber-200">Frozen v{row.primary_assignment.frozen_profile_version}</p>}</> : <span className="text-muted-foreground">—</span>}</td>
              <td className="pr-3">{row.assignment_status === "ASSIGNED" ? <Badge variant="outline" className="border-cyan-400/30 text-cyan-100">Assigned ({row.assigned_account_count})</Badge> : <Badge variant="outline" className="border-white/15 text-white/60">Unassigned</Badge>}</td>
              <td className="pr-3"><StatusBadge active={row.is_active} /></td>
              <td className="pr-3 text-xs text-muted-foreground">{formatDate(row.updated_at)}</td>
              <td className="text-right"><Button size="sm" variant="ghost" onClick={() => onView(row.id)}><Eye className="mr-1 h-4 w-4" />View</Button></td>
            </tr>)}</tbody>
          </table></div>}
        <div className="flex items-center justify-between text-xs text-muted-foreground">
          <span>{data ? `${data.total} profile(s) · page ${page} of ${pages}` : ""}</span>
          <div className="flex gap-2"><Button size="sm" variant="outline" disabled={page <= 1 || loading} onClick={() => setPage((p) => p - 1)}><ChevronLeft className="h-4 w-4" /></Button><Button size="sm" variant="outline" disabled={page >= pages || loading} onClick={() => setPage((p) => p + 1)}><ChevronRight className="h-4 w-4" /></Button></div>
        </div>
      </CardContent>
    </Card>
  </div>;
}

export default function AdminFundedProfilesPage() {
  const [tab, setTab] = useState<Tab>("templates");
  const [reloadKey, setReloadKey] = useState(0);
  const [dialog, setDialog] = useState<{ open: boolean; mode: "create" | "edit"; initial: FundedAccountProfile | null }>({ open: false, mode: "create", initial: null });
  const [viewId, setViewId] = useState<string | null>(null);
  const reload = () => setReloadKey((k) => k + 1);

  const saveTemplate = useMemo(() => async (payload: Parameters<typeof adminFundedProfilesApi.createTemplate>[0], mode: string, initial: FundedAccountProfile | null) =>
    mode === "edit" && initial
      ? adminFundedProfilesApi.updateTemplate(initial.id, payload, initial.version ?? 1)
      : adminFundedProfilesApi.createTemplate(payload), []);

  return <div className="space-y-6">
    <PageHeader
      title="Funded Profiles"
      subtitle="Manage global funded challenge templates and oversee every user's funded profiles."
      actions={<Button variant="outline" className="rounded-xl" onClick={reload}><RefreshCcw className="mr-2 h-4 w-4" />Refresh</Button>}
    />
    <div className="flex flex-wrap items-center gap-2" role="tablist">
      {([["templates", "Global Templates"], ["users", "User Profiles"]] as Array<[Tab, string]>).map(([key, label]) =>
        <Button key={key} role="tab" aria-selected={tab === key} variant={tab === key ? "default" : "outline"} className="rounded-xl" onClick={() => setTab(key)}>{label}</Button>)}
      <span className="ml-auto flex items-center gap-1.5 text-xs text-muted-foreground"><ShieldCheck className="h-3.5 w-3.5" />Template changes are versioned and audit-logged</span>
    </div>
    {tab === "templates"
      ? <TemplatesTab reloadKey={reloadKey} onView={setViewId} onCreate={() => setDialog({ open: true, mode: "create", initial: null })} onEdit={(t) => setDialog({ open: true, mode: "edit", initial: t })} />
      : <UserProfilesTab reloadKey={reloadKey} onView={setViewId} />}
    <ProfileDialog
      open={dialog.open}
      onOpenChange={(open) => setDialog((prev) => ({ ...prev, open }))}
      initial={dialog.initial}
      mode={dialog.mode}
      templateOnly
      saveProfile={saveTemplate}
      onSaved={() => reload()}
    />
    <ProfileDetailDialog profileId={viewId} onClose={() => setViewId(null)} />
  </div>;
}

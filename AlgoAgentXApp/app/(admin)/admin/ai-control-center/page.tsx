"use client";

import { ReactNode, useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import {
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  CircleDollarSign,
  Cpu,
  Gauge,
  KeyRound,
  Loader2,
  Lock,
  Plus,
  Power,
  RefreshCcw,
  Route,
  Save,
  Trash2,
  XCircle,
} from "lucide-react";
import { toast } from "sonner";

import { PageHeader } from "@/components/ui/PageHeader";
import { Button } from "@/components/ui/button";
import { cx, errorMessage } from "@/components/admin/support/shared";
import type { AIProvider, ModelPrice } from "@/lib/api/admin-copilot";
import {
  adminAIControlApi,
  ControlFeature,
  ControlOverview,
  ControlSettings,
  ControlSettingsView,
  ControlUsageReport,
  FeatureControl,
  UsageBucket,
} from "@/lib/api/admin-ai-control";
import { parseApiError } from "@/lib/api/error";

const PROVIDERS: AIProvider[] = ["openai", "anthropic", "cohere"];
const PROVIDER_LABEL: Record<AIProvider, string> = { openai: "OpenAI", anthropic: "Anthropic", cohere: "Cohere" };
const LLM_FEATURES: ControlFeature[] = ["backtest_ai_analysis", "support_ai"];
const ALL_FEATURES: ControlFeature[] = ["backtest_ai_analysis", "support_ai", "ai_screener"];
const FEATURE_LABEL: Record<string, string> = {
  backtest_ai_analysis: "Backtest AI Analysis",
  support_ai: "User Support AI",
  ai_screener: "AI Screener",
  admin_copilot: "Admin Support Copilot",
};
const REASON_LABEL: Record<string, string> = {
  deployment_disabled: "Off in server configuration",
  master_disabled: "Master AI switch is off",
  feature_disabled: "Turned off by an admin",
};
const TABS = [
  { key: "overview", label: "Overview", icon: Gauge },
  { key: "providers", label: "Providers", icon: KeyRound },
  { key: "routing", label: "Models & Routing", icon: Route },
  { key: "limits", label: "Usage Limits", icon: BarChart3 },
  { key: "costs", label: "Cost Monitoring", icon: CircleDollarSign },
  { key: "operations", label: "Operation Settings", icon: Power },
] as const;
type TabKey = (typeof TABS)[number]["key"];

const inputClass = "h-10 w-full rounded-xl border border-white/10 bg-white/[0.07] px-3 text-sm text-white outline-none focus:border-purple-300/50 disabled:opacity-50";
const selectClass = `${inputClass} [&_option]:bg-slate-950`;
const usd = (v: number | null | undefined) => (v === null || v === undefined ? "–" : `$${v.toFixed(v < 1 ? 4 : 2)}`);
const num = (v: number | null | undefined) => (v === null || v === undefined ? "–" : v.toLocaleString());
const pct = (v: number | null | undefined) => (v === null || v === undefined ? "–" : `${(v * 100).toFixed(1)}%`);

function Card({ title, icon, description, children, actions }: { title: string; icon?: ReactNode; description?: string; children: ReactNode; actions?: ReactNode }) {
  return (
    <section className="rounded-3xl border border-white/10 bg-white/[0.03] p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="flex items-center gap-2 text-lg font-semibold text-white">
            {icon}
            {title}
          </h2>
          {description && <p className="mt-1 text-sm text-purple-100/60">{description}</p>}
        </div>
        {actions}
      </div>
      <div className="mt-4">{children}</div>
    </section>
  );
}

function Toggle({ label, description, checked, onChange, disabled }: { label: string; description?: string; checked: boolean; onChange: (v: boolean) => void; disabled?: boolean }) {
  return (
    <label className={cx("flex items-start justify-between gap-4 rounded-xl border border-white/10 bg-white/[0.04] p-3", disabled ? "opacity-60" : "cursor-pointer")}>
      <span>
        <span className="block text-sm font-medium text-white">{label}</span>
        {description && <span className="mt-0.5 block text-xs text-purple-100/60">{description}</span>}
      </span>
      <span className="relative mt-0.5 inline-flex shrink-0 items-center">
        <input type="checkbox" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} className="peer sr-only" aria-label={label} />
        <span className="h-6 w-11 rounded-full bg-white/10 transition peer-checked:bg-brand-violet" />
        <span className="absolute left-0.5 top-0.5 h-5 w-5 rounded-full bg-white transition peer-checked:translate-x-5" />
      </span>
    </label>
  );
}

/** Optional number: empty input = "use the default / no cap" (sent as null). */
function OptNumber({ label, value, onChange, min = 0, max, step = 1, hint, disabled }: {
  label: string; value: number | null; onChange: (v: number | null) => void; min?: number; max?: number; step?: number; hint?: string; disabled?: boolean;
}) {
  return (
    <label className="block">
      <span className="mb-1 block text-xs font-medium text-purple-100/70">{label}</span>
      <input
        type="number"
        value={value ?? ""}
        min={min}
        max={max}
        step={step}
        disabled={disabled}
        placeholder="Default"
        onChange={(e) => onChange(e.target.value === "" ? null : Number(e.target.value))}
        className={inputClass}
      />
      {hint && <span className="mt-1 block text-[11px] text-purple-100/45">{hint}</span>}
    </label>
  );
}

function Stat({ label, value, sub }: { label: string; value: ReactNode; sub?: ReactNode }) {
  return (
    <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
      <p className="text-xs uppercase tracking-wide text-purple-100/55">{label}</p>
      <p className="mt-1 text-2xl font-semibold text-white">{value}</p>
      {sub && <p className="mt-0.5 text-xs text-purple-100/55">{sub}</p>}
    </div>
  );
}

function Badge({ ok, children }: { ok: boolean; children: ReactNode }) {
  return (
    <span className={cx("inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs", ok ? "bg-emerald-500/15 text-emerald-200" : "bg-rose-500/15 text-rose-200")}>
      {ok ? <CheckCircle2 className="h-3 w-3" /> : <XCircle className="h-3 w-3" />}
      {children}
    </span>
  );
}

interface PriceRow { id: string; provider: AIProvider; model: string; date: string; input: number | ""; output: number | ""; source: string }

function toRows(pricing: Record<string, ModelPrice>): PriceRow[] {
  return Object.entries(pricing || {}).map(([key, p], i) => {
    const sep = key.indexOf(":");
    const provider = sep >= 0 ? key.slice(0, sep) : key;
    const rest = sep >= 0 ? key.slice(sep + 1) : "";
    const match = rest.match(/^(.*)@(\d{4}-\d{2}-\d{2})$/);
    return {
      id: `${key}-${i}`,
      provider: provider as AIProvider,
      model: match ? match[1] : rest,
      date: match ? match[2] : p.effective_date || "",
      input: p.input_per_1m,
      output: p.output_per_1m,
      source: p.source || "",
    };
  });
}

function fromRows(rows: PriceRow[]): { pricing: Record<string, ModelPrice>; error: string | null } {
  const pricing: Record<string, ModelPrice> = {};
  for (const row of rows) {
    if (!row.model.trim()) return { pricing, error: "Every price needs a model name." };
    if (row.input === "" || row.output === "") return { pricing, error: `Enter both prices for ${row.provider}:${row.model}.` };
    const key = `${row.provider}:${row.model.trim()}${row.date ? `@${row.date}` : ""}`;
    if (pricing[key]) return { pricing, error: `Duplicate price for ${key}.` };
    pricing[key] = { input_per_1m: Number(row.input), output_per_1m: Number(row.output), effective_date: row.date || null, source: row.source.trim() };
  }
  return { pricing, error: null };
}

function UsageTable({ rows, nameOf }: { rows: Array<UsageBucket & Record<string, any>>; nameOf: (r: any) => ReactNode }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[760px] text-left text-sm">
        <thead className="text-xs uppercase text-purple-100/50">
          <tr>
            <th className="py-2 pr-3">Name</th>
            <th className="py-2 pr-3">Requests</th>
            <th className="py-2 pr-3">Success / Failed</th>
            <th className="py-2 pr-3">Tokens in / out</th>
            <th className="py-2 pr-3">Avg latency</th>
            <th className="py-2 pr-3">Fallbacks</th>
            <th className="py-2 pr-3">Est. cost</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-white/5 text-purple-50/90">
          {rows.map((r, i) => (
            <tr key={i}>
              <td className="py-2 pr-3">{nameOf(r)}</td>
              <td className="py-2 pr-3">{num(r.requests)}</td>
              <td className="py-2 pr-3">{num(r.success)} / {num(r.failed)}{r.success_rate !== null && <span className="text-purple-100/50"> ({pct(r.success_rate)})</span>}</td>
              <td className="py-2 pr-3">{r.input_tokens === null ? "n/a" : `${num(r.input_tokens)} / ${num(r.output_tokens)}`}</td>
              <td className="py-2 pr-3">{r.avg_latency_ms === null ? "–" : `${num(r.avg_latency_ms)} ms`}</td>
              <td className="py-2 pr-3">{r.fallback_count === null ? "n/a" : `${num(r.fallback_count)} (${pct(r.fallback_rate)})`}</td>
              <td className="py-2 pr-3">
                {r.estimated_cost_usd === null ? "n/a" : usd(r.estimated_cost_usd)}
                {r.unpriced_requests ? <span className="block text-[11px] text-amber-200/80">{r.unpriced_requests} unpriced</span> : null}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function AIControlCenterPage() {
  const [tab, setTab] = useState<TabKey>("overview");
  const [overview, setOverview] = useState<ControlOverview | null>(null);
  const [view, setView] = useState<ControlSettingsView | null>(null);
  const [draft, setDraft] = useState<ControlSettings | null>(null);
  const [priceRows, setPriceRows] = useState<PriceRow[]>([]);
  const [usage, setUsage] = useState<ControlUsageReport | null>(null);
  const [days, setDays] = useState(30);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [denied, setDenied] = useState(false);

  const canEdit = Boolean(view?.can_edit);

  const applySettings = (settings: ControlSettings) => {
    setDraft(structuredClone(settings));
    setPriceRows(toRows(settings.pricing));
  };

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [ov, st] = await Promise.all([adminAIControlApi.overview(), adminAIControlApi.getSettings()]);
      setOverview(ov);
      setView(st);
      applySettings(st.settings);
      setDenied(false);
    } catch (err) {
      if (parseApiError(err).status === 403) setDenied(true);
      else toast.error(errorMessage(err, "Could not load the AI Control Center"));
    } finally {
      setLoading(false);
    }
  }, []);

  const loadUsage = useCallback(async (period: number) => {
    try {
      setUsage(await adminAIControlApi.usage(period));
    } catch (err) {
      toast.error(errorMessage(err, "Could not load AI usage"));
    }
  }, []);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  useEffect(() => {
    if (!denied && (tab === "costs" || tab === "overview")) loadUsage(days);
  }, [tab, days, denied, loadUsage]);

  const pricingState = useMemo(() => fromRows(priceRows), [priceRows]);
  const dirty = useMemo(() => {
    if (!view || !draft) return false;
    return JSON.stringify(view.settings) !== JSON.stringify({ ...draft, pricing: pricingState.error ? null : pricingState.pricing });
  }, [view, draft, pricingState]);

  const setFeature = (feature: ControlFeature, changes: Partial<FeatureControl>) =>
    setDraft((d) => (d ? { ...d, features: { ...d.features, [feature]: { ...d.features[feature], ...changes } } } : d));

  const persist = async (payload: Partial<ControlSettings>, message: string) => {
    setSaving(true);
    try {
      const result = await adminAIControlApi.updateSettings(payload);
      setView((v) => (v ? { ...v, settings: result.settings } : v));
      applySettings(result.settings);
      setOverview(await adminAIControlApi.overview());
      toast.success(message);
    } catch (err) {
      toast.error(errorMessage(err, "Could not save AI Control Center settings"));
    } finally {
      setSaving(false);
    }
  };

  const save = async () => {
    if (!draft) return;
    if (pricingState.error) {
      toast.error(pricingState.error);
      return;
    }
    await persist({ ...draft, pricing: pricingState.pricing }, "AI Control Center settings saved");
  };

  const toggleMaster = async (next: boolean) => {
    const question = next
      ? "Turn AI back on? Each operation's own switch and limits still apply."
      : "Turn OFF all AI requests (customer features and Admin Copilot)? New requests are blocked immediately; usage history is kept.";
    if (!window.confirm(question)) return;
    await persist({ master_enabled: next }, next ? "AI turned on" : "All AI requests are now blocked");
  };

  if (loading && !overview) {
    return (
      <div className="flex items-center justify-center gap-2 p-10 text-purple-100/70">
        <Loader2 className="h-5 w-5 animate-spin" /> Loading AI Control Center…
      </div>
    );
  }

  if (denied) {
    return (
      <div className="space-y-6">
        <PageHeader title="AI Control Center" subtitle="Providers, routing, limits and costs for every AI feature" />
        <div className="rounded-3xl border border-white/10 bg-white/[0.03] p-8 text-center text-purple-100/70">
          <Lock className="mx-auto mb-3 h-10 w-10 text-purple-100/45" />
          <p className="font-semibold text-white">You do not have access to the AI Control Center</p>
          <p className="mt-1 text-sm">Configuration managers are set by the deployment (ADMIN_AI_CONFIG_ADMINS). Usage viewers are granted on the AI Settings page.</p>
        </div>
      </div>
    );
  }

  if (!overview || !view || !draft) return null;

  return (
    <div className="space-y-6">
      <PageHeader
        title="AI Control Center"
        subtitle="Providers, routing, limits and estimated costs for every AI feature. Enforced by the server; API keys never leave it."
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <Link href="/admin/ai-settings" className="inline-flex items-center gap-2 rounded-xl border border-white/10 bg-white/[0.06] px-3 py-2 text-sm text-purple-100 hover:bg-white/[0.1]">
              <Cpu className="h-4 w-4" /> Copilot AI Settings
            </Link>
            <Button variant="outline" onClick={loadAll} disabled={loading}>
              <RefreshCcw className={cx("mr-2 h-4 w-4", loading && "animate-spin")} /> Refresh
            </Button>
            {canEdit && (
              <Button onClick={save} disabled={!dirty || saving}>
                {saving ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Save className="mr-2 h-4 w-4" />} Save changes
              </Button>
            )}
          </div>
        }
      />

      {!canEdit && (
        <div className="flex items-start gap-2 rounded-2xl border border-white/10 bg-white/[0.04] p-4 text-sm text-purple-100/75">
          <Lock className="mt-0.5 h-4 w-4 shrink-0" /> Read-only: only AI configuration managers can change these settings.
        </div>
      )}

      <div className={cx("flex items-center justify-between gap-4 rounded-2xl border p-4", draft.master_enabled ? "border-emerald-300/20 bg-emerald-500/10" : "border-rose-300/30 bg-rose-500/15")}>
        <div className="flex items-start gap-3">
          <Power className={cx("mt-0.5 h-5 w-5", draft.master_enabled ? "text-emerald-200" : "text-rose-200")} />
          <div>
            <p className="font-semibold text-white">Master AI switch: {view.settings.master_enabled ? "ON" : "OFF"}</p>
            <p className="text-sm text-purple-100/70">Emergency stop for all AI requests (customer features and Admin Copilot). History is never deleted.</p>
          </div>
        </div>
        {canEdit && (
          <Button variant={view.settings.master_enabled ? "destructive" : "default"} onClick={() => toggleMaster(!view.settings.master_enabled)} disabled={saving}>
            {view.settings.master_enabled ? "Turn off all AI" : "Turn AI on"}
          </Button>
        )}
      </div>

      {overview.budget.warnings.map((w) => (
        <div key={w.code} className={cx("flex items-start gap-2 rounded-2xl border p-4 text-sm", w.level === "critical" ? "border-rose-300/30 bg-rose-500/10 text-rose-50" : w.level === "warning" ? "border-amber-300/25 bg-amber-500/10 text-amber-50" : "border-white/10 bg-white/[0.04] text-purple-50")}>
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" /> {w.message}
        </div>
      ))}

      <nav className="flex flex-wrap gap-2" role="tablist">
        {TABS.map(({ key, label, icon: Icon }) => (
          <button
            key={key}
            role="tab"
            aria-selected={tab === key}
            onClick={() => setTab(key)}
            className={cx("inline-flex items-center gap-2 rounded-xl border px-3 py-2 text-sm transition", tab === key ? "border-purple-300/40 bg-brand-violet/30 text-white" : "border-white/10 bg-white/[0.04] text-purple-100/75 hover:bg-white/[0.08]")}
          >
            <Icon className="h-4 w-4" /> {label}
          </button>
        ))}
      </nav>

      {tab === "overview" && (
        <div className="space-y-6">
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <Stat label="AI requests today" value={num(overview.today.total_today)} sub={`${num(overview.today.customer_today)} customer · ${num(overview.today.copilot_today)} Copilot`} />
            <Stat label="Running now" value={num(overview.today.running)} sub={overview.global_limits.max_concurrent ? `cap ${overview.global_limits.max_concurrent}` : "no global cap"} />
            <Stat label="Est. spend today" value={usd(overview.budget.today_estimated_usd)} sub={overview.budget.daily_threshold_usd ? `threshold ${usd(overview.budget.daily_threshold_usd)}` : "no threshold"} />
            <Stat label="Est. spend this month" value={usd(overview.budget.month_to_date_estimated_usd)} sub={overview.budget.monthly_threshold_usd ? `threshold ${usd(overview.budget.monthly_threshold_usd)}` : "no threshold"} />
          </div>
          <Card title="Operations" icon={<Gauge className="h-5 w-5 text-purple-200" />} description="Effective state: server configuration, the master switch and each operation's switch must all allow it.">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[720px] text-left text-sm">
                <thead className="text-xs uppercase text-purple-100/50">
                  <tr><th className="py-2 pr-3">Operation</th><th className="py-2 pr-3">Status</th><th className="py-2 pr-3">Primary</th><th className="py-2 pr-3">Fallback</th><th className="py-2 pr-3">Notes</th></tr>
                </thead>
                <tbody className="divide-y divide-white/5 text-purple-50/90">
                  {overview.operations.map((op) => (
                    <tr key={op.key}>
                      <td className="py-2 pr-3 font-medium text-white">{op.label}</td>
                      <td className="py-2 pr-3">
                        <Badge ok={op.effective_enabled}>{op.effective_enabled ? "Available" : REASON_LABEL[op.reason || ""] || "Off"}</Badge>
                      </td>
                      <td className="py-2 pr-3">{op.routing.uses_provider ? (op.routing.primary_provider ? `${PROVIDER_LABEL[op.routing.primary_provider]} · ${op.routing.primary_model || "–"}` : "None") : "No AI provider"}</td>
                      <td className="py-2 pr-3">{op.routing.uses_provider ? (op.routing.fallback_provider ? `${PROVIDER_LABEL[op.routing.fallback_provider]} · ${op.routing.fallback_model || "–"}` : "None") : "–"}</td>
                      <td className="py-2 pr-3 text-xs text-purple-100/60">
                        {op.routing.source === "deployment" && "Server default routing. "}
                        {op.routing.source === "copilot_settings" && <Link className="underline" href="/admin/ai-settings">Configured in AI Settings. </Link>}
                        {!op.uses_llm && "Keyword-based, no AI provider calls. "}
                        {(op.routing.problems || []).join(" ")}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>
          <p className="text-xs text-purple-100/50">{overview.estimate_note}</p>
        </div>
      )}

      {tab === "providers" && (
        <div className="grid gap-4 lg:grid-cols-3">
          {overview.providers.map((p) => (
            <Card key={p.provider} title={p.label} icon={<KeyRound className="h-5 w-5 text-purple-200" />}>
              <div className="space-y-3 text-sm">
                <div className="flex flex-wrap gap-2">
                  <Badge ok={p.credential_configured}>{p.credential_configured ? "Credential configured" : "No credential"}</Badge>
                  <Badge ok={draft.provider_enabled[p.provider]}>{draft.provider_enabled[p.provider] ? "Enabled" : "Disabled"}</Badge>
                </div>
                <p className="text-xs text-purple-100/60">Key source: server environment <code>{p.credential_env_var}</code>. The value is never shown.</p>
                <p className="text-purple-100/80">Default model: <span className="text-white">{p.model || "–"}</span></p>
                <p className="text-purple-100/80">Health: <span className="text-white">{p.health?.status || "unknown"}</span></p>
                <p className="text-purple-100/80">Used by: <span className="text-white">{p.used_by.length ? p.used_by.map((k) => FEATURE_LABEL[k] || k).join(", ") : "—"}</span></p>
                <Toggle
                  label="Allow this provider"
                  description="When off, no AI operation calls it (no automatic switch to other providers)."
                  checked={draft.provider_enabled[p.provider]}
                  disabled={!canEdit}
                  onChange={(v) => setDraft({ ...draft, provider_enabled: { ...draft.provider_enabled, [p.provider]: v } })}
                />
              </div>
            </Card>
          ))}
          <p className="text-xs text-purple-100/55 lg:col-span-3">{overview.credentials_note} Connection tests are on the <Link className="underline" href="/admin/ai-settings">AI Settings</Link> page.</p>
        </div>
      )}

      {tab === "routing" && (
        <div className="space-y-4">
          {LLM_FEATURES.map((feature) => {
            const fc = draft.features[feature];
            return (
              <Card key={feature} title={FEATURE_LABEL[feature]} icon={<Route className="h-5 w-5 text-purple-200" />} description="One provider per request. The fallback is used only after a temporary failure (timeout, network, rate limit, outage) of the primary.">
                <div className="grid gap-3 md:grid-cols-3">
                  <label className="block">
                    <span className="mb-1 block text-xs font-medium text-purple-100/70">Primary provider</span>
                    <select className={selectClass} value={fc.primary_provider} disabled={!canEdit}
                      onChange={(e) => setFeature(feature, { primary_provider: e.target.value as AIProvider | "", ...(e.target.value ? {} : { fallback_provider: "", fallback_enabled: false }) })}>
                      <option value="">Server default routing</option>
                      {PROVIDERS.map((p) => <option key={p} value={p}>{PROVIDER_LABEL[p]}</option>)}
                    </select>
                  </label>
                  <label className="block">
                    <span className="mb-1 block text-xs font-medium text-purple-100/70">Fallback provider</span>
                    <select className={selectClass} value={fc.fallback_provider} disabled={!canEdit || !fc.primary_provider}
                      onChange={(e) => setFeature(feature, { fallback_provider: e.target.value as AIProvider | "", fallback_enabled: Boolean(e.target.value) })}>
                      <option value="">No fallback</option>
                      {PROVIDERS.filter((p) => p !== fc.primary_provider).map((p) => <option key={p} value={p}>{PROVIDER_LABEL[p]}</option>)}
                    </select>
                  </label>
                  <div className="pt-5">
                    <Toggle label="Use fallback" checked={fc.fallback_enabled} disabled={!canEdit || !fc.fallback_provider} onChange={(v) => setFeature(feature, { fallback_enabled: v })} />
                  </div>
                  {PROVIDERS.map((p) => (
                    <label key={p} className="block">
                      <span className="mb-1 block text-xs font-medium text-purple-100/70">{PROVIDER_LABEL[p]} model</span>
                      <input className={inputClass} disabled={!canEdit} placeholder={view.providers.find((x) => x.key === p)?.default_model || "Server default"}
                        value={fc.models[p] || ""} onChange={(e) => setFeature(feature, { models: { ...fc.models, [p]: e.target.value } })} />
                    </label>
                  ))}
                  <OptNumber label="Provider timeout (seconds)" value={fc.timeout_seconds} min={5} max={120} disabled={!canEdit} onChange={(v) => setFeature(feature, { timeout_seconds: v })} />
                  <OptNumber label="Retries on temporary failure" value={fc.max_retries} min={0} max={3} disabled={!canEdit} hint="0–3, never unlimited" onChange={(v) => setFeature(feature, { max_retries: v })} />
                </div>
                <p className="mt-3 text-xs text-purple-100/50">Leave the primary on “Server default routing” to keep the deployment’s provider order. Disabled providers or providers without a server key are never used.</p>
              </Card>
            );
          })}
        </div>
      )}

      {tab === "limits" && (
        <div className="space-y-4">
          <Card title="Global limits" icon={<BarChart3 className="h-5 w-5 text-purple-200" />} description="Across every AI request: customer features and Admin Copilot. Empty = no cap; 0 = block.">
            <div className="grid gap-3 md:grid-cols-2">
              <OptNumber label="Daily AI requests (UTC day)" value={draft.global_limits.daily_requests} disabled={!canEdit} onChange={(v) => setDraft({ ...draft, global_limits: { ...draft.global_limits, daily_requests: v } })} />
              <OptNumber label="Max concurrent requests" value={draft.global_limits.max_concurrent} min={1} disabled={!canEdit} onChange={(v) => setDraft({ ...draft, global_limits: { ...draft.global_limits, max_concurrent: v } })} />
            </div>
          </Card>
          {ALL_FEATURES.map((feature) => {
            const fc = draft.features[feature];
            const llm = LLM_FEATURES.includes(feature);
            return (
              <Card key={feature} title={FEATURE_LABEL[feature]} description={llm ? "Applied on top of each user's plan allowance; refused requests are never charged." : "Run limits only: the AI Screener makes no AI provider calls, so token limits do not apply."}>
                <div className="grid gap-3 md:grid-cols-4">
                  <OptNumber label="Daily requests (all users)" value={fc.daily_global} disabled={!canEdit} onChange={(v) => setFeature(feature, { daily_global: v })} />
                  <OptNumber label="Daily requests per user" value={fc.daily_per_user} disabled={!canEdit} onChange={(v) => setFeature(feature, { daily_per_user: v })} />
                  <OptNumber label="Requests per minute per user" value={fc.per_minute_per_user} min={1} disabled={!canEdit} onChange={(v) => setFeature(feature, { per_minute_per_user: v })} />
                  <OptNumber label="Max concurrent" value={fc.max_concurrent} min={1} disabled={!canEdit} onChange={(v) => setFeature(feature, { max_concurrent: v })} />
                  {llm && (
                    <>
                      <OptNumber label="Max input tokens" value={fc.max_input_tokens} min={100} disabled={!canEdit} onChange={(v) => setFeature(feature, { max_input_tokens: v })} />
                      <OptNumber label="Max output tokens" value={fc.max_output_tokens} min={16} disabled={!canEdit} onChange={(v) => setFeature(feature, { max_output_tokens: v })} />
                      <OptNumber label="Max context size (tokens)" value={fc.max_context_tokens} min={100} disabled={!canEdit} hint="Older conversation turns are dropped first" onChange={(v) => setFeature(feature, { max_context_tokens: v })} />
                    </>
                  )}
                </div>
              </Card>
            );
          })}
          <p className="text-xs text-purple-100/50">Admin Copilot limits (per admin, per ticket) are on the <Link className="underline" href="/admin/ai-settings">AI Settings</Link> page; the global limits above also apply to it.</p>
        </div>
      )}

      {tab === "costs" && (
        <div className="space-y-4">
          <Card title="AI usage & estimated costs" icon={<CircleDollarSign className="h-5 w-5 text-purple-200" />}
            actions={
              <select className={`${selectClass} w-36`} value={days} onChange={(e) => setDays(Number(e.target.value))} aria-label="Period">
                {[1, 7, 30, 90].map((d) => <option key={d} value={d}>{d === 1 ? "Today" : `Last ${d} days`}</option>)}
              </select>
            }>
            {!usage ? (
              <div className="flex items-center gap-2 text-purple-100/60"><Loader2 className="h-4 w-4 animate-spin" /> Loading…</div>
            ) : (
              <div className="space-y-5">
                <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  <Stat label="AI requests" value={num(usage.totals.requests)} sub={`${pct(usage.totals.success_rate)} success`} />
                  <Stat label="Tokens" value={num(usage.totals.total_tokens)} sub={`${num(usage.totals.input_tokens)} in · ${num(usage.totals.output_tokens)} out`} />
                  <Stat label="Avg latency" value={usage.totals.avg_latency_ms === null ? "–" : `${num(usage.totals.avg_latency_ms)} ms`} sub={`${pct(usage.totals.fallback_rate)} used fallback`} />
                  <Stat label="Estimated spend" value={usd(usage.totals.estimated_cost_usd)} sub={usage.totals.unpriced_requests ? `${usage.totals.unpriced_requests} unpriced requests` : `${usage.period.start} → ${usage.period.end}`} />
                </div>
                <div>
                  <h3 className="mb-2 text-sm font-semibold text-white">By operation</h3>
                  <UsageTable rows={usage.by_operation} nameOf={(r) => <span>{r.label}{r.usage_scope === "internal" && <span className="ml-1 text-[11px] text-purple-100/50">(internal)</span>}</span>} />
                </div>
                <div>
                  <h3 className="mb-2 text-sm font-semibold text-white">By provider and model</h3>
                  <UsageTable rows={usage.by_provider_model} nameOf={(r) => (
                    <span>{PROVIDER_LABEL[r.provider as AIProvider] || r.provider} · {r.model || "–"}
                      {!r.current_price && <span className="block text-[11px] text-amber-200/80">No price configured</span>}
                    </span>
                  )} />
                </div>
                <div>
                  <h3 className="mb-2 text-sm font-semibold text-white">Daily</h3>
                  <div className="max-h-72 overflow-y-auto">
                    <table className="w-full text-left text-sm">
                      <thead className="text-xs uppercase text-purple-100/50"><tr><th className="py-1 pr-3">Date (UTC)</th><th className="py-1 pr-3">Requests</th><th className="py-1 pr-3">Failed</th><th className="py-1 pr-3">Est. cost</th></tr></thead>
                      <tbody className="divide-y divide-white/5 text-purple-50/90">
                        {[...usage.daily].reverse().map((d) => (
                          <tr key={d.date}><td className="py-1 pr-3">{d.date}</td><td className="py-1 pr-3">{num(d.requests)}</td><td className="py-1 pr-3">{num(d.failed)}</td><td className="py-1 pr-3">{usd(d.estimated_cost_usd)}</td></tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
                <p className="text-xs text-purple-100/50">{usage.estimate_note}</p>
              </div>
            )}
          </Card>

          <Card title="Budget thresholds" icon={<AlertTriangle className="h-5 w-5 text-purple-200" />} description="Warnings at 80% and 100% of estimated spend for all AI (customer + Copilot). 0 = no warning.">
            <div className="grid gap-3 md:grid-cols-2">
              <OptNumber label="Daily threshold (USD)" value={draft.budget.daily_threshold_usd} step={0.01} disabled={!canEdit} onChange={(v) => setDraft({ ...draft, budget: { ...draft.budget, daily_threshold_usd: v ?? 0 } })} />
              <OptNumber label="Monthly threshold (USD)" value={draft.budget.monthly_threshold_usd} step={0.01} disabled={!canEdit} onChange={(v) => setDraft({ ...draft, budget: { ...draft.budget, monthly_threshold_usd: v ?? 0 } })} />
            </div>
          </Card>

          <Card title="Model prices" icon={<CircleDollarSign className="h-5 w-5 text-purple-200" />}
            description="USD per 1M tokens from each provider's price list. Add a dated row when a price changes; older usage keeps the price that applied then. Without a price, cost is shown as unpriced, never guessed."
            actions={canEdit && (
              <Button variant="outline" onClick={() => setPriceRows((rows) => [...rows, { id: `new-${Date.now()}`, provider: "openai", model: "", date: new Date().toISOString().slice(0, 10), input: "", output: "", source: "" }])}>
                <Plus className="mr-2 h-4 w-4" /> Add price
              </Button>
            )}>
            {priceRows.length === 0 ? (
              <p className="text-sm text-purple-100/60">No prices configured.</p>
            ) : (
              <div className="space-y-2">
                {priceRows.map((row) => {
                  const update = (changes: Partial<PriceRow>) => setPriceRows((rows) => rows.map((r) => (r.id === row.id ? { ...r, ...changes } : r)));
                  return (
                    <div key={row.id} className="grid gap-2 rounded-xl border border-white/10 bg-white/[0.03] p-3 md:grid-cols-[120px_1fr_150px_110px_110px_1fr_auto]">
                      <select className={selectClass} value={row.provider} disabled={!canEdit} onChange={(e) => update({ provider: e.target.value as AIProvider })} aria-label="Provider">
                        {PROVIDERS.map((p) => <option key={p} value={p}>{PROVIDER_LABEL[p]}</option>)}
                      </select>
                      <input className={inputClass} placeholder="Model" value={row.model} disabled={!canEdit} onChange={(e) => update({ model: e.target.value })} aria-label="Model" />
                      <input className={inputClass} type="date" value={row.date} disabled={!canEdit} onChange={(e) => update({ date: e.target.value })} aria-label="Effective from" title="Effective from (empty = all dates)" />
                      <input className={inputClass} type="number" min={0} step="0.0001" placeholder="Input / 1M" value={row.input} disabled={!canEdit} onChange={(e) => update({ input: e.target.value === "" ? "" : Number(e.target.value) })} aria-label="Input price per 1M tokens" />
                      <input className={inputClass} type="number" min={0} step="0.0001" placeholder="Output / 1M" value={row.output} disabled={!canEdit} onChange={(e) => update({ output: e.target.value === "" ? "" : Number(e.target.value) })} aria-label="Output price per 1M tokens" />
                      <input className={inputClass} placeholder="Source (e.g. price page, date checked)" maxLength={200} value={row.source} disabled={!canEdit} onChange={(e) => update({ source: e.target.value })} aria-label="Source" />
                      {canEdit && (
                        <button type="button" onClick={() => setPriceRows((rows) => rows.filter((r) => r.id !== row.id))} className="inline-flex h-10 items-center justify-center rounded-xl px-2 text-purple-200 hover:text-rose-200" aria-label="Remove price">
                          <Trash2 className="h-4 w-4" />
                        </button>
                      )}
                    </div>
                  );
                })}
                {pricingState.error && <p className="text-xs text-amber-200">{pricingState.error}</p>}
              </div>
            )}
          </Card>
        </div>
      )}

      {tab === "operations" && (
        <div className="grid gap-4 lg:grid-cols-2">
          {ALL_FEATURES.map((feature) => {
            const op = overview.operations.find((o) => o.key === feature);
            return (
              <Card key={feature} title={FEATURE_LABEL[feature]} icon={<Power className="h-5 w-5 text-purple-200" />}>
                <div className="space-y-3 text-sm">
                  <Toggle
                    label="Available to users"
                    description="Turning this off blocks new requests immediately. Plans, allowances and history are unchanged."
                    checked={draft.features[feature].enabled}
                    disabled={!canEdit}
                    onChange={(v) => setFeature(feature, { enabled: v })}
                  />
                  {op && op.deployment_enabled === false && (
                    <p className="flex items-start gap-2 text-xs text-amber-200"><AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" /> Turned off in the server configuration. It cannot be turned on from here.</p>
                  )}
                  {op && <p className="text-purple-100/70">Effective status: <Badge ok={op.effective_enabled}>{op.effective_enabled ? "Available" : REASON_LABEL[op.reason || ""] || "Off"}</Badge></p>}
                  {feature === "ai_screener" && <p className="text-xs text-purple-100/55">Plan access stays in Pricing Master / Feature Access. The screener is keyword-based and makes no AI provider calls.</p>}
                </div>
              </Card>
            );
          })}
          <Card title="Admin Support Copilot" icon={<Power className="h-5 w-5 text-purple-200" />}>
            <p className="text-sm text-purple-100/70">Copilot switches, operations, per-admin limits and permissions are managed on the <Link className="underline" href="/admin/ai-settings">AI Settings</Link> page. The master switch, provider switches and global limits here also apply to it. Copilot usage is internal and never counts against customer quotas.</p>
          </Card>
        </div>
      )}
    </div>
  );
}

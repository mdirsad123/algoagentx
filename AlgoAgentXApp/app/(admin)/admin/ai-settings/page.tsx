"use client";

import { ReactNode, useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  CircleDollarSign,
  KeyRound,
  Loader2,
  Lock,
  PlugZap,
  RefreshCcw,
  Save,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Users,
  XCircle,
} from "lucide-react";
import Link from "next/link";
import { toast } from "sonner";

import { PageHeader } from "@/components/ui/PageHeader";
import { Button } from "@/components/ui/button";
import { cx, errorMessage, formatDate } from "@/components/admin/support/shared";
import {
  adminCopilotApi,
  AdminAISettings,
  AIProvider,
  AISettingsUpdate,
  AISettingsView,
  CopilotOperation,
  ModelPrice,
  ProviderStatus,
  UsageReport,
} from "@/lib/api/admin-copilot";
import { parseApiError } from "@/lib/api/error";

const PROVIDERS: AIProvider[] = ["openai", "anthropic", "cohere"];
const HEALTH_TONE: Record<string, string> = {
  healthy: "text-emerald-300",
  degraded: "text-amber-300",
  failing: "text-rose-300",
  unknown: "text-purple-100/50",
};

function Card({ title, icon, children, description }: { title: string; icon: ReactNode; children: ReactNode; description?: string }) {
  return (
    <section className="rounded-3xl border border-white/10 bg-white/[0.03] p-5">
      <h2 className="flex items-center gap-2 text-lg font-semibold text-white">
        {icon}
        {title}
      </h2>
      {description && <p className="mt-1 text-sm text-purple-100/60">{description}</p>}
      <div className="mt-4">{children}</div>
    </section>
  );
}

function Toggle({ label, description, checked, onChange, disabled }: { label: string; description?: string; checked: boolean; onChange: (v: boolean) => void; disabled?: boolean }) {
  return (
    <label className={cx("flex items-start justify-between gap-4 rounded-xl border border-white/10 bg-white/[0.04] p-3", disabled ? "opacity-50" : "cursor-pointer")}>
      <span>
        <span className="block text-sm font-medium text-white">{label}</span>
        {description && <span className="mt-0.5 block text-xs text-purple-100/60">{description}</span>}
      </span>
      <span className="relative mt-0.5 inline-flex shrink-0 items-center">
        <input type="checkbox" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} className="peer sr-only" />
        <span className="h-6 w-11 rounded-full bg-white/10 transition peer-checked:bg-brand-violet" />
        <span className="absolute left-0.5 top-0.5 h-5 w-5 rounded-full bg-white transition peer-checked:translate-x-5" />
      </span>
    </label>
  );
}

function NumberField({ label, value, onChange, min = 0, max, step = 1, hint }: { label: string; value: number | ""; onChange: (v: number | "") => void; min?: number; max?: number; step?: number; hint?: string }) {
  return (
    <label className="block">
      <span className="mb-1 block text-xs font-medium text-purple-100/70">{label}</span>
      <input
        type="number"
        value={value}
        min={min}
        max={max}
        step={step}
        onChange={(e) => onChange(e.target.value === "" ? "" : Number(e.target.value))}
        className="h-10 w-full rounded-xl border border-white/10 bg-white/[0.07] px-3 text-sm text-white outline-none focus:border-purple-300/50"
      />
      {hint && <span className="mt-1 block text-[11px] text-purple-100/45">{hint}</span>}
    </label>
  );
}

const selectClass = "h-10 w-full rounded-xl border border-white/10 bg-white/[0.07] px-3 text-sm text-white outline-none focus:border-purple-300/50 [&_option]:bg-slate-950";
const usd = (value: number | null | undefined) => (value === null || value === undefined ? "–" : `$${value.toFixed(value < 1 ? 4 : 2)}`);

export default function AdminAISettingsPage() {
  const [view, setView] = useState<AISettingsView | null>(null);
  const [draft, setDraft] = useState<AdminAISettings | null>(null);
  const [prices, setPrices] = useState<Record<string, { input: number | ""; output: number | "" }>>({});
  const [usage, setUsage] = useState<UsageReport | null>(null);
  const [days, setDays] = useState(30);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState<AIProvider | null>(null);
  const [mode, setMode] = useState<"manager" | "viewer" | "denied">("manager");

  const applyView = (next: AISettingsView) => {
    setView(next);
    setDraft(structuredClone(next.settings));
    const entries: Record<string, { input: number | ""; output: number | "" }> = {};
    Object.entries(next.settings.pricing || {}).forEach(([key, p]) => (entries[key] = { input: p.input_per_1m, output: p.output_per_1m }));
    PROVIDERS.forEach((p) => {
      const key = `${p}:${next.settings.models[p] || next.providers.find((x) => x.provider === p)?.default_model || ""}`;
      if (!key.endsWith(":") && !entries[key]) entries[key] = { input: "", output: "" };
    });
    setPrices(entries);
  };

  const loadUsage = useCallback(async (period: number) => {
    try {
      setUsage(await adminCopilotApi.usage(period));
    } catch {
      setUsage(null);
    }
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      applyView(await adminCopilotApi.getSettings());
      setMode("manager");
      await loadUsage(days);
    } catch (err) {
      if (parseApiError(err).status === 403) {
        try {
          setUsage(await adminCopilotApi.usage(days));
          setMode("viewer");
        } catch {
          setMode("denied");
        }
      } else {
        toast.error(errorMessage(err, "Failed to load AI settings"));
      }
    } finally {
      setLoading(false);
    }
  }, [days, loadUsage]);

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const dirty = useMemo(() => Boolean(view && draft && JSON.stringify(view.settings) !== JSON.stringify({ ...draft, pricing: buildPricing(prices, view.settings.pricing) })), [view, draft, prices]);

  const patch = <K extends keyof AdminAISettings>(key: K, value: AdminAISettings[K]) => setDraft((d) => (d ? { ...d, [key]: value } : d));

  const save = async () => {
    if (!draft) return;
    setSaving(true);
    try {
      // AI Control Center fields (master switch, routing, limits, budget) are edited on their own page:
      // never send them back from here, so a stale copy cannot overwrite a newer change.
      const payload: Record<string, unknown> = { ...draft, pricing: buildPricing(prices, view?.settings.pricing) };
      CONTROL_CENTER_FIELDS.forEach((key) => delete payload[key]);
      const next = await adminCopilotApi.updateSettings(payload as AISettingsUpdate);
      applyView(next);
      toast.success("AI settings saved");
    } catch (err) {
      toast.error(errorMessage(err, "Could not save AI settings"));
    } finally {
      setSaving(false);
    }
  };

  const test = async (provider: AIProvider) => {
    setTesting(provider);
    try {
      const result = await adminCopilotApi.testProvider(provider);
      if (result.ok) toast.success(`${provider}: OK (${result.model}, ${result.latency_ms} ms)`);
      else toast.error(`${provider}: ${result.message || result.error}`);
    } catch (err) {
      toast.error(errorMessage(err, "Provider test failed"));
    } finally {
      setTesting(null);
    }
  };

  if (loading) {
    return (
      <div className="flex min-h-[50vh] items-center justify-center text-purple-100/70">
        <Loader2 className="mr-2 h-5 w-5 animate-spin" /> Loading AI settings…
      </div>
    );
  }

  if (mode === "denied") {
    return (
      <div className="space-y-6">
        <PageHeader title="AI Settings" subtitle="Admin Support Copilot configuration" />
        <div className="rounded-3xl border border-white/10 bg-white/[0.03] p-8 text-center text-purple-100/70">
          <Lock className="mx-auto mb-3 h-10 w-10 text-purple-100/45" />
          <p className="font-semibold text-white">You do not have access to AI settings</p>
          <p className="mt-1 text-sm">Configuration managers are set by the deployment (ADMIN_AI_CONFIG_ADMINS). Usage viewers are granted by a manager.</p>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6 pb-24">
      <PageHeader
        title="AI Settings"
        subtitle="Admin Support Copilot: providers, limits, costs and permissions. API keys stay on the server."
        actions={
          <Link href="/admin/ai-control-center" className="inline-flex items-center gap-2 rounded-xl border border-white/10 bg-white/[0.06] px-3 py-2 text-sm text-purple-100 hover:bg-white/[0.1]">
            <SlidersHorizontal className="h-4 w-4" /> AI Control Center
          </Link>
        }
      />

      {mode === "manager" && view && draft && (
        <>
          {view.problems.length > 0 && (
            <div className="flex items-start gap-2 rounded-2xl border border-amber-300/25 bg-amber-500/10 p-4 text-sm text-amber-50">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
              <div>
                <p className="font-semibold">The Copilot cannot run yet</p>
                <ul className="mt-1 list-disc pl-5">{view.problems.map((p) => <li key={p}>{p}</li>)}</ul>
              </div>
            </div>
          )}

          <Card title="General" icon={<Sparkles className="h-5 w-5 text-purple-200" />}>
            <div className="grid gap-3 md:grid-cols-2">
              <Toggle label="AI enabled" description="Master switch for admin AI features." checked={draft.enabled} onChange={(v) => patch("enabled", v)} />
              <Toggle label="Support Copilot enabled" description="Show and allow Copilot actions on tickets." checked={draft.copilot_enabled} onChange={(v) => patch("copilot_enabled", v)} />
              <label className="block">
                <span className="mb-1 block text-xs font-medium text-purple-100/70">Primary provider</span>
                <select value={draft.primary_provider} onChange={(e) => patch("primary_provider", e.target.value as AIProvider | "")} className={selectClass}>
                  <option value="">Not selected</option>
                  {view.providers.map((p) => (
                    <option key={p.provider} value={p.provider}>
                      {p.label}{p.credential_configured ? "" : " (key not configured)"}
                    </option>
                  ))}
                </select>
              </label>
              <label className="block">
                <span className="mb-1 block text-xs font-medium text-purple-100/70">Fallback provider (temporary failures only)</span>
                <select value={draft.fallback_provider} onChange={(e) => patch("fallback_provider", e.target.value as AIProvider | "")} className={selectClass}>
                  <option value="">None</option>
                  {view.providers.filter((p) => p.provider !== draft.primary_provider).map((p) => (
                    <option key={p.provider} value={p.provider}>
                      {p.label}{p.credential_configured ? "" : " (key not configured)"}
                    </option>
                  ))}
                </select>
              </label>
              <Toggle label="Use fallback" description="Only for timeouts, network errors, provider outages and rate limits. Invalid keys or requests never fail over." checked={draft.fallback_enabled} onChange={(v) => patch("fallback_enabled", v)} />
            </div>
          </Card>

          <Card title="Providers" icon={<PlugZap className="h-5 w-5 text-purple-200" />} description={view.credentials_note}>
            <div className="grid gap-3 lg:grid-cols-3">
              {view.providers.map((p: ProviderStatus) => (
                <div key={p.provider} className={cx("rounded-2xl border p-4", p.role === "primary" ? "border-purple-300/40 bg-purple-500/10" : "border-white/10 bg-white/[0.04]")}>
                  <div className="flex items-center justify-between gap-2">
                    <p className="font-semibold text-white">{p.label}</p>
                    {p.role && <span className="rounded-full bg-white/10 px-2 py-0.5 text-[10px] font-semibold uppercase text-purple-100">{p.role}</span>}
                  </div>
                  <p className={cx("mt-2 flex items-center gap-1.5 text-xs", p.credential_configured ? "text-emerald-300" : "text-amber-300")}>
                    <KeyRound className="h-3.5 w-3.5" />
                    {p.credential_configured ? "Credential configured" : `Not configured (${p.credential_env_var})`}
                  </p>
                  <label className="mt-3 block">
                    <span className="mb-1 block text-[11px] font-medium text-purple-100/60">Model</span>
                    <input
                      value={draft.models[p.provider] ?? ""}
                      placeholder={p.default_model}
                      onChange={(e) => patch("models", { ...draft.models, [p.provider]: e.target.value.trim() })}
                      className="h-9 w-full rounded-lg border border-white/10 bg-white/[0.07] px-2 font-mono text-xs text-white outline-none focus:border-purple-300/50"
                    />
                  </label>
                  {p.health && (
                    <p className="mt-2 text-[11px] text-purple-100/60">
                      <span className={cx("font-semibold capitalize", HEALTH_TONE[p.health.state])}>{p.health.state}</span> · last {p.health.window_hours}h: {p.health.successes} ok / {p.health.failures} failed
                      {p.health.avg_latency_ms ? ` · ${(p.health.avg_latency_ms / 1000).toFixed(1)}s avg` : ""}
                      {p.health.last_error ? ` · last error: ${p.health.last_error}` : ""}
                    </p>
                  )}
                  <Button
                    onClick={() => test(p.provider)}
                    disabled={!p.credential_configured || testing !== null}
                    className="mt-3 h-8 rounded-lg border border-white/10 bg-white/10 px-3 text-xs text-white hover:bg-white/15"
                  >
                    {testing === p.provider ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <PlugZap className="mr-1.5 h-3.5 w-3.5" />} Test connection
                  </Button>
                </div>
              ))}
            </div>
          </Card>

          <Card title="Usage controls" icon={<SlidersHorizontal className="h-5 w-5 text-purple-200" />} description="Separate from customer AI quotas and credits. Admin Copilot never charges customers.">
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <NumberField label="Daily requests (all admins)" value={draft.limits.daily_global} onChange={(v) => patch("limits", { ...draft.limits, daily_global: Number(v || 0) })} />
              <NumberField label="Daily requests per admin" value={draft.limits.daily_per_admin} onChange={(v) => patch("limits", { ...draft.limits, daily_per_admin: Number(v || 0) })} />
              <NumberField label="Daily requests per ticket" value={draft.limits.daily_per_ticket} onChange={(v) => patch("limits", { ...draft.limits, daily_per_ticket: Number(v || 0) })} />
              <NumberField label="Requests per minute per admin" min={1} value={draft.limits.per_minute_per_admin} onChange={(v) => patch("limits", { ...draft.limits, per_minute_per_admin: Number(v || 1) })} />
              <NumberField label="Max input tokens" min={500} max={50000} value={draft.max_input_tokens} onChange={(v) => patch("max_input_tokens", Number(v || 0))} />
              <NumberField label="Max output tokens" min={100} max={4000} value={draft.max_output_tokens} onChange={(v) => patch("max_output_tokens", Number(v || 0))} />
              <NumberField label="Max conversation messages" min={2} max={100} value={draft.max_context_messages} onChange={(v) => patch("max_context_messages", Number(v || 0))} />
              <NumberField label="Request timeout (seconds)" min={5} max={120} value={draft.request_timeout_seconds} onChange={(v) => patch("request_timeout_seconds", Number(v || 0))} />
            </div>
            <div className="mt-4 overflow-x-auto">
              <table className="w-full min-w-[480px] text-sm">
                <thead>
                  <tr className="text-left text-xs text-purple-100/55">
                    <th className="py-2 font-medium">Operation</th>
                    <th className="py-2 font-medium">Enabled</th>
                    <th className="py-2 font-medium">Daily cap (all admins, 0 = none)</th>
                  </tr>
                </thead>
                <tbody>
                  {view.operations.map((op) => (
                    <tr key={op.key} className="border-t border-white/5">
                      <td className="py-2 text-white">{op.label}</td>
                      <td className="py-2">
                        <input type="checkbox" checked={draft.operations[op.key]} onChange={(e) => patch("operations", { ...draft.operations, [op.key]: e.target.checked })} className="h-4 w-4 accent-purple-500" aria-label={`${op.label} enabled`} />
                      </td>
                      <td className="py-2">
                        <input
                          type="number"
                          min={0}
                          value={draft.limits.operation_daily[op.key as CopilotOperation] ?? 0}
                          onChange={(e) => patch("limits", { ...draft.limits, operation_daily: { ...draft.limits.operation_daily, [op.key]: Number(e.target.value || 0) } })}
                          className="h-8 w-28 rounded-lg border border-white/10 bg-white/[0.07] px-2 text-xs text-white outline-none"
                          aria-label={`${op.label} daily cap`}
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>

          <Card title="Cost controls" icon={<CircleDollarSign className="h-5 w-5 text-purple-200" />} description="Enter prices from your provider's price list (USD per 1M tokens). Without a price, cost is shown as unknown — never guessed.">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[520px] text-sm">
                <thead>
                  <tr className="text-left text-xs text-purple-100/55">
                    <th className="py-2 font-medium">Provider:model</th>
                    <th className="py-2 font-medium">Input $/1M</th>
                    <th className="py-2 font-medium">Output $/1M</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(prices).map(([key, price]) => (
                    <tr key={key} className="border-t border-white/5">
                      <td className="py-2 font-mono text-xs text-white">{key}</td>
                      {(["input", "output"] as const).map((side) => (
                        <td key={side} className="py-2">
                          <input
                            type="number"
                            min={0}
                            step="0.01"
                            value={price[side]}
                            placeholder="not set"
                            onChange={(e) => setPrices((prev) => ({ ...prev, [key]: { ...prev[key], [side]: e.target.value === "" ? "" : Number(e.target.value) } }))}
                            className="h-8 w-28 rounded-lg border border-white/10 bg-white/[0.07] px-2 text-xs text-white outline-none placeholder:text-purple-100/35"
                            aria-label={`${key} ${side} price`}
                          />
                        </td>
                      ))}
                      <td className="py-2 text-right">
                        <button type="button" onClick={() => setPrices((prev) => ({ ...prev, [key]: { input: "", output: "" } }))} className="text-xs text-purple-200 hover:text-white">Clear</button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="mt-4 grid gap-3 sm:grid-cols-2">
              <NumberField label="Daily cost alert (USD, 0 = off)" step={0.5} value={draft.costs.daily_threshold_usd} onChange={(v) => patch("costs", { ...draft.costs, daily_threshold_usd: Number(v || 0) })} hint="Configuration managers and usage viewers are notified once per day." />
              <NumberField label="Monthly cost alert (USD, 0 = off)" step={1} value={draft.costs.monthly_threshold_usd} onChange={(v) => patch("costs", { ...draft.costs, monthly_threshold_usd: Number(v || 0) })} hint="Notified once per month." />
            </div>
          </Card>

          <Card title="Permissions" icon={<Users className="h-5 w-5 text-purple-200" />}>
            <div className="space-y-4">
              <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
                <p className="flex items-center gap-1.5 text-sm font-semibold text-white"><ShieldCheck className="h-4 w-4 text-purple-200" /> Configuration managers</p>
                <p className="mt-1 text-xs text-purple-100/60">Set by the deployment in <code className="font-mono">{view.config_managers_env_var}</code>. Only they can change these settings, after a recent password + OTP sign-in.</p>
                <p className="mt-2 text-sm text-purple-50">{view.config_managers.map((a) => a.name || a.email).join(", ") || "None"}</p>
              </div>
              <label className="block max-w-sm">
                <span className="mb-1 block text-xs font-medium text-purple-100/70">Who can use the Copilot</span>
                <select value={draft.permissions.copilot_users} onChange={(e) => patch("permissions", { ...draft.permissions, copilot_users: e.target.value as "all_admins" | "listed" })} className={selectClass}>
                  <option value="all_admins">All admins</option>
                  <option value="listed">Only selected admins</option>
                </select>
              </label>
              <div className="grid gap-3 lg:grid-cols-3">
                {(
                  [
                    ["copilot_user_ids", "Copilot users", draft.permissions.copilot_users !== "listed"],
                    ["usage_viewer_ids", "Can view usage & costs", false],
                    ["knowledge_manager_ids", "Knowledge base: edit & upload", false],
                    ["kb_publisher_ids", "Knowledge base: publish & archive", false],
                    ["analytics_viewer_ids", "Support analytics", false],
                    ["performance_viewer_ids", "Admin performance (management)", false],
                    ["ai_reviewer_ids", "AI quality review", false],
                  ] as const
                ).map(([field, label, disabled]) => (
                  <fieldset key={field} disabled={disabled} className={cx("rounded-2xl border border-white/10 bg-white/[0.04] p-3", disabled && "opacity-50")}>
                    <legend className="px-1 text-xs font-semibold text-purple-100/70">{label}</legend>
                    <div className="max-h-48 space-y-1 overflow-y-auto">
                      {view.admins.map((admin) => {
                        const ids = draft.permissions[field];
                        const checked = ids.includes(admin.id.toLowerCase());
                        return (
                          <label key={admin.id} className="flex items-center gap-2 text-xs text-purple-50">
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={(e) =>
                                patch("permissions", {
                                  ...draft.permissions,
                                  [field]: e.target.checked ? [...ids, admin.id.toLowerCase()] : ids.filter((id) => id !== admin.id.toLowerCase()),
                                })
                              }
                              className="h-3.5 w-3.5 accent-purple-500"
                            />
                            <span className="truncate">{admin.name}</span>
                            <span className="truncate text-purple-100/45">{admin.email}</span>
                          </label>
                        );
                      })}
                    </div>
                  </fieldset>
                ))}
              </div>
            </div>
          </Card>
        </>
      )}

      <Card title="Usage & costs" icon={<BarChart3 className="h-5 w-5 text-purple-200" />} description={usage?.cost_note}>
        <div className="mb-4 flex items-center gap-2">
          <select
            value={days}
            onChange={(e) => {
              const next = Number(e.target.value);
              setDays(next);
              loadUsage(next);
            }}
            className="h-9 rounded-xl border border-white/10 bg-white/[0.07] px-3 text-sm text-white [&_option]:bg-slate-950"
            aria-label="Usage period"
          >
            <option value={7}>Last 7 days</option>
            <option value={30}>Last 30 days</option>
            <option value={90}>Last 90 days</option>
          </select>
          <Button onClick={() => loadUsage(days)} className="h-9 rounded-xl border border-white/10 bg-white/10 px-3 text-white hover:bg-white/15" aria-label="Refresh usage">
            <RefreshCcw className="h-4 w-4" />
          </Button>
          {usage && <span className="text-xs text-purple-100/50">Updated {formatDate(usage.generated_at)}</span>}
        </div>
        {!usage ? (
          <p className="text-sm text-purple-100/60">Usage data is not available.</p>
        ) : (
          <div className="space-y-5">
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              {(
                [
                  ["Today", usage.today, usage.thresholds.daily_usd, usage.thresholds.daily_reached],
                  ["This month", usage.month, usage.thresholds.monthly_usd, usage.thresholds.monthly_reached],
                ] as const
              ).map(([label, bucket, threshold, reached]) => (
                <div key={label} className={cx("rounded-2xl border p-4 sm:col-span-1 lg:col-span-2", reached ? "border-rose-300/30 bg-rose-500/10" : "border-white/10 bg-white/[0.04]")}>
                  <p className="text-xs text-purple-100/60">{label}</p>
                  <div className="mt-1 flex flex-wrap items-baseline gap-x-5 gap-y-1">
                    <span className="text-2xl font-bold text-white">{bucket.requests}</span>
                    <span className="text-xs text-purple-100/60">requests</span>
                    <span className="text-sm text-white">{bucket.total_tokens.toLocaleString()} tokens</span>
                    <span className="text-sm font-semibold text-white">{usd(bucket.estimated_cost_usd)} est.</span>
                  </div>
                  <p className="mt-1 text-[11px] text-purple-100/50">
                    {bucket.success} ok · {bucket.failed} failed · {bucket.invalid_output} invalid · {bucket.fallback_used} fallback
                    {bucket.unpriced_requests ? ` · ${bucket.unpriced_requests} without pricing` : ""}
                    {threshold ? ` · alert at ${usd(threshold)}` : ""}
                  </p>
                  {reached && <p className="mt-1 flex items-center gap-1 text-xs text-rose-200"><AlertTriangle className="h-3.5 w-3.5" /> Cost threshold reached</p>}
                </div>
              ))}
            </div>

            <DailyBars data={usage.daily} />

            <div className="grid gap-4 xl:grid-cols-3">
              <BreakdownTable title="By provider" rows={usage.by_provider.map((r) => ({ key: r.provider, label: r.label, ...r }))} />
              <BreakdownTable title="By operation" rows={usage.by_operation.map((r) => ({ key: r.operation, label: r.label, ...r }))} />
              <BreakdownTable title="By admin" rows={usage.by_admin.map((r) => ({ key: r.admin_id || "deleted", label: r.name, ...r }))} />
            </div>
          </div>
        )}
      </Card>

      {mode === "manager" && draft && (
        <div className="fixed bottom-4 left-1/2 z-30 flex w-[min(94vw,560px)] -translate-x-1/2 items-center justify-between gap-3 rounded-2xl border border-white/10 bg-navy-900/95 px-4 py-3 shadow-elevated backdrop-blur">
          <span className="flex items-center gap-1.5 text-sm text-purple-100/75">
            {dirty ? <><XCircle className="h-4 w-4 text-amber-300" /> Unsaved changes</> : <><CheckCircle2 className="h-4 w-4 text-emerald-300" /> Saved</>}
          </span>
          <div className="flex gap-2">
            <Button disabled={!dirty || saving} onClick={() => view && applyView(view)} className="h-9 rounded-xl border border-white/10 bg-white/10 px-3 text-white hover:bg-white/15">Discard</Button>
            <Button disabled={!dirty || saving} onClick={save} className="h-9 rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet px-4 text-white hover:opacity-95">
              {saving ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Save className="mr-2 h-4 w-4" />} Save
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

const CONTROL_CENTER_FIELDS = ["master_enabled", "provider_enabled", "features", "global_limits", "budget"];

function buildPricing(prices: Record<string, { input: number | ""; output: number | "" }>, current: Record<string, ModelPrice> = {}) {
  const out: Record<string, ModelPrice> = {};
  Object.entries(prices).forEach(([key, p]) => {
    // Keep the dated-price metadata (effective date, source) managed in the AI Control Center.
    if (p.input !== "" && p.output !== "") out[key] = { ...current[key], input_per_1m: Number(p.input), output_per_1m: Number(p.output) };
  });
  return out;
}

function DailyBars({ data }: { data: UsageReport["daily"] }) {
  const max = Math.max(1, ...data.map((d) => d.requests));
  return (
    <div>
      <p className="mb-2 text-xs font-medium text-purple-100/60">Requests per day</p>
      <div className="flex h-24 items-end gap-0.5" role="img" aria-label="Requests per day chart">
        {data.map((d) => (
          <div
            key={d.date}
            title={`${d.date}: ${d.requests} requests, ${d.total_tokens.toLocaleString()} tokens, ${usd(d.estimated_cost_usd)}`}
            className="flex-1 rounded-t bg-gradient-to-t from-brand-purple to-brand-violet opacity-80 hover:opacity-100"
            style={{ height: `${Math.max(d.requests ? 4 : 1, (d.requests / max) * 100)}%`, opacity: d.requests ? undefined : 0.15 }}
          />
        ))}
      </div>
    </div>
  );
}

function BreakdownTable({ title, rows }: { title: string; rows: Array<{ key: string; label: string; requests: number; total_tokens: number; estimated_cost_usd: number; failed: number }> }) {
  return (
    <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-3">
      <p className="mb-2 text-xs font-semibold uppercase tracking-wide text-purple-100/55">{title}</p>
      {rows.length === 0 ? (
        <p className="text-xs text-purple-100/45">No requests in this period.</p>
      ) : (
        <table className="w-full text-xs">
          <thead>
            <tr className="text-left text-purple-100/45">
              <th className="pb-1 font-medium" />
              <th className="pb-1 text-right font-medium">Req</th>
              <th className="pb-1 text-right font-medium">Tokens</th>
              <th className="pb-1 text-right font-medium">Est. $</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.key} className="border-t border-white/5">
                <td className="max-w-[140px] truncate py-1 text-white" title={r.label}>{r.label}</td>
                <td className="py-1 text-right text-purple-50">
                  {r.requests}
                  {r.failed ? <span className="text-rose-300"> ({r.failed}✕)</span> : null}
                </td>
                <td className="py-1 text-right text-purple-50">{r.total_tokens.toLocaleString()}</td>
                <td className="py-1 text-right text-purple-50">{usd(r.estimated_cost_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

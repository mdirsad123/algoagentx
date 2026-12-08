"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Edit, Plus, RefreshCw, ReceiptText, Save, Search, X } from "lucide-react";
import { toast } from "sonner";
import { adminApi, type AdminCreditRule, type AdminCreditRulePayload, type CreditRuleMarket, type CreditRuleOperationType } from "@/lib/api/admin";
import { GlassCard } from "@/components/ui/GlassCard";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";

/**
 * Credit expense rules (formerly the standalone /admin/credit-rules page), now managed from the
 * Admin Credits page. Same API calls, payload normalisation and validation as before; the backend
 * remains the source of truth for how rules are matched and how credits are charged.
 */

export const emptyCreditRuleForm: AdminCreditRulePayload = {
  name: "",
  operation_type: "BACKTEST",
  market: "ALL",
  instrument_symbol: "",
  timeframe: "",
  base_credits: 1,
  per_1000_candles_credits: 1,
  min_credits: 1,
  max_credits: null,
  advanced_filter_multiplier: 1,
  is_active: true,
  priority: 100,
};

export function normalizeCreditRule(form: AdminCreditRulePayload): AdminCreditRulePayload {
  const blank = (value: any) => value === "" || value === undefined ? null : value;
  return {
    ...form,
    name: String(form.name || "").trim(),
    operation_type: (String(form.operation_type || "BACKTEST").trim().toUpperCase() || "BACKTEST") as CreditRuleOperationType,
    market: (String(form.market || "").trim().toUpperCase() || null) as CreditRuleMarket | null,
    instrument_symbol: String(form.instrument_symbol || "").trim().toUpperCase() || null,
    timeframe: String(form.timeframe || "").trim().toUpperCase() || null,
    base_credits: Number(form.base_credits || 0),
    per_1000_candles_credits: Number(form.per_1000_candles_credits || 0),
    min_credits: Number(form.min_credits || 0),
    max_credits: blank(form.max_credits) == null ? null : Number(form.max_credits),
    advanced_filter_multiplier: Number(form.advanced_filter_multiplier || 1),
    priority: Number(form.priority || 100),
  };
}

export function creditRuleToForm(rule: AdminCreditRule): AdminCreditRulePayload {
  return {
    name: rule.name,
    operation_type: rule.operation_type,
    market: rule.market || "",
    instrument_symbol: rule.instrument_symbol || "",
    timeframe: rule.timeframe || "",
    base_credits: Number(rule.base_credits || 0),
    per_1000_candles_credits: Number(rule.per_1000_candles_credits || 0),
    min_credits: Number(rule.min_credits || 0),
    max_credits: rule.max_credits ?? null,
    advanced_filter_multiplier: Number(rule.advanced_filter_multiplier || 1),
    is_active: Boolean(rule.is_active),
    priority: Number(rule.priority || 100),
  };
}

export function validateCreditRule(form: AdminCreditRulePayload) {
  if (!String(form.name || "").trim()) return "Rule name is required";
  if (Number(form.base_credits) < 0) return "Base credits must be 0 or greater";
  if (Number(form.per_1000_candles_credits) < 0) return "Per 1000 candles cost must be 0 or greater";
  if (Number(form.min_credits) < 0) return "Min credits must be 0 or greater";
  if (form.max_credits != null && Number(form.max_credits) < Number(form.min_credits)) return "Max credits must be greater than or equal to min credits";
  if (Number(form.advanced_filter_multiplier) <= 0) return "Advanced filter multiplier must be greater than 0";
  if (Number(form.priority) <= 0) return "Priority must be positive";
  return null;
}

export function creditRuleStats(items: AdminCreditRule[]) {
  return {
    total: items.length,
    active: items.filter((item) => item.is_active).length,
    backtest: items.filter((item) => item.operation_type === "BACKTEST").length,
    custom: items.filter((item) => item.instrument_symbol || item.timeframe || (item.market && item.market !== "ALL")).length,
  };
}

const fieldClass = "border-white/10 bg-white/10 text-white";
const selectClass = "h-10 w-full rounded-md border border-white/10 bg-navy-700 px-3 text-sm text-white";

function RuleForm({ form, setForm, saving, mode, onSubmit, onCancel }: {
  form: AdminCreditRulePayload;
  setForm: (next: AdminCreditRulePayload) => void;
  saving: boolean;
  mode: "create" | "edit";
  onSubmit: () => void;
  onCancel?: () => void;
}) {
  const update = (patch: Partial<AdminCreditRulePayload>) => setForm({ ...form, ...patch });
  return (
    <GlassCard className="min-w-0 rounded-2xl border border-white/10 p-4 hover:scale-100 sm:p-5" hoverEffect={false}>
      <div className="mb-4 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <h3 className="flex items-center gap-2 text-lg font-semibold text-white"><ReceiptText className="h-5 w-5 text-cyan-300" />{mode === "create" ? "Create Credit Rule" : "Edit Credit Rule"}</h3>
          <p className="mt-1 text-sm text-purple-100/65">Control backtest credit usage by market, instrument, timeframe, candle count, and filters.</p>
        </div>
        {onCancel && <Button variant="outline" className="shrink-0 gap-2 border-white/15 bg-white/5 text-white hover:bg-white/10" onClick={onCancel}><X className="h-4 w-4" />Cancel</Button>}
      </div>

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <div className="space-y-2"><Label>Rule name</Label><Input value={form.name} onChange={(e) => update({ name: e.target.value })} placeholder="Default Backtest Candle Rule" className={fieldClass} /></div>
        <div className="space-y-2"><Label>Operation</Label><select aria-label="Operation" value={form.operation_type} onChange={(e) => update({ operation_type: e.target.value as CreditRuleOperationType })} className={selectClass}><option value="BACKTEST">Backtest</option><option value="AI_SCREENER">AI Screener</option><option value="BACKTEST_AI_ANALYSIS">Backtest AI Analysis</option><option value="SUPPORT_AI">Support AI</option><option value="LIVE_DEPLOYMENT">Live Deployment</option><option value="OTHER">Other</option></select></div>
        <div className="space-y-2"><Label>Market</Label><select aria-label="Market" value={form.market || ""} onChange={(e) => update({ market: e.target.value as CreditRuleMarket })} className={selectClass}><option value="">Any</option><option value="ALL">All</option><option value="FOREX">Forex</option><option value="INDIAN">Indian</option><option value="CRYPTO">Crypto</option></select></div>
        <div className="space-y-2"><Label>Instrument optional</Label><Input value={form.instrument_symbol || ""} onChange={(e) => update({ instrument_symbol: e.target.value.toUpperCase() })} placeholder="XAUUSD" className={fieldClass} /></div>
        <div className="space-y-2"><Label>Timeframe optional</Label><Input value={form.timeframe || ""} onChange={(e) => update({ timeframe: e.target.value.toUpperCase() })} placeholder="5M / M5 / 15M" className={fieldClass} /></div>
        <div className="space-y-2"><Label>Priority</Label><Input type="number" min={1} value={form.priority} onChange={(e) => update({ priority: Number(e.target.value) })} className={fieldClass} /></div>
        <div className="space-y-2"><Label>Base credits</Label><Input type="number" min={0} value={form.base_credits} onChange={(e) => update({ base_credits: Number(e.target.value) })} className={fieldClass} /></div>
        <div className="space-y-2"><Label>Per 1000 candles</Label><Input type="number" min={0} step="0.01" value={form.per_1000_candles_credits} onChange={(e) => update({ per_1000_candles_credits: Number(e.target.value) })} className={fieldClass} /></div>
        <div className="space-y-2"><Label>Advanced filter multiplier</Label><Input type="number" min={0.01} step="0.01" value={form.advanced_filter_multiplier} onChange={(e) => update({ advanced_filter_multiplier: Number(e.target.value) })} className={fieldClass} /></div>
        <div className="space-y-2"><Label>Min credits</Label><Input type="number" min={0} value={form.min_credits} onChange={(e) => update({ min_credits: Number(e.target.value) })} className={fieldClass} /></div>
        <div className="space-y-2"><Label>Max credits optional</Label><Input type="number" min={0} value={form.max_credits ?? ""} onChange={(e) => update({ max_credits: e.target.value === "" ? null : Number(e.target.value) })} placeholder="No cap" className={fieldClass} /></div>
        <label className="flex items-center justify-between gap-3 rounded-xl border border-white/10 bg-white/5 px-4 py-3 text-sm text-white">
          <span><span className="font-semibold">Active rule</span><span className="mt-1 block text-xs text-purple-100/60">Inactive rules are ignored.</span></span>
          <input type="checkbox" checked={form.is_active} onChange={(e) => update({ is_active: e.target.checked })} className="h-4 w-4 shrink-0 accent-violet-500" />
        </label>
      </div>
      <Button onClick={onSubmit} disabled={saving} className="mt-5 w-full gap-2 bg-gradient-to-r from-brand-purple to-brand-violet text-white disabled:opacity-60"><Save className="h-4 w-4" />{saving ? "Saving..." : mode === "create" ? "Create rule" : "Save rule"}</Button>
    </GlassCard>
  );
}

export function CreditRulesManager({ onChanged }: { onChanged?: (items: AdminCreditRule[]) => void }) {
  const [items, setItems] = useState<AdminCreditRule[]>([]);
  const [search, setSearch] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [form, setForm] = useState<AdminCreditRulePayload>(emptyCreditRuleForm);
  const [editing, setEditing] = useState<AdminCreditRule | null>(null);
  const formRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef(search);
  searchRef.current = search;

  const load = useCallback(async () => {
    try {
      setLoading(true);
      const data = await adminApi.getCreditRules(searchRef.current.trim() || undefined);
      setItems(data.items || []);
      return data.items || [];
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || "Failed to load credit rules");
      return null;
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const changed = async () => {
    // Report the unfiltered list so the page summary stays accurate while a search is active.
    if (!onChanged) return;
    try { onChanged((await adminApi.getCreditRules()).items || []); } catch { /* summary refresh is best effort */ }
  };

  const submit = async () => {
    const payload = normalizeCreditRule(form);
    const error = validateCreditRule(payload);
    if (error) { toast.error(error); return; }
    try {
      setSaving(true);
      if (editing) {
        await adminApi.updateCreditRule(editing.id, payload);
        toast.success("Credit rule updated");
      } else {
        await adminApi.createCreditRule(payload);
        toast.success("Credit rule created");
      }
      setForm(emptyCreditRuleForm);
      setEditing(null);
      await load();
      await changed();
    } catch (error: any) {
      toast.error(error?.response?.data?.detail || "Unable to save credit rule");
    } finally {
      setSaving(false);
    }
  };

  const edit = (rule: AdminCreditRule) => {
    setEditing(rule);
    setForm(creditRuleToForm(rule));
    formRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  const toggle = async (rule: AdminCreditRule) => {
    try {
      await adminApi.toggleCreditRule(rule.id, !rule.is_active);
      toast.success(!rule.is_active ? "Rule activated" : "Rule deactivated");
      await load();
      await changed();
    } catch (error: any) { toast.error(error?.response?.data?.detail || "Unable to update rule status"); }
  };
  const startNew = () => {
    setEditing(null);
    setForm(emptyCreditRuleForm);
    formRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  return (
    <div className="space-y-5">
      <div ref={formRef} className="scroll-mt-4">
        <RuleForm form={form} setForm={setForm} saving={saving} mode={editing ? "edit" : "create"} onSubmit={submit} onCancel={editing ? () => { setEditing(null); setForm(emptyCreditRuleForm); } : undefined} />
      </div>

      <div className="min-w-0">
        <div className="mb-3 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div><h3 className="text-lg font-semibold text-white">Rules</h3><p className="mt-1 text-sm text-purple-100/65">Lower priority number wins when multiple rules match.</p></div>
          <div className="flex flex-wrap gap-2">
            <div className="relative min-w-0 flex-1 sm:w-64 sm:flex-none">
              <Search className="absolute left-3 top-2.5 h-4 w-4 text-purple-200/70" />
              <Input value={search} onChange={(e) => setSearch(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") void load(); }} placeholder="Search rule" className="w-full border-white/10 bg-white/10 pl-9 text-white" />
            </div>
            <Button variant="outline" onClick={() => void load()} className="gap-2 border-white/15 bg-white/5 text-white hover:bg-white/10"><RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} />Refresh</Button>
            {editing && <Button onClick={startNew} variant="outline" className="gap-2 border-white/15 bg-white/5 text-white hover:bg-white/10"><Plus className="h-4 w-4" />New rule</Button>}
          </div>
        </div>
        <div className="overflow-x-auto rounded-2xl border border-white/10 bg-slate-950/30">
          <table className="w-full min-w-[900px] text-sm text-white">
            <thead><tr className="border-b border-white/10 text-left text-purple-100/80"><th className="px-3 py-3">Rule</th><th className="px-3 py-3">Scope</th><th className="px-3 py-3">Base</th><th className="px-3 py-3">Per 1000</th><th className="px-3 py-3">Min/Max</th><th className="px-3 py-3">Filter Mult.</th><th className="px-3 py-3">Priority</th><th className="px-3 py-3">Status</th><th className="px-3 py-3 text-right">Actions</th></tr></thead>
            <tbody>
              {loading ? <tr><td colSpan={9} className="px-3 py-8 text-purple-100/70">Loading rules...</td></tr> : items.length === 0 ? <tr><td colSpan={9} className="px-3 py-8 text-center text-purple-100/70">No rules found</td></tr> : items.map((rule) => (
                <tr key={rule.id} className={`border-b border-white/5 hover:bg-white/5 ${editing?.id === rule.id ? "bg-violet-500/10" : ""}`}>
                  <td className="px-3 py-3"><div className="font-semibold text-white">{rule.name}</div><div className="text-xs text-purple-100/60">{rule.operation_type}</div></td>
                  <td className="px-3 py-3"><div>{rule.market || "Any"} · {rule.instrument_symbol || "Any instrument"}</div><div className="text-xs text-purple-100/60">Timeframe: {rule.timeframe || "Any"}</div></td>
                  <td className="px-3 py-3">{rule.base_credits}</td>
                  <td className="px-3 py-3">{rule.per_1000_candles_credits}</td>
                  <td className="px-3 py-3">{rule.min_credits} / {rule.max_credits ?? "No cap"}</td>
                  <td className="px-3 py-3">{rule.advanced_filter_multiplier}x</td>
                  <td className="px-3 py-3">{rule.priority}</td>
                  <td className="px-3 py-3"><Badge className={rule.is_active ? "bg-emerald-500/15 text-emerald-200" : "bg-rose-500/15 text-rose-200"}>{rule.is_active ? "Active" : "Inactive"}</Badge></td>
                  <td className="px-3 py-3"><div className="flex justify-end gap-2"><Button size="sm" variant="outline" onClick={() => edit(rule)} className="gap-2 border-white/15 bg-white/5 text-white hover:bg-white/10"><Edit className="h-4 w-4" />Edit</Button><Button size="sm" variant="outline" onClick={() => toggle(rule)} className="border-white/15 bg-white/5 text-white hover:bg-white/10">{rule.is_active ? "Deactivate" : "Activate"}</Button></div></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}

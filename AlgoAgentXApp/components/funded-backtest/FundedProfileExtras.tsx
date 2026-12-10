"use client";

import { useState } from "react";
import { AlertTriangle, CheckCircle2, History, Loader2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { parseApiError } from "@/lib/api/error";
import {
  fundedBacktestsApi, profileRuleIssues, type FundedAccountProfile, type FundedProfileMetadata, type FundedProfileVersion,
} from "@/lib/api/funded-backtests";
import { decimalToPercent, percentToDecimal } from "@/components/funded-backtest/funded-utils";

// Funded V1 Phase 6: shared profile pieces for Funded Backtest and Funded Live setup.
// The server is authoritative for validation, versions and ownership; these only display it.

/** "Template" / "My profile", version, and the template + version a private copy came from. */
export function ProfileLineage({ profile, templates }: { profile: FundedAccountProfile; templates?: FundedAccountProfile[] }) {
  const source = profile.source_template_id ? (templates || []).find((t) => t.id === profile.source_template_id) : null;
  return <div className="flex flex-wrap items-center gap-1.5 text-[11px]" data-testid="funded-profile-lineage">
    <Badge variant="outline" className={profile.is_template ? "border-cyan-400/30 text-cyan-100" : "border-purple-300/30 text-purple-100"}>{profile.is_template ? "Shared template" : "My profile"}</Badge>
    <Badge variant="outline">Version {profile.version ?? 1}</Badge>
    {profile.source_template_id && <Badge variant="outline" className="border-white/15 text-white/70">From {source?.name || "template"} v{profile.source_template_version ?? "?"}</Badge>}
  </div>;
}

/** COMPLETE / RULES_INCOMPLETE with the exact missing rules. */
export function ProfileRuleStatus({ profile, phaseNumber }: { profile: FundedAccountProfile | null | undefined; phaseNumber?: number | null }) {
  if (!profile?.rule_validation) return null;
  const issues = profileRuleIssues(profile, profile.challenge_type === "INSTANT" ? null : phaseNumber);
  if (!issues.length) {
    return <p className="flex items-center gap-1.5 text-xs text-emerald-200" data-testid="funded-rules-complete"><CheckCircle2 className="h-3.5 w-3.5" />All firm rules defined{phaseNumber != null && profile.challenge_type !== "INSTANT" ? ` for Phase ${phaseNumber}` : ""}.</p>;
  }
  return <div className="rounded-lg border border-red-400/30 bg-red-400/10 p-3 text-xs text-red-100" data-testid="funded-rules-incomplete">
    <p className="font-semibold"><AlertTriangle className="mr-1.5 inline h-3.5 w-3.5" />RULES_INCOMPLETE — this profile cannot be used until these firm rules are defined:</p>
    <ul className="mt-1.5 list-disc space-y-0.5 pl-5">{issues.map((i) => <li key={`${i.field}-${i.message}`}><span className="font-mono text-[10px] text-red-200/80">{i.field}</span> {i.message}</li>)}</ul>
  </div>;
}

/** Read-only list of saved versions (immutable snapshots). */
export function ProfileVersionHistory({ profileId }: { profileId: string }) {
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [versions, setVersions] = useState<FundedProfileVersion[]>([]);
  const [error, setError] = useState<string | null>(null);
  const toggle = async () => {
    const next = !open;
    setOpen(next);
    if (!next) return;
    setLoading(true); setError(null);
    try { setVersions(await fundedBacktestsApi.listProfileVersions(profileId)); }
    catch (err) { setError(parseApiError(err).message); }
    finally { setLoading(false); }
  };
  return <div className="mt-2">
    <Button type="button" size="sm" variant="ghost" onClick={toggle}><History className="mr-1 h-4 w-4" />{open ? "Hide version history" : "Version history"}</Button>
    {open && <div className="mt-2 rounded-lg border border-white/10 bg-black/10 p-3 text-xs">
      {loading ? <p className="flex items-center gap-2 text-muted-foreground"><Loader2 className="h-3.5 w-3.5 animate-spin" />Loading versions…</p>
        : error ? <p className="text-red-200">{error}</p>
          : <ul className="space-y-1">{versions.map((v) => <li key={v.version} className="flex flex-wrap items-center gap-2"><span className="font-semibold">v{v.version}</span>{v.current && <Badge variant="outline" className="border-emerald-400/30 text-emerald-100">current</Badge>}<Badge variant="outline" className={v.rule_status === "COMPLETE" ? "border-emerald-400/20 text-emerald-100" : "border-red-400/30 text-red-100"}>{v.rule_status}</Badge><span className="text-muted-foreground">{v.created_at ? new Date(v.created_at).toLocaleString() : "—"}</span></li>)}</ul>}
      <p className="mt-2 text-[11px] text-muted-foreground">Saved versions never change. Backtests and live accounts keep the version they were frozen with.</p>
    </div>}
  </div>;
}

/** Purchase date, add-ons (informational) and risk defaults (pre-fill only). */
export function ProfileMetadataEditor({ value, onChange }: { value: FundedProfileMetadata | null | undefined; onChange: (value: FundedProfileMetadata) => void }) {
  const meta = value || {};
  const risk = meta.risk_defaults;
  return <div className="space-y-3 rounded-xl border border-white/10 bg-white/[0.035] p-4" data-testid="funded-profile-metadata">
    <div><h3 className="font-semibold">Account Details & Risk Defaults</h3><p className="text-xs text-muted-foreground">Purchase date and add-ons are kept for your records only and are never enforced as rules. Risk defaults pre-fill new runs and deployments.</p></div>
    <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
      <div><Label>Purchase Date <span className="font-normal text-white/45">(informational)</span></Label><Input type="date" value={meta.purchase_date || ""} onChange={(e) => onChange({ ...meta, purchase_date: e.target.value || null })} /></div>
      <div className="xl:col-span-2"><Label>Add-ons <span className="font-normal text-white/45">(informational, comma-separated)</span></Label><Input placeholder="e.g. Refundable fee, 90% split" value={(meta.add_ons || []).join(", ")} onChange={(e) => onChange({ ...meta, add_ons: e.target.value.split(",").map((x) => x.trim()).filter(Boolean) })} /></div>
      <div><Label>Default Risk Mode</Label><Select value={risk?.risk_mode || "NONE"} onValueChange={(v) => onChange({ ...meta, risk_defaults: v === "NONE" ? null : { risk_mode: v as "FIXED" | "DYNAMIC", fixed_risk_pct: v === "FIXED" ? (risk?.fixed_risk_pct ?? 0.005) : null, safety_buffer_pct: risk?.safety_buffer_pct ?? 0 } })}><SelectTrigger><SelectValue /></SelectTrigger><SelectContent className="border-white/20 bg-navy-800 text-white shadow-2xl"><SelectItem value="NONE">No default</SelectItem><SelectItem value="FIXED">Fixed base risk</SelectItem><SelectItem value="DYNAMIC">Dynamic ladder</SelectItem></SelectContent></Select></div>
      {risk?.risk_mode === "FIXED" && <div><Label>Fixed Base Risk %</Label><Input type="number" min="0" max="10" step="0.05" value={decimalToPercent(risk.fixed_risk_pct ?? 0)} onChange={(e) => onChange({ ...meta, risk_defaults: { ...risk, fixed_risk_pct: percentToDecimal(e.target.value) } })} /></div>}
      {risk && <div><Label>Safety Buffer %</Label><Input type="number" min="0" max="99" step="1" value={decimalToPercent(risk.safety_buffer_pct ?? 0)} onChange={(e) => onChange({ ...meta, risk_defaults: { ...risk, safety_buffer_pct: percentToDecimal(e.target.value) } })} /></div>}
    </div>
  </div>;
}

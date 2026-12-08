"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Ban, Globe2, Loader2, RefreshCw, UserCheck, Users } from "lucide-react";
import { Button } from "@/components/ui/button";
import { GlassCard } from "@/components/ui/GlassCard";
import { useToast } from "@/components/shared/toast";
import { adminApi, type FeatureKey, type GlobalAccessMode, type GlobalFeatureAccessItem } from "@/lib/api/admin";
import { formatDateTimeIST } from "@/lib/timezone";

const MODES: { key: GlobalAccessMode; label: string; icon: any; help: string; active: string }[] = [
  {
    key: "disabled",
    label: "Disabled for everyone",
    icon: Ban,
    help: "Nobody can open this feature. Individual grants are kept but have no effect.",
    active: "border-red-400/50 bg-red-500/20 text-red-50",
  },
  {
    key: "selected",
    label: "Selected users only",
    icon: UserCheck,
    help: "Only users individually granted in Admin → Users → Feature Access.",
    active: "border-cyan-400/50 bg-cyan-500/20 text-cyan-50",
  },
  {
    key: "everyone",
    label: "Enabled for everyone",
    icon: Globe2,
    help: "Every user gets access by default, except users individually blocked in Admin → Users.",
    active: "border-emerald-400/50 bg-emerald-500/20 text-emerald-50",
  },
];

const MODE_LABEL: Record<GlobalAccessMode, string> = {
  disabled: "Disabled for everyone",
  selected: "Selected users only",
  everyone: "Enabled for everyone",
};

/**
 * Global user-access mode for one gated feature. This controls feature *availability* only;
 * it never changes execution safety settings, approvals, risk limits or broker providers.
 * The backend enforces the mode on every gated API.
 */
export function GlobalFeatureAccessCard({ feature, title, note }: { feature: FeatureKey; title: string; note: string }) {
  const { showToast } = useToast();
  const [item, setItem] = useState<GlobalFeatureAccessItem | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState<GlobalAccessMode | null>(null);

  const pick = useCallback(
    (features: GlobalFeatureAccessItem[]) => features.find((f) => f.key === feature) || null,
    [feature],
  );

  const load = useCallback(async () => {
    try {
      setError(null);
      setItem(pick((await adminApi.getGlobalFeatureAccess()).features));
    } catch (e: any) {
      setError(e?.message || "Unable to load global access setting");
    }
  }, [pick]);

  useEffect(() => { void load(); }, [load]);

  const change = async (mode: GlobalAccessMode) => {
    if (!item || item.mode === mode) return;
    const warning =
      mode === "disabled"
        ? `Disable ${item.label} for ALL users? Users currently using it will lose access immediately.`
        : mode === "everyone"
          ? `Enable ${item.label} for ALL users (except individually blocked users)?`
          : `Restrict ${item.label} to individually granted users only?`;
    if (!window.confirm(warning)) return;
    try {
      setSaving(mode);
      setItem(pick((await adminApi.updateGlobalFeatureAccess(feature, mode)).features));
      showToast(`${item.label} user access: ${MODE_LABEL[mode]}`, "success");
    } catch (e: any) {
      showToast(e?.message || "Failed to update global access", "error");
    } finally {
      setSaving(null);
    }
  };

  return (
    <GlassCard className="mb-6 p-6" hoverEffect={false}>
      <div className="flex flex-col justify-between gap-3 md:flex-row md:items-start">
        <div>
          <h2 className="text-xl font-bold text-white">{title}</h2>
          <p className="mt-1 max-w-3xl text-sm text-purple-200">{note}</p>
        </div>
        <Button onClick={() => void load()} variant="outline" className="gap-2 border-white/10 bg-white/5 text-white hover:bg-white/10">
          <RefreshCw className="h-4 w-4" />Refresh
        </Button>
      </div>

      {error && <div className="mt-4 rounded-xl border border-rose-400/20 bg-rose-500/10 p-3 text-sm text-rose-200">{error}</div>}
      {!item && !error && <div className="mt-4 flex items-center gap-2 text-sm text-purple-200"><Loader2 className="h-4 w-4 animate-spin" />Loading…</div>}

      {item && (
        <>
          <div role="radiogroup" aria-label={title} className="mt-5 grid grid-cols-1 gap-3 md:grid-cols-3">
            {MODES.map(({ key, label, icon: Icon, help, active }) => {
              const selected = item.mode === key;
              return (
                <button
                  key={key}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  disabled={saving !== null}
                  onClick={() => void change(key)}
                  className={`rounded-xl border p-4 text-left transition-colors disabled:opacity-60 ${selected ? active : "border-white/10 bg-white/5 text-purple-100 hover:bg-white/10"}`}
                >
                  <div className="flex items-center gap-2 font-semibold">
                    {saving === key ? <Loader2 className="h-4 w-4 animate-spin" /> : <Icon className="h-4 w-4" />}
                    {label}
                  </div>
                  <div className="mt-1 text-xs opacity-80">{help}</div>
                </button>
              );
            })}
          </div>

          <div className="mt-4 flex flex-wrap items-center gap-x-6 gap-y-2 text-sm text-purple-200">
            <span><Users className="mr-1 inline h-4 w-4" />Individually granted: <b className="text-white">{item.granted_users}</b></span>
            <span><Ban className="mr-1 inline h-4 w-4" />Individually blocked: <b className="text-white">{item.blocked_users}</b></span>
            {item.updated_at && <span>Last changed {formatDateTimeIST(item.updated_at)}{item.updated_by_email ? ` by ${item.updated_by_email}` : ""}</span>}
            <Link href="/admin/users" className="text-emerald-200 underline underline-offset-2">Manage individual users</Link>
          </div>

          {item.history.length > 0 && (
            <details className="mt-3 text-xs text-purple-200/90">
              <summary className="cursor-pointer select-none">Change history</summary>
              <ul className="mt-2 space-y-1">
                {item.history.map((h, i) => (
                  <li key={i}>{MODE_LABEL[h.old_mode] || h.old_mode} → {MODE_LABEL[h.new_mode] || h.new_mode} by {h.changed_by_email || "unknown"} · {formatDateTimeIST(h.changed_at || undefined)}</li>
                ))}
              </ul>
            </details>
          )}
        </>
      )}
    </GlassCard>
  );
}

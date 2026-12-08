"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { AlertTriangle, Pause, RefreshCw, Save, ShieldAlert, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { GlassCard } from "@/components/ui/GlassCard";
import { GlobalFeatureAccessCard } from "@/components/admin/GlobalFeatureAccessCard";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { KillSwitchStatus, PlatformTradingSettings } from "@/types/live-trading";
import { formatDateTimeIST } from "@/lib/timezone";

/**
 * Global live-trading safety settings (formerly the standalone /admin/live-settings page), shown in
 * the Admin Live Trading "Safety Settings" dialog. Same API calls, payload, kill-switch flow and
 * server-side authorization/audit as before; LIVE trading stays locked (live_trading_enabled=false).
 */

/** Editable fields saved by "Save Settings"; used to detect unsaved changes. */
export const EDITABLE_SETTING_KEYS = [
  "paper_trading_enabled",
  "demo_trading_enabled",
  "upstox_order_execution_enabled",
  "broker_auto_sync_enabled",
  "min_broker_sync_interval_seconds",
  "default_broker_sync_interval_seconds",
  "max_broker_sync_interval_seconds",
  "max_global_demo_orders_per_day",
  "max_user_demo_orders_per_day",
] as const satisfies ReadonlyArray<keyof PlatformTradingSettings>;

export function hasUnsavedSettings(saved: PlatformTradingSettings | null, current: PlatformTradingSettings | null): boolean {
  if (!saved || !current) return false;
  return EDITABLE_SETTING_KEYS.some((key) => (saved[key] ?? null) !== (current[key] ?? null));
}

const ToggleRow = ({ label, description, checked, disabled, onChange }: { label: string; description: string; checked: boolean; disabled?: boolean; onChange: (checked: boolean) => void }) => (
  <div className="flex h-full min-w-0 flex-row items-center justify-between gap-3 rounded-xl border border-white/10 bg-white/5 p-4">
    <div className="min-w-0">
      <div className="font-semibold text-white">{label}</div>
      <div className="mt-1 text-sm text-purple-200">{description}</div>
    </div>
    <label className={`relative inline-flex shrink-0 cursor-pointer items-center ${disabled ? "opacity-50" : ""}`}>
      <input type="checkbox" aria-label={label} checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} className="peer sr-only" />
      <div className="h-7 w-12 rounded-full bg-white/10 after:absolute after:left-1 after:top-1 after:h-5 after:w-5 after:rounded-full after:bg-white after:transition-all peer-checked:bg-brand-violet peer-checked:after:translate-x-5" />
    </label>
  </div>
);

export function LiveSafetySettingsPanel({ onDirtyChange, onChanged }: {
  /** Reports whether there are unsaved edits (for the dialog's close guard). */
  onDirtyChange?: (dirty: boolean) => void;
  /** Called after a successful save, kill-switch change or emergency action. */
  onChanged?: () => void;
}) {
  const { showToast } = useToast();
  const [settings, setSettings] = useState<PlatformTradingSettings | null>(null);
  const [savedSettings, setSavedSettings] = useState<PlatformTradingSettings | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [killStatus, setKillStatus] = useState<KillSwitchStatus | null>(null);
  const [killDialog, setKillDialog] = useState<null | boolean>(null);
  const [killReason, setKillReason] = useState("");
  const [killConfirm, setKillConfirm] = useState("");

  const dirty = useMemo(() => hasUnsavedSettings(savedSettings, settings), [savedSettings, settings]);
  useEffect(() => { onDirtyChange?.(dirty); }, [dirty, onDirtyChange]);

  const load = useCallback(async () => {
    try {
      setBusy(true);
      setLoadError(null);
      const fresh = await liveTradingApi.getLiveSettings();
      setSettings(fresh);
      setSavedSettings(fresh);
      setKillStatus(await liveTradingApi.getKillSwitchStatus());
    } catch (error: any) {
      const message = error.message || "Failed to load live trading settings";
      setLoadError(message);
      showToast(message, "error");
    } finally {
      setBusy(false);
    }
  }, [showToast]);

  useEffect(() => { void load(); }, [load]);

  const refresh = () => {
    if (dirty && !window.confirm("Discard unsaved safety setting changes and reload?")) return;
    void load();
  };

  const patch = (key: keyof PlatformTradingSettings, value: any) => {
    if (!settings) return;
    setSettings({ ...settings, [key]: value });
  };

  const save = async () => {
    if (!settings) return;
    try {
      setBusy(true);
      await liveTradingApi.updateLiveSettings({
        paper_trading_enabled: settings.paper_trading_enabled,
        demo_trading_enabled: settings.demo_trading_enabled,
        live_trading_enabled: false,
        max_global_demo_orders_per_day: settings.max_global_demo_orders_per_day ?? null,
        max_user_demo_orders_per_day: settings.max_user_demo_orders_per_day ?? null,
        upstox_order_execution_enabled: Boolean(settings.upstox_order_execution_enabled),
        broker_auto_sync_enabled: Boolean(settings.broker_auto_sync_enabled),
        min_broker_sync_interval_seconds: Number(settings.min_broker_sync_interval_seconds || 5),
        default_broker_sync_interval_seconds: Number(settings.default_broker_sync_interval_seconds || 10),
        max_broker_sync_interval_seconds: Number(settings.max_broker_sync_interval_seconds || 300),
      });
      showToast("Live trading safety settings saved", "success");
      onChanged?.();
    } catch (error: any) {
      showToast(error.message || "Failed to save settings", "error");
      setBusy(false);
      return;
    }
    // Re-read what the server stored (validation may normalise values).
    await load();
  };

  const expectedConfirm = killDialog === null ? "" : killDialog ? "ACTIVATE KILL SWITCH" : "DEACTIVATE KILL SWITCH";

  const openKillDialog = (enabled: boolean) => {
    setKillReason("");
    setKillConfirm("");
    setKillDialog(enabled);
  };

  const submitKillSwitch = async () => {
    if (killDialog === null) return;
    const enabled = killDialog;
    try {
      setBusy(true);
      const saved = await liveTradingApi.setKillSwitch(enabled, { confirmation: killConfirm.trim(), reason: killReason.trim() });
      // Keep unsaved edits to other fields; only the kill switch state comes from the server.
      setSettings((current) => (current ? { ...current, global_kill_switch: saved.global_kill_switch } : saved));
      setSavedSettings((current) => (current ? { ...current, global_kill_switch: saved.global_kill_switch } : saved));
      setKillStatus(saved.kill_switch);
      setKillDialog(null);
      showToast(enabled ? "Global kill switch enabled: new orders are blocked" : "Global kill switch disabled", enabled ? "error" : "success");
      onChanged?.();
    } catch (error: any) {
      showToast(error.message || "Kill switch action failed", "error");
    } finally {
      setBusy(false);
    }
  };

  const emergency = async (type: "stop" | "pause-demo") => {
    const ok = window.confirm(type === "stop" ? "Force stop all running/paused deployments?" : "Pause all running MT5 DEMO deployments?");
    if (!ok) return;
    try {
      setBusy(true);
      const res = type === "stop" ? await liveTradingApi.forceStopAllLive() : await liveTradingApi.pauseAllDemoLive();
      showToast(`Emergency action completed. Affected: ${res.affected}`, "success");
      onChanged?.();
    } catch (error: any) {
      showToast(error.message || "Emergency action failed", "error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-purple-200">Global controls for PAPER and MT5 DEMO execution. LIVE trading remains locked.</p>
        <div className="flex items-center gap-2">
          {dirty && <span className="rounded-full border border-amber-300/30 bg-amber-400/10 px-2.5 py-1 text-xs font-medium text-amber-100">Unsaved changes</span>}
          <Button onClick={refresh} disabled={busy} variant="outline" className="gap-2 border-white/10 bg-white/5 text-white hover:bg-white/10"><RefreshCw className={`h-4 w-4 ${busy ? "animate-spin" : ""}`} />Refresh</Button>
        </div>
      </div>

      <GlobalFeatureAccessCard
        feature="alerts"
        title="Global Alerts User Access"
        note="Controls who can open Alerts in the user workspace. It does not create or activate any alert, and is separate from the execution safety settings below."
      />

      {!settings ? (
        <GlassCard className="p-6 text-purple-100" hoverEffect={false}>
          {loadError ? (
            <div className="flex flex-wrap items-center justify-between gap-3">
              <span className="text-red-200">{loadError}</span>
              <Button onClick={() => void load()} disabled={busy} variant="outline" className="border-white/10 bg-white/5 text-white hover:bg-white/10">Retry</Button>
            </div>
          ) : "Loading live safety settings..."}
        </GlassCard>
      ) : (
        <div className="space-y-6">
          {settings.global_kill_switch && (
            <div className="rounded-2xl border border-red-400/40 bg-red-500/20 p-5 text-red-50 shadow-xl">
              <div className="flex items-center gap-3 text-lg font-bold"><AlertTriangle className="h-5 w-5" />Global Kill Switch is ON</div>
              <p className="mt-1 text-sm">New orders and copy-trade submissions are blocked on every execution path. Open positions are not closed; monitoring, reconciliation, broker SL/TP and EXIT closes continue.</p>
              {killStatus?.reason && <p className="mt-2 text-sm">Reason: {killStatus.reason}{killStatus.since ? ` · since ${formatDateTimeIST(killStatus.since)}` : ""}</p>}
            </div>
          )}

          <GlassCard className="min-w-0 p-4 sm:p-6" hoverEffect={false}>
            <h2 className="text-xl font-bold text-white">Global Execution Switches</h2>
            <div className="mt-5 grid grid-cols-1 gap-4 lg:grid-cols-2">
              <ToggleRow label="Paper Trading" description="Allow PAPER simulated execution for user deployments." checked={settings.paper_trading_enabled} onChange={(v) => patch("paper_trading_enabled", v)} />
              <ToggleRow label="MT5 Demo Trading" description="Allow DEMO market orders through connected MT5 demo accounts." checked={settings.demo_trading_enabled} onChange={(v) => patch("demo_trading_enabled", v)} />
              <ToggleRow label="Upstox Order Execution" description="Allow gated Upstox order placement for confirmed user deployments. Keep OFF until you are ready for real broker orders." checked={Boolean(settings.upstox_order_execution_enabled)} onChange={(v) => patch("upstox_order_execution_enabled", v)} />
              <ToggleRow label="Live Trading" description="Disabled until final production, legal and risk review." checked={false} disabled onChange={() => {}} />
              <div className="lg:col-span-2"><ToggleRow label="Global Kill Switch" description="Changed only with the audited Kill Switch control below (reason, typed confirmation and recent sign-in required)." checked={settings.global_kill_switch} disabled onChange={() => {}} /></div>
            </div>
          </GlassCard>

          <GlassCard className="min-w-0 p-4 sm:p-6" hoverEffect={false}>
            <h2 className="text-xl font-bold text-white">Broker Auto Sync Control</h2>
            <div className="mt-5 grid grid-cols-1 gap-4">
              <ToggleRow label="Broker Auto Sync Enabled" description="Allow deployment-level automatic broker order/position sync. Individual deployments remain OFF by default." checked={Boolean(settings.broker_auto_sync_enabled)} onChange={(v) => patch("broker_auto_sync_enabled", v)} />
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                <label className="text-sm text-purple-100">Minimum sync interval seconds<input type="number" min={5} max={300} value={settings.min_broker_sync_interval_seconds ?? 5} onChange={(e) => patch("min_broker_sync_interval_seconds", Number(e.target.value))} className="mt-2 w-full rounded-lg border border-white/10 bg-white/10 px-3 py-3 text-white outline-none focus:border-emerald-300" /></label>
                <label className="text-sm text-purple-100">Default sync interval seconds<input type="number" min={5} max={300} value={settings.default_broker_sync_interval_seconds ?? 10} onChange={(e) => patch("default_broker_sync_interval_seconds", Number(e.target.value))} className="mt-2 w-full rounded-lg border border-white/10 bg-white/10 px-3 py-3 text-white outline-none focus:border-emerald-300" /></label>
                <label className="text-sm text-purple-100">Maximum sync interval seconds<input type="number" min={5} max={300} value={settings.max_broker_sync_interval_seconds ?? 300} onChange={(e) => patch("max_broker_sync_interval_seconds", Number(e.target.value))} className="mt-2 w-full rounded-lg border border-white/10 bg-white/10 px-3 py-3 text-white outline-none focus:border-emerald-300" /></label>
              </div>
            </div>
          </GlassCard>

          <GlassCard className="min-w-0 p-4 sm:p-6" hoverEffect={false}>
            <h2 className="text-xl font-bold text-white">Demo Order Limits</h2>
            <div className="mt-5 grid grid-cols-1 gap-4 sm:grid-cols-2">
              <label className="text-sm text-purple-100">Max global demo orders/day
                <input type="number" min={0} max={100000} value={settings.max_global_demo_orders_per_day ?? ""} onChange={(e) => patch("max_global_demo_orders_per_day", e.target.value === "" ? null : Number(e.target.value))} className="mt-2 w-full rounded-lg border border-white/10 bg-white/10 px-3 py-3 text-white outline-none focus:border-emerald-300" placeholder="Unlimited" />
              </label>
              <label className="text-sm text-purple-100">Max demo orders/user/day
                <input type="number" min={0} max={100000} value={settings.max_user_demo_orders_per_day ?? ""} onChange={(e) => patch("max_user_demo_orders_per_day", e.target.value === "" ? null : Number(e.target.value))} className="mt-2 w-full rounded-lg border border-white/10 bg-white/10 px-3 py-3 text-white outline-none focus:border-emerald-300" placeholder="Unlimited" />
              </label>
            </div>
            <Button disabled={busy || !dirty} onClick={save} className="mt-5 gap-2 bg-brand-purple text-white hover:bg-brand-violet"><Save className="h-4 w-4" />Save Settings</Button>
          </GlassCard>

          <GlassCard className="min-w-0 p-4 sm:p-6" hoverEffect={false}>
            <h2 className="text-xl font-bold text-red-200">Emergency Admin Actions</h2>
            <p className="mt-1 text-sm text-purple-200">These actions create admin audit logs and live execution logs.</p>
            <div className="mt-5 flex flex-wrap gap-3">
              <Button disabled={busy || settings.global_kill_switch} onClick={() => openKillDialog(true)} className="gap-2 bg-red-500 text-white hover:bg-red-400"><ShieldAlert className="h-4 w-4" />Kill Switch ON</Button>
              <Button disabled={busy || !settings.global_kill_switch} onClick={() => openKillDialog(false)} variant="outline" className="gap-2 border-emerald-400/40 bg-emerald-500/10 text-emerald-100 hover:bg-emerald-500/20"><ShieldAlert className="h-4 w-4" />Kill Switch OFF</Button>
              <Button disabled={busy} onClick={() => emergency("pause-demo")} className="gap-2 bg-yellow-500 text-slate-950 hover:bg-yellow-400"><Pause className="h-4 w-4" />Pause All Demo</Button>
              <Button disabled={busy} onClick={() => emergency("stop")} variant="outline" className="gap-2 border-red-400/40 bg-red-500/10 text-red-100 hover:bg-red-500/20"><Square className="h-4 w-4" />Force Stop All</Button>
            </div>
            {killDialog !== null && (
              <div className="mt-5 rounded-xl border border-red-400/30 bg-red-500/10 p-4 text-sm text-red-50">
                <div className="font-semibold">{killDialog ? "Activate the global new-order kill switch" : "Deactivate the global kill switch"}</div>
                <p className="mt-1 text-red-100">
                  {killDialog
                    ? `Blocks new orders and copy submissions on every path. It does not close positions.${killStatus ? ` Orders still awaiting broker confirmation: ${killStatus.in_flight_orders}.` : ""}`
                    : "New orders resume, subject to every other safety check."}
                </p>
                <label className="mt-3 block">Reason (recorded in the audit log)
                  <textarea value={killReason} onChange={(e) => setKillReason(e.target.value)} maxLength={500} rows={2} className="mt-1 w-full rounded-lg border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" />
                </label>
                <label className="mt-3 block">Type <span className="font-mono font-semibold">{expectedConfirm}</span> to confirm
                  <input value={killConfirm} onChange={(e) => setKillConfirm(e.target.value)} className="mt-1 w-full rounded-lg border border-white/10 bg-white/10 px-3 py-2 font-mono text-white outline-none" />
                </label>
                <div className="mt-3 flex gap-2">
                  <Button disabled={busy || killReason.trim().length < 10 || killConfirm.trim().toUpperCase() !== expectedConfirm} onClick={submitKillSwitch} className="bg-red-500 text-white hover:bg-red-400">Confirm</Button>
                  <Button disabled={busy} onClick={() => setKillDialog(null)} variant="outline" className="border-white/10 bg-white/5 text-white hover:bg-white/10">Cancel</Button>
                </div>
              </div>
            )}
            {killStatus && killStatus.history.length > 0 && (
              <div className="mt-5 text-sm text-purple-100">
                <div className="mb-2 font-semibold text-white">Kill switch history</div>
                <ul className="space-y-1">
                  {killStatus.history.map((h, i) => (
                    <li key={i}>{h.created_at ? formatDateTimeIST(h.created_at) : ""} · {h.action === "live.kill_switch.activate" ? "Activated" : "Deactivated"} · {h.reason}</li>
                  ))}
                </ul>
              </div>
            )}
          </GlassCard>
        </div>
      )}
    </div>
  );
}

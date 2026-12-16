"use client";

import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { ArrowLeft } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import type { BrokerAccount, BrokerProvider, MT5AgentStatus } from "@/types/live-trading";
import { ActiveForm, CRYPTO_CODES, CTRADER_CODES, brokerCodeOf, categoryTitle, displayBrokerName } from "./broker-utils";
import { CryptoForm } from "./forms/CryptoForm";
import { CtraderForm } from "./forms/CtraderForm";
import { Mt5Form } from "./forms/Mt5Form";
import { TradeLockerForm } from "./forms/TradeLockerForm";
import { UpstoxForm } from "./forms/UpstoxForm";

export type PlanUsage = { plan_code: string; limit: number; used: number; remaining: number };

function formFor(code: string): ActiveForm {
  if (code === "TRADELOCKER") return "TRADELOCKER";
  if (code === "MT5") return "MT5";
  if (code === "UPSTOX") return "UPSTOX";
  if (CTRADER_CODES.has(code)) return "CTRADER";
  if (CRYPTO_CODES.has(code)) return "CRYPTO";
  return null;
}

/**
 * Add Broker popup: choose a provider, then fill its form. With `editing` it opens that account's form
 * directly (Reconnect / Edit). With `usage` at its limit a new broker shows the limit message instead.
 */
export function AddBrokerDialog({ open, onOpenChange, providers, editing = null, agentStatus = null, initialToken = "", usage = null, onChanged }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  providers: BrokerProvider[];
  editing?: BrokerAccount | null;
  agentStatus?: MT5AgentStatus | null;
  initialToken?: string;
  usage?: PlanUsage | null;
  onChanged: () => void | Promise<void>;
}) {
  const [activeForm, setActiveForm] = useState<ActiveForm>(null);
  const [cryptoCode, setCryptoCode] = useState("BINANCE");
  const mt5Provider = providers.find((p) => p.code === "MT5");

  useEffect(() => {
    if (!open) return;
    if (editing) {
      const code = brokerCodeOf(editing);
      setActiveForm(formFor(code));
      if (CRYPTO_CODES.has(code)) setCryptoCode(code);
    } else {
      setActiveForm(null);
    }
  }, [open, editing]);

  const groupedProviders = useMemo(() => {
    const groups: Record<string, BrokerProvider[]> = { "Cloud Brokers": [], "Crypto API Brokers": [], "Forex / MT5 Brokers": [] };
    providers.forEach((provider) => {
      const code = provider.code.toUpperCase();
      if (CRYPTO_CODES.has(code)) groups["Crypto API Brokers"].push(provider);
      else if (code === "MT5" || code === "TRADELOCKER" || CTRADER_CODES.has(code)) groups["Forex / MT5 Brokers"].push(provider);
      else groups["Cloud Brokers"].push(provider);
    });
    return groups;
  }, [providers]);

  const atLimit = !editing && usage != null && usage.used >= usage.limit;
  const closeAfterSave = async () => {
    await onChanged();
    onOpenChange(false);
  };
  const choose = (code: string) => {
    if (CRYPTO_CODES.has(code)) setCryptoCode(code);
    setActiveForm(formFor(code));
  };
  const editingKey = editing?.id || "new";

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-3xl">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 text-white">
            {activeForm && !editing ? (
              <button type="button" onClick={() => setActiveForm(null)} className="rounded-lg p-1 text-purple-200 hover:bg-white/10" aria-label="Back to providers"><ArrowLeft className="h-4 w-4" /></button>
            ) : null}
            {editing ? `Reconnect / Edit ${editing.account_label}` : activeForm ? `Add ${displayBrokerName(activeForm === "CRYPTO" ? cryptoCode : activeForm)}` : "Add Broker"}
          </DialogTitle>
          <DialogDescription>{atLimit ? "Your plan's broker limit is reached." : "Choose a provider and complete the correct setup flow. Secrets stay encrypted and are never returned to the browser."}</DialogDescription>
        </DialogHeader>

        {atLimit ? (
          <div className="rounded-xl border border-amber-400/30 bg-amber-400/10 p-4 text-sm text-amber-100">
            You are using {usage!.used} of {usage!.limit} broker connections on your {usage!.plan_code} plan, so a new broker cannot be added. Existing brokers keep working.
            <Link href="/pricing" className="ml-1 font-semibold underline">View plans</Link>
          </div>
        ) : editing && !activeForm ? (
          <p className="text-sm text-purple-200">This broker is coming soon. Connection flow is not implemented yet.</p>
        ) : !activeForm ? (
          <div className="space-y-6">
            {Object.entries(groupedProviders).map(([title, rows]) => rows.length ? (
              <div key={title}>
                <h3 className="mb-3 text-sm font-semibold uppercase tracking-wide text-purple-200">{title}</h3>
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  {rows.map((provider) => {
                    const code = provider.code.toUpperCase();
                    const isReady = provider.is_enabled && formFor(code) !== null;
                    return (
                      <button key={provider.id} type="button" disabled={!isReady} onClick={() => choose(code)} className={`rounded-2xl border p-4 text-left transition ${isReady ? "border-white/10 bg-white/5 hover:bg-white/10" : "border-white/5 bg-white/[0.03] opacity-60"}`}>
                        <div className="flex items-start justify-between gap-3"><div><div className="font-bold text-white">{provider.display_name || provider.name || displayBrokerName(code)}</div><div className="mt-1 text-xs text-purple-200">{categoryTitle(provider)} • {provider.setup_mode || provider.auth_type}</div></div>{isReady ? <Badge className="bg-emerald-500/20 text-emerald-100">Ready</Badge> : <Badge className="bg-white/10 text-purple-100">Coming Soon</Badge>}</div>
                        <p className="mt-3 text-sm text-purple-200">{provider.description || (code === "MT5" ? "Use the Windows MT5 Agent where your terminal is running." : CRYPTO_CODES.has(code) ? "Connect with exchange API key and secret. Live orders stay disabled in this phase." : "Cloud broker OAuth/API setup.")}</p>
                      </button>
                    );
                  })}
                </div>
              </div>
            ) : null)}
            {providers.length === 0 ? <p className="text-sm text-purple-200">No broker providers are available right now.</p> : null}
          </div>
        ) : (
          <div key={`${activeForm}:${editingKey}`}>
            {activeForm === "TRADELOCKER" && <TradeLockerForm editing={editing} onSaved={closeAfterSave} />}
            {activeForm === "MT5" && <Mt5Form editing={editing} providerId={mt5Provider?.id} agentStatus={agentStatus} initialToken={initialToken} onSaved={onChanged} />}
            {activeForm === "UPSTOX" && <UpstoxForm editing={editing} />}
            {activeForm === "CTRADER" && <CtraderForm editing={editing} />}
            {activeForm === "CRYPTO" && <CryptoForm code={cryptoCode} editing={editing} onSaved={closeAfterSave} />}
          </div>
        )}
        <div className="flex justify-end"><Button type="button" variant="ghost" className="text-purple-100 hover:bg-white/10" onClick={() => onOpenChange(false)}>Close</Button></div>
      </DialogContent>
    </Dialog>
  );
}

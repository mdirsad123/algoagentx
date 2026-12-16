"use client";

import { FormEvent, useState } from "react";
import { KeyRound } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { BrokerAccount } from "@/types/live-trading";
import { displayBrokerName } from "../broker-utils";

const makeEmptyCryptoForm = (code = "BINANCE") => ({
  code,
  account_label: `${displayBrokerName(code)} API`,
  api_key: "",
  api_secret: "",
  passphrase: "",
});

/** Crypto exchange API form (moved unchanged from the old Brokers page). */
export function CryptoForm({ code: initialCode, editing, onSaved }: { code: string; editing: BrokerAccount | null; onSaved: () => void | Promise<void> }) {
  const { showToast } = useToast();
  const normalizedCode = initialCode.toUpperCase();
  const [saving, setSaving] = useState(false);
  const [cryptoForm, setCryptoForm] = useState({ ...makeEmptyCryptoForm(normalizedCode), account_label: editing?.account_label || `${displayBrokerName(normalizedCode)} API` });

  const submitCrypto = async (event: FormEvent) => {
    event.preventDefault();
    const code = cryptoForm.code.toUpperCase();
    try {
      setSaving(true);
      const payload = {
        broker_name: code,
        broker_code: code,
        auth_type: "API_KEY_SECRET",
        account_label: cryptoForm.account_label,
        mode: "DEMO" as const,
        status: "DISCONNECTED" as const,
        server_name: `${displayBrokerName(code)} API`,
        login_id: "API key saved",
        encrypted_api_key: cryptoForm.api_key,
        encrypted_api_secret: cryptoForm.api_secret,
        encrypted_api_passphrase: code === "OKX" ? cryptoForm.passphrase : null,
        metadata_json: { provider: code, market: "CRYPTO", setup_mode: "API_KEY_SECRET", live_orders_enabled: false },
      };
      const account = editing ? await liveTradingApi.updateBrokerAccount(editing.id, payload) : await liveTradingApi.createBrokerAccount(payload);
      const result = await liveTradingApi.testBrokerConnection(account.id);
      showToast(result.connection.message || "Crypto API connection checked", result.connection.connected ? "success" : "error");
      await onSaved();
    } catch (error: any) {
      showToast(error.message || "Failed to save crypto API broker", "error");
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={submitCrypto} className="space-y-4">
      <div className="rounded-xl border border-yellow-500/20 bg-yellow-500/10 p-3 text-sm text-yellow-100">Create API key with read/trade permission only. Do not enable withdrawal permission.</div>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <label className="text-sm text-purple-100">Broker<input value={displayBrokerName(cryptoForm.code)} readOnly className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" /></label>
        <label className="text-sm text-purple-100">Account Label<input value={cryptoForm.account_label} onChange={(e) => setCryptoForm({ ...cryptoForm, account_label: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        <label className="text-sm text-purple-100">API Key<input value={cryptoForm.api_key} onChange={(e) => setCryptoForm({ ...cryptoForm, api_key: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        <label className="text-sm text-purple-100">API Secret<input value={cryptoForm.api_secret} onChange={(e) => setCryptoForm({ ...cryptoForm, api_secret: e.target.value })} type="password" className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        {cryptoForm.code.toUpperCase() === "OKX" && <label className="text-sm text-purple-100">API Passphrase<input value={cryptoForm.passphrase} onChange={(e) => setCryptoForm({ ...cryptoForm, passphrase: e.target.value })} type="password" className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>}
      </div>
      <Button type="submit" disabled={saving} className="gap-2 bg-brand-purple text-white hover:bg-brand-violet"><KeyRound className="h-4 w-4" />{saving ? "Testing..." : "Save & Test Connection"}</Button>
    </form>
  );
}

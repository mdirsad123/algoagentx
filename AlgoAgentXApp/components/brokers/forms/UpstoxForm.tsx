"use client";

import { FormEvent, useEffect, useState } from "react";
import { Copy, ExternalLink } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { BrokerAccount } from "@/types/live-trading";
import { getBackendCallbackUrl } from "@/lib/api-base";
import { copyText } from "../broker-utils";

const makeEmptyUpstoxForm = () => ({
  account_label: "Upstox India",
  client_id: "",
  client_secret: "",
  redirect_uri: process.env.NEXT_PUBLIC_UPSTOX_REDIRECT_URI || getBackendCallbackUrl("/api/v1/broker-accounts/upstox/callback"),
});

/** Upstox OAuth form (moved unchanged from the old Brokers page). OAuth returns to /brokers. */
export function UpstoxForm({ editing }: { editing: BrokerAccount | null }) {
  const { showToast } = useToast();
  const [saving, setSaving] = useState(false);
  const [connectingUpstox, setConnectingUpstox] = useState(false);
  const [upstoxForm, setUpstoxForm] = useState(() => ({
    ...makeEmptyUpstoxForm(),
    ...(editing ? { account_label: editing.account_label || "Upstox India", client_id: editing.oauth_client_id || "", redirect_uri: editing.oauth_redirect_uri || makeEmptyUpstoxForm().redirect_uri } : {}),
  }));

  useEffect(() => {
    let cancelled = false;
    liveTradingApi.getBrokerRedirectUri("upstox").then((redirect) => {
      if (!cancelled && redirect.redirect_uri) setUpstoxForm((prev) => ({ ...prev, redirect_uri: redirect.redirect_uri }));
    }).catch(() => {
      // Keep local fallback when API is still restarting.
    });
    return () => { cancelled = true; };
  }, []);

  const submitUpstox = async (event: FormEvent) => {
    event.preventDefault();
    if (editing && !upstoxForm.client_secret) {
      showToast("For security, enter the Upstox Client Secret again before reconnecting.", "error");
      return;
    }
    try {
      setSaving(true);
      setConnectingUpstox(true);
      const account = editing ? await liveTradingApi.updateBrokerAccount(editing.id, {
        account_label: upstoxForm.account_label,
        broker_name: "UPSTOX",
        broker_code: "UPSTOX",
        auth_type: "OAUTH2",
        mode: "DEMO",
        status: "PENDING_AUTH",
        server_name: "Upstox API v2",
        oauth_client_id: upstoxForm.client_id,
        encrypted_client_secret: upstoxForm.client_secret,
        oauth_redirect_uri: upstoxForm.redirect_uri,
        metadata_json: { provider: "UPSTOX", market: "INDIAN_EQUITY", credential_mode: "BYO" },
      }) : await liveTradingApi.createUpstoxBrokerAccount({ ...upstoxForm, redirect_after: "/brokers" });
      const result = await liveTradingApi.getUpstoxAccountConnectUrl(account.id, "/brokers");
      window.location.href = result.auth_url;
    } catch (error: any) {
      showToast(error.message || "Failed to start Upstox OAuth", "error");
      setConnectingUpstox(false);
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={submitUpstox} className="space-y-4">
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <label className="text-sm text-purple-100">Account Label<input value={upstoxForm.account_label} onChange={(e) => setUpstoxForm({ ...upstoxForm, account_label: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        <label className="text-sm text-purple-100">Client ID / API Key<input value={upstoxForm.client_id} onChange={(e) => setUpstoxForm({ ...upstoxForm, client_id: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        <label className="text-sm text-purple-100">Client Secret<input value={upstoxForm.client_secret} onChange={(e) => setUpstoxForm({ ...upstoxForm, client_secret: e.target.value })} type="password" className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        <label className="text-sm text-purple-100">Redirect URI<div className="mt-1 flex gap-2"><input value={upstoxForm.redirect_uri} readOnly className="min-w-0 flex-1 rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" /><Button type="button" onClick={() => copyText(upstoxForm.redirect_uri, showToast, "Redirect URI copied")} className="gap-2 bg-white/10 text-white hover:bg-white/15"><Copy className="h-4 w-4" /> Copy</Button></div></label>
      </div>
      <div className="rounded-xl border border-yellow-500/20 bg-yellow-500/10 p-3 text-sm text-yellow-100">Use this exact Redirect URI in your broker developer app.</div>
      <Button type="submit" disabled={saving || connectingUpstox} className="gap-2 bg-brand-purple text-white hover:bg-brand-violet"><ExternalLink className="h-4 w-4" />{saving || connectingUpstox ? "Opening OAuth..." : "Save & Open OAuth"}</Button>
    </form>
  );
}

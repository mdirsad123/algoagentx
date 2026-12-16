"use client";

import { FormEvent, useEffect, useState } from "react";
import { Copy, ExternalLink } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { BrokerAccount } from "@/types/live-trading";
import { getBackendCallbackUrl } from "@/lib/api-base";
import { copyText } from "../broker-utils";

const makeEmptyCtraderForm = () => ({
  account_label: "cTrader Open API",
  client_id: "",
  client_secret: "",
  redirect_uri: getBackendCallbackUrl("/api/v1/broker-accounts/ctrader/callback"),
});

/** cTrader Open API OAuth form (moved unchanged from the old Brokers page). OAuth returns to /brokers. */
export function CtraderForm({ editing }: { editing: BrokerAccount | null }) {
  const { showToast } = useToast();
  const [saving, setSaving] = useState(false);
  const [ctraderForm, setCtraderForm] = useState(() => ({
    ...makeEmptyCtraderForm(),
    ...(editing ? { account_label: editing.account_label || "cTrader Open API", client_id: editing.oauth_client_id || "", redirect_uri: editing.oauth_redirect_uri || makeEmptyCtraderForm().redirect_uri } : {}),
  }));

  useEffect(() => {
    let cancelled = false;
    liveTradingApi.getBrokerRedirectUri("ctrader").then((redirect) => {
      if (!cancelled && redirect.redirect_uri) setCtraderForm((prev) => ({ ...prev, redirect_uri: redirect.redirect_uri }));
    }).catch(() => {
      // Keep local fallback when API is still restarting.
    });
    return () => { cancelled = true; };
  }, []);

  const submitCtrader = async (event: FormEvent) => {
    event.preventDefault();
    if (editing && !ctraderForm.client_secret) {
      showToast("For security, enter the cTrader Client Secret again before reconnecting.", "error");
      return;
    }
    try {
      setSaving(true);
      const result = await liveTradingApi.connectCtraderOAuth({
        broker_account_id: editing?.id || null,
        account_label: ctraderForm.account_label,
        client_id: ctraderForm.client_id,
        client_secret: ctraderForm.client_secret,
        redirect_uri: ctraderForm.redirect_uri,
        redirect_after: "/brokers",
      });
      window.location.href = result.auth_url;
    } catch (error: any) {
      showToast(error.message || "Failed to start cTrader OAuth", "error");
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={submitCtrader} className="space-y-4">
      <div className="rounded-xl border border-blue-400/20 bg-blue-500/10 p-3 text-sm text-blue-100">Use this exact Redirect URI in your cTrader Open API application. Market data setup is enabled; order execution stays disabled in this phase.</div>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <label className="text-sm text-purple-100">Account Label<input value={ctraderForm.account_label} onChange={(e) => setCtraderForm({ ...ctraderForm, account_label: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        <label className="text-sm text-purple-100">Client ID / API Key<input value={ctraderForm.client_id} onChange={(e) => setCtraderForm({ ...ctraderForm, client_id: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        <label className="text-sm text-purple-100">Client Secret<input value={ctraderForm.client_secret} onChange={(e) => setCtraderForm({ ...ctraderForm, client_secret: e.target.value })} type="password" className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        <label className="text-sm text-purple-100">Redirect URI<div className="mt-1 flex gap-2"><input value={ctraderForm.redirect_uri} readOnly className="min-w-0 flex-1 rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" /><Button type="button" onClick={() => copyText(ctraderForm.redirect_uri, showToast, "cTrader Redirect URI copied")} className="gap-2 bg-white/10 text-white hover:bg-white/15"><Copy className="h-4 w-4" /> Copy</Button></div></label>
      </div>
      <Button type="submit" disabled={saving} className="gap-2 bg-brand-purple text-white hover:bg-brand-violet"><ExternalLink className="h-4 w-4" />{saving ? "Opening OAuth..." : "Save & Open cTrader OAuth"}</Button>
    </form>
  );
}

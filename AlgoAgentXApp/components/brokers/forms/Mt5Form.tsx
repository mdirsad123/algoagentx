"use client";

import { FormEvent, useState } from "react";
import { Download, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { BrokerAccount, LiveMode, MT5AgentStatus } from "@/types/live-trading";
import { AgentStatusPanel, TokenPanel, copyText } from "../broker-utils";

export const emptyMt5Form = {
  account_label: "MT5 Demo",
  broker_name: "MT5",
  broker_code: "MT5",
  mode: "DEMO" as LiveMode,
  server_name: "",
  login_id: "",
};

/** MT5 Agent connect/edit form (moved unchanged from the old Brokers page). Stays open to show the token. */
export function Mt5Form({ editing: initialEditing, providerId, agentStatus, initialToken = "", onSaved }: {
  editing: BrokerAccount | null;
  providerId?: string | null;
  agentStatus?: MT5AgentStatus | null;
  initialToken?: string;
  onSaved: () => void | Promise<void>;
}) {
  const { showToast } = useToast();
  const [editing, setEditing] = useState<BrokerAccount | null>(initialEditing);
  const [saving, setSaving] = useState(false);
  const [generatedAgentToken, setGeneratedAgentToken] = useState(initialToken);
  const [form, setForm] = useState(initialEditing ? { ...emptyMt5Form, account_label: initialEditing.account_label || "MT5 Demo", server_name: initialEditing.server_name || "", login_id: initialEditing.login_id || "" } : emptyMt5Form);

  const submitMt5 = async (event: FormEvent) => {
    event.preventDefault();
    try {
      setSaving(true);
      const payload = {
        broker_provider_id: providerId || null,
        broker_name: "MT5",
        broker_code: "MT5",
        auth_type: "MT5_AGENT",
        account_label: form.account_label,
        mode: "DEMO" as const,
        status: editing?.status || "DISCONNECTED" as const,
        server_name: form.server_name || null,
        login_id: form.login_id || null,
        metadata_json: { provider: "MT5", setup_mode: "MT5_AGENT", mt5_agent: { status: "AGENT_REQUIRED", message: "Install AlgoAgentX MT5 Agent on your Windows PC or VPS where MetaTrader 5 is running." } },
      };
      const savedAccount = editing ? await liveTradingApi.updateBrokerAccount(editing.id, payload) : await liveTradingApi.createBrokerAccount(payload);
      const tokenResult = await liveTradingApi.generateMt5AgentToken(savedAccount.id, "DEMO");
      setGeneratedAgentToken(tokenResult.agent_token);
      setEditing(savedAccount);
      showToast("MT5 Agent token generated. Copy it now; it is shown only once.", "success");
      await onSaved();
    } catch (error: any) {
      showToast(error.message || "Failed to save MT5 Agent account", "error");
    } finally {
      setSaving(false);
    }
  };

  const testConnection = async (broker: BrokerAccount) => {
    try {
      const result = await liveTradingApi.testBrokerConnection(broker.id);
      showToast(result.connection.message || (result.connection.connected ? "Broker connected" : "Broker connection failed"), result.connection.connected ? "success" : "error");
      await onSaved();
    } catch (error: any) {
      showToast(error.message || "Connection test failed", "error");
    }
  };

  const downloadMt5Agent = () => window.open(liveTradingApi.getMt5AgentDownloadUrl(), "_blank", "noopener,noreferrer");

  return (
    <form onSubmit={submitMt5} className="space-y-4">
      <div className="rounded-xl border border-blue-400/20 bg-blue-500/10 p-4 text-sm text-blue-100">
        <div className="font-semibold text-white">Install AlgoAgentX MT5 Agent on your Windows PC or VPS where MetaTrader 5 is running.</div>
        <ol className="mt-3 list-decimal space-y-1 pl-5"><li>Install MetaTrader 5 on Windows/VPS.</li><li>Login to your broker account.</li><li>Enable Algo Trading.</li><li>Download AlgoAgentX MT5 Agent.</li><li>Paste the Agent Token into config.json.</li><li>Run the Agent.</li></ol>
      </div>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <label className="text-sm text-purple-100">Account Label<input value={form.account_label} onChange={(e) => setForm({ ...form, account_label: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" required /></label>
        <label className="text-sm text-purple-100">Provider<input value="MT5 Agent / MetaTrader 5" readOnly className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" /></label>
        <label className="text-sm text-purple-100">Trading Mode<input value="DEMO" readOnly className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" /></label>
      </div>
      {editing && agentStatus && <AgentStatusPanel agent={agentStatus} />}
      {generatedAgentToken && <TokenPanel token={generatedAgentToken} onCopy={() => copyText(generatedAgentToken, showToast, "Agent token copied")} />}
      <div className="flex flex-wrap gap-2"><Button type="submit" disabled={saving} className="bg-brand-purple text-white hover:bg-brand-violet">{saving ? "Saving..." : editing ? "Generate New Agent Token" : "Save & Generate Agent Token"}</Button><Button type="button" onClick={downloadMt5Agent} className="gap-2 bg-white/10 text-white hover:bg-white/15"><Download className="h-4 w-4" /> Download Agent</Button>{editing && <Button type="button" onClick={() => testConnection(editing)} className="gap-2 bg-white/10 text-white hover:bg-white/15"><RefreshCw className="h-4 w-4" /> Test Agent Connection</Button>}</div>
    </form>
  );
}

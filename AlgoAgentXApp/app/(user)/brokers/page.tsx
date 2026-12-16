"use client";

import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { ChevronRight, Layers, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/PageHeader";
import { PageShell } from "@/components/ui/PageShell";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { useToast } from "@/components/shared/toast";
import { AddBrokerDialog } from "@/components/brokers/AddBrokerDialog";
import { AttentionRow, BrokerCard } from "@/components/brokers/BrokerCard";
import { ANALYTICS_PROVIDERS, brokerCodeOf, statusOf } from "@/components/brokers/broker-utils";
import { useBrokerAccounts } from "@/components/brokers/useBrokerAccounts";
import type { BrokerAccount } from "@/types/live-trading";

/** Broker list: small cards of connected accounts; everything else sits in "Needs attention". */
export default function BrokersPage() {
  const { showToast } = useToast();
  const { providers, brokers, agentStatuses, usage, loading, reload } = useBrokerAccounts();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<BrokerAccount | null>(null);
  const [attentionOpen, setAttentionOpen] = useState(false);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const brokerParam = params.get("broker");
    if (brokerParam === "upstox" || brokerParam === "ctrader") {
      const label = brokerParam === "ctrader" ? "cTrader" : "Upstox";
      if (params.get("connected") === "true") showToast(brokerParam === "ctrader" ? "cTrader account connected successfully." : `${label} connected successfully`, "success");
      else if (params.get("connected") === "false") showToast(params.get("error") || `${label} connection failed`, "error");
      window.history.replaceState({}, "", window.location.pathname);
    }
    // Runs once for the OAuth return.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const { connected, attention } = useMemo(() => {
    const connectedRows: BrokerAccount[] = [];
    const attentionRows: BrokerAccount[] = [];
    brokers.forEach((broker) => (statusOf(broker, agentStatuses[broker.id]) === "CONNECTED" ? connectedRows : attentionRows).push(broker));
    return { connected: connectedRows, attention: attentionRows };
  }, [brokers, agentStatuses]);

  const openAdd = () => { setEditing(null); setDialogOpen(true); };
  const openReconnect = (broker: BrokerAccount) => { setEditing(broker); setDialogOpen(true); };
  const analyticsCount = brokers.filter((broker) => ANALYTICS_PROVIDERS.has(brokerCodeOf(broker))).length;
  const full = usage != null && usage.used >= usage.limit;

  return (
    <PageShell>
      <PageHeader
        title="Brokers"
        subtitle="Your connected broker accounts. Open one to see its statistics."
        actions={
          <div className="flex flex-wrap gap-2">
            {analyticsCount > 1 ? (
              <Button asChild variant="outline" className="gap-2 border-white/15 bg-white/5 text-white">
                <Link href="/brokers/all"><Layers className="h-4 w-4" /> All accounts</Link>
              </Button>
            ) : null}
            <Button onClick={openAdd} className="gap-2 bg-brand-purple text-white hover:bg-brand-violet"><Plus className="h-4 w-4" /> Add Broker</Button>
          </div>
        }
      />
      {usage ? (
        <p className={`px-1 text-xs ${full ? "text-amber-200" : "text-purple-200/80"}`}>
          {usage.used} of {usage.limit} broker connections used on your {usage.plan_code} plan.
          {usage.used > usage.limit ? " Existing brokers are kept, but new ones are blocked." : full ? " Limit reached." : ""}
          {full ? <Link href="/pricing" className="ml-1 font-semibold underline">View plans</Link> : null}
        </p>
      ) : null}

      {loading && brokers.length === 0 ? (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {[0, 1, 2].map((i) => <div key={i} className="h-40 animate-pulse rounded-2xl border border-white/10 bg-white/[0.04]" />)}
        </div>
      ) : brokers.length === 0 ? (
        <div className="rounded-2xl border border-white/10 bg-white/5 p-6 text-purple-100">No broker accounts yet. Click Add Broker to start.</div>
      ) : (
        <>
          {connected.length ? (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
              {connected.map((broker) => <BrokerCard key={broker.id} broker={broker} agent={agentStatuses[broker.id]} />)}
            </div>
          ) : (
            <div className="rounded-2xl border border-white/10 bg-white/5 p-6 text-sm text-purple-100">No connected accounts right now. Open Needs attention below to reconnect.</div>
          )}

          {attention.length ? (
            <Collapsible open={attentionOpen} onOpenChange={setAttentionOpen}>
              <CollapsibleTrigger className="flex items-center gap-2 rounded-lg px-1 py-2 text-sm font-semibold text-amber-100 hover:text-white">
                <ChevronRight className={`h-4 w-4 transition-transform ${attentionOpen ? "rotate-90" : ""}`} />
                Needs attention ({attention.length})
              </CollapsibleTrigger>
              <CollapsibleContent className="space-y-2">
                {attention.map((broker) => <AttentionRow key={broker.id} broker={broker} agent={agentStatuses[broker.id]} onReconnect={openReconnect} />)}
              </CollapsibleContent>
            </Collapsible>
          ) : null}
        </>
      )}

      <AddBrokerDialog
        open={dialogOpen}
        onOpenChange={(open) => { setDialogOpen(open); if (!open) setEditing(null); }}
        providers={providers}
        editing={editing}
        agentStatus={editing ? agentStatuses[editing.id] : null}
        usage={usage}
        onChanged={reload}
      />
    </PageShell>
  );
}

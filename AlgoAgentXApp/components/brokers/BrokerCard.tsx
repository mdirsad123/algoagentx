"use client";

import Link from "next/link";
import { ChevronRight, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { BrokerAccount, MT5AgentStatus } from "@/types/live-trading";
import { StatusDot, ageText, brokerCodeOf, cardBalance, formatAmount, providerShortName, statusOf } from "./broker-utils";

/** Broker list card: name, status, balance, provider and View. Nothing else. */
export function BrokerCard({ broker, agent }: { broker: BrokerAccount; agent?: MT5AgentStatus | null }) {
  const status = statusOf(broker, agent);
  const balance = cardBalance(broker, agent);
  return (
    <div className="flex min-w-0 flex-col justify-between gap-4 rounded-2xl border border-white/10 bg-white/[0.04] p-4 transition hover:border-white/20 hover:bg-white/[0.06]">
      <div className="min-w-0">
        <h3 className="truncate text-base font-semibold text-white" title={broker.account_label}>{broker.account_label}</h3>
        <div className="mt-1"><StatusDot status={status} /></div>
      </div>
      <div>
        <p className="text-2xl font-bold tracking-tight text-white">{formatAmount(balance.value, balance.currency)}</p>
        {balance.value !== null && balance.stale ? <p className="text-xs text-amber-200/80">Updated {ageText(balance.ageSeconds)}</p> : <p className="text-xs text-transparent" aria-hidden>.</p>}
      </div>
      <div className="flex items-center justify-between gap-2">
        <span className="truncate text-sm text-purple-200">{providerShortName(brokerCodeOf(broker))}</span>
        <Button asChild size="sm" className="gap-1 bg-brand-purple text-white hover:bg-brand-violet">
          <Link href={`/brokers/${broker.id}`}>View <ChevronRight className="h-4 w-4" /></Link>
        </Button>
      </div>
    </div>
  );
}

/** One row of the collapsed "Needs attention" list: never hides an account completely. */
export function AttentionRow({ broker, agent, onReconnect }: { broker: BrokerAccount; agent?: MT5AgentStatus | null; onReconnect: (broker: BrokerAccount) => void }) {
  const status = statusOf(broker, agent);
  return (
    <div className="flex flex-col gap-2 rounded-xl border border-white/10 bg-white/[0.03] px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0">
        <p className="truncate font-medium text-white">{broker.account_label}</p>
        <div className="flex flex-wrap items-center gap-3 text-xs text-purple-200"><StatusDot status={status} /><span>{providerShortName(brokerCodeOf(broker))}</span></div>
      </div>
      <div className="flex gap-2">
        <Button size="sm" variant="outline" asChild className="border-white/15 text-white"><Link href={`/brokers/${broker.id}`}>View</Link></Button>
        <Button size="sm" onClick={() => onReconnect(broker)} className="gap-1 bg-white/10 text-white hover:bg-white/15"><RefreshCw className="h-4 w-4" /> Reconnect</Button>
      </div>
    </div>
  );
}

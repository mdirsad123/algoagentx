"use client";

import { useCallback, useEffect, useState } from "react";
import { apiGet } from "@/lib/axios";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { BrokerAccount, BrokerProvider, MT5AgentStatus } from "@/types/live-trading";
import type { PlanUsage } from "./AddBrokerDialog";
import { brokerCodeOf } from "./broker-utils";

/** Saved broker accounts, providers, MT5 agent status and plan usage. All database reads; no broker call. */
export function useBrokerAccounts() {
  const { showToast } = useToast();
  const [providers, setProviders] = useState<BrokerProvider[]>([]);
  const [brokers, setBrokers] = useState<BrokerAccount[]>([]);
  const [agentStatuses, setAgentStatuses] = useState<Record<string, MT5AgentStatus | null>>({});
  const [usage, setUsage] = useState<PlanUsage | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    try {
      setLoading(true);
      const [providerRows, accountRows] = await Promise.all([liveTradingApi.listAvailableBrokerProviders(), liveTradingApi.listBrokerAccounts()]);
      setProviders(providerRows);
      setBrokers(accountRows);
      const mt5Rows = accountRows.filter((b) => brokerCodeOf(b) === "MT5");
      const statusEntries = await Promise.all(mt5Rows.map(async (b) => {
        try { return [b.id, await liveTradingApi.getMt5AgentStatus(b.id)] as const; } catch { return [b.id, null] as const; }
      }));
      setAgentStatuses(Object.fromEntries(statusEntries));
      apiGet<PlanUsage>("/api/v1/broker-accounts/plan-usage").then(setUsage).catch(() => setUsage(null));
    } catch (error: any) {
      showToast(error.message || "Failed to load broker accounts", "error");
    } finally {
      setLoading(false);
    }
  }, [showToast]);

  useEffect(() => { void load(); }, [load]);

  return { providers, brokers, agentStatuses, usage, loading, reload: load };
}

"use client";

import { useEffect, useState, type ReactNode } from "react";
import Link from "next/link";
import { ArrowLeft, ChevronDown, Layers, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import type { BrokerSyncStatus } from "@/lib/api/broker-analytics";
import { formatDateTimeIST } from "@/lib/timezone";
import type { BrokerAccount } from "@/types/live-trading";
import { brokerCodeOf, providerShortName, statusBadge } from "./broker-utils";
import { FilterPopover } from "./FilterPopover";
import type { OverviewFilterState } from "./overview-filters";

function lastSyncedText(sync: BrokerSyncStatus | null) {
  if (!sync || !sync.last_synced_at) return "Never synced";
  return `Last synced ${formatDateTimeIST(sync.last_synced_at)}`;
}

const mmss = (seconds: number) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;

/** Selector, status, Filter, Sync and Manage. Sync is the only control here that leads to a broker read. */
export function AccountTopBar({ account, accounts, status, sync, syncSupported, syncing, onSync, filters, symbols, tags, onFilters, onSelectAccount, manage }: {
  account: BrokerAccount;
  accounts: BrokerAccount[];
  status: string;
  sync: BrokerSyncStatus | null;
  syncSupported: boolean;
  syncing: boolean;
  onSync: () => void;
  filters: OverviewFilterState;
  symbols: string[];
  tags: string[];
  onFilters: (next: OverviewFilterState) => void;
  onSelectAccount: (id: string) => void;
  manage: ReactNode;
}) {
  const [cooldown, setCooldown] = useState(0);

  useEffect(() => { setCooldown(sync?.cooldown_seconds || 0); }, [sync?.cooldown_seconds, sync?.finished_at]);
  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setTimeout(() => setCooldown((value) => Math.max(0, value - 1)), 1000);
    return () => window.clearTimeout(timer);
  }, [cooldown]);

  const running = syncing || Boolean(sync?.active);
  const syncLabel = running ? "Syncing..." : cooldown > 0 ? `Sync (${mmss(cooldown)})` : "Sync";

  return (
    <div className="rounded-2xl border border-white/[0.08] bg-gradient-to-br from-navy-800/90 to-navy-900/80 px-4 py-4 shadow-card sm:px-6">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Link href="/brokers" className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-sm text-purple-200 hover:bg-white/10 hover:text-white"><ArrowLeft className="h-4 w-4" /> Brokers</Link>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button variant="outline" className="max-w-[16rem] gap-2 border-white/15 bg-white/5 text-white sm:max-w-xs">
                <span className="truncate">{account.account_label}</span><ChevronDown className="h-4 w-4 shrink-0" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="max-h-80 w-72 overflow-y-auto">
              {accounts.map((row) => (
                <DropdownMenuItem key={row.id} onSelect={() => onSelectAccount(row.id)} className={row.id === account.id ? "font-semibold" : ""}>
                  <span className="truncate">{row.account_label}</span>
                  <span className="ml-auto pl-2 text-xs text-muted-foreground">{providerShortName(brokerCodeOf(row))}</span>
                </DropdownMenuItem>
              ))}
              {accounts.length > 1 ? (
                <>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem asChild>
                    <Link href="/brokers/all" className="flex items-center gap-2"><Layers className="h-4 w-4" /> All accounts</Link>
                  </DropdownMenuItem>
                </>
              ) : null}
            </DropdownMenuContent>
          </DropdownMenu>
          {statusBadge(status)}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {syncSupported ? (
            <FilterPopover filters={filters} symbols={symbols} tags={tags} onFilters={onFilters} />
          ) : null}
          {syncSupported ? (
            <Button onClick={onSync} disabled={running || cooldown > 0} className="gap-2 bg-brand-purple text-white hover:bg-brand-violet" title="Fetch new closed trades, balance and open positions from the broker">
              <RefreshCw className={`h-4 w-4 ${running ? "animate-spin" : ""}`} /> {syncLabel}
            </Button>
          ) : null}
          {manage}
        </div>
      </div>
      <p className="mt-2 text-sm text-purple-200">{providerShortName(brokerCodeOf(account))}{syncSupported ? ` · ${lastSyncedText(sync)}` : ""}</p>
    </div>
  );
}

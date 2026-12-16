"use client";

import { useEffect, useState } from "react";
import { Download, NotebookPen, StickyNote } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/shared/toast";
import { brokerAnalyticsApi, type AccountTrade, type AnalyticsFilters, type CombinedScope, type OpenPosition } from "@/lib/api/broker-analytics";
import { formatDateTimeIST } from "@/lib/timezone";
import { formatAmount } from "./broker-utils";
import { holdText } from "./AccountStatistics";
import { JournalDialog } from "./JournalDialog";

const PAGE_SIZE = 25;
const tone = (value: number | null | undefined) => (value == null ? "" : value > 0 ? "text-emerald-300" : value < 0 ? "text-rose-300" : "text-purple-100");
const num = (value: unknown) => (value === null || value === undefined || value === "" ? "—" : Number(value).toLocaleString(undefined, { maximumFractionDigits: 5 }));
const sideText = (side?: string | null) => (side === "LONG" ? "Long" : side === "SHORT" ? "Short" : "—");

/** Closed-trade rows (shared by the trades table and the calendar day popup). */
function JournalCell({ trade }: { trade: AccountTrade }) {
  const tags = trade.tags || [];
  if (!tags.length && !trade.note) return <span className="text-purple-200/40">—</span>;
  return (
    <span className="inline-flex max-w-[14rem] items-center gap-1" title={[tags.join(", "), trade.note || ""].filter(Boolean).join("\n")}>
      {tags.slice(0, 2).map((tag) => <span key={tag} className="truncate rounded-full bg-brand-purple/25 px-1.5 py-0.5 text-[11px] text-purple-50">{tag}</span>)}
      {tags.length > 2 ? <span className="text-[11px] text-purple-200">+{tags.length - 2}</span> : null}
      {trade.note ? <StickyNote className="h-3.5 w-3.5 shrink-0 text-amber-200" aria-label="Has note" /> : null}
    </span>
  );
}

export function ClosedTradesTable({ rows, currency, timeBasis, showAccount, onEdit }: {
  rows: AccountTrade[];
  currency: string;
  timeBasis?: string;
  showAccount?: boolean;
  onEdit?: (trade: AccountTrade) => void;
}) {
  const time = (value: string | null) => (value ? (timeBasis === "BROKER_SERVER_TIME" ? value.slice(0, 16).replace("T", " ") : formatDateTimeIST(value)) : "—");
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[820px] text-sm">
        <thead>
          <tr className="text-left text-xs uppercase tracking-wide text-purple-200/70">
            {showAccount ? <th className="py-2 pr-3 font-medium">Account</th> : null}
            <th className="py-2 pr-3 font-medium">Closed</th><th className="py-2 pr-3 font-medium">Symbol</th><th className="py-2 pr-3 font-medium">Side</th>
            <th className="py-2 pr-3 text-right font-medium">Qty</th><th className="py-2 pr-3 text-right font-medium">Open</th><th className="py-2 pr-3 text-right font-medium">Close</th>
            <th className="py-2 pr-3 text-right font-medium">Hold</th><th className="py-2 pr-3 text-right font-medium">Fees</th><th className="py-2 pr-3 text-right font-medium">Net P&amp;L</th>
            <th className="py-2 font-medium">Journal</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((t) => (
            <tr key={`${t.account_id || ""}:${t.id}`} className="border-t border-white/5">
              {showAccount ? <td className="max-w-[10rem] truncate py-2 pr-3 text-purple-100">{t.account_label || "—"}</td> : null}
              <td className="whitespace-nowrap py-2 pr-3 text-purple-100">{time(t.closed_at)}</td>
              <td className="py-2 pr-3 text-white">{t.symbol || "—"}</td>
              <td className="py-2 pr-3 text-purple-100">{sideText(t.side)}</td>
              <td className="py-2 pr-3 text-right text-purple-100">{num(t.quantity)}</td>
              <td className="py-2 pr-3 text-right text-purple-100">{num(t.open_price)}</td>
              <td className="py-2 pr-3 text-right text-purple-100">{num(t.close_price)}</td>
              <td className="py-2 pr-3 text-right text-purple-100">{holdText(t.hold_seconds)}</td>
              <td className="py-2 pr-3 text-right text-purple-100">{formatAmount(Number(t.commission || 0) + Number(t.swap || 0), currency)}</td>
              <td className={`py-2 pr-3 text-right font-semibold ${tone(t.net_pnl)}`}>{formatAmount(t.net_pnl, currency, true)}</td>
              <td className="py-2">
                <span className="flex items-center gap-1.5">
                  <JournalCell trade={t} />
                  {onEdit ? (
                    <button type="button" onClick={() => onEdit(t)} className="ml-auto rounded-md p-1 text-purple-200 hover:bg-white/10 hover:text-white" aria-label="Edit note and tags" title="Note and tags">
                      <NotebookPen className="h-4 w-4" />
                    </button>
                  ) : null}
                </span>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/**
 * F. Closed trades (25 per page, filtered) with journal notes/tags and CSV export, plus open positions saved at the
 * last sync. With `combined` it lists the trades of several accounts (all-accounts view; no open positions tab).
 */
export function AccountTrades({ accountId, filters, currency, openPositions, openAsOf, timeBasis, refreshKey, combined, tagSuggestions = [], onJournalSaved }: {
  accountId: string;
  filters: AnalyticsFilters;
  currency: string;
  openPositions?: OpenPosition[];
  openAsOf?: string | null;
  timeBasis?: string;
  refreshKey: number;
  combined?: CombinedScope;
  tagSuggestions?: string[];
  onJournalSaved?: () => void;
}) {
  const { showToast } = useToast();
  const [tab, setTab] = useState<"closed" | "open">("closed");
  const [editing, setEditing] = useState<AccountTrade | null>(null);
  const [exporting, setExporting] = useState(false);
  const [suggestions, setSuggestions] = useState<string[]>(tagSuggestions);
  const scopeKey = JSON.stringify(combined || null);
  const [page, setPage] = useState(1);
  const [rows, setRows] = useState<AccountTrade[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const filterKey = JSON.stringify(filters);

  useEffect(() => { setPage(1); }, [accountId, filterKey, scopeKey]);
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    const load = combined ? brokerAnalyticsApi.getCombinedTrades(filters, combined, page, PAGE_SIZE) : brokerAnalyticsApi.getTrades(accountId, filters, page, PAGE_SIZE);
    load
      .then((result) => { if (!cancelled) { setRows(result.rows); setTotal(result.total); } })
      .catch(() => { if (!cancelled) { setRows([]); setTotal(0); } })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
    // filters is represented by filterKey
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accountId, filterKey, scopeKey, page, refreshKey]);

  // The user's tags across accounts, for suggestions in the journal editor (database read).
  useEffect(() => {
    let cancelled = false;
    brokerAnalyticsApi.getJournalTags().then((tags) => { if (!cancelled) setSuggestions(tags); }).catch(() => undefined);
    return () => { cancelled = true; };
  }, [refreshKey]);

  const exportCsv = async () => {
    try {
      setExporting(true);
      if (combined) await brokerAnalyticsApi.exportCombinedTrades(filters, combined);
      else await brokerAnalyticsApi.exportTrades(accountId, filters);
    } catch (err: any) {
      showToast(err?.message || "Could not export trades", "error");
    } finally {
      setExporting(false);
    }
  };

  const saved = (trade: AccountTrade, note: string | null, tags: string[]) => {
    setRows((current) => current.map((row) => (row.id === trade.id && row.account_id === trade.account_id ? { ...row, note, tags } : row)));
    setSuggestions((current) => [...current, ...tags.filter((t) => !current.some((c) => c.toLowerCase() === t.toLowerCase()))]);
    onJournalSaved?.();
  };

  const positions = openPositions || [];
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  return (
    <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
      <div className="mb-3 flex flex-wrap items-center gap-2">
        {(combined || openPositions === undefined ? (["closed"] as const) : (["closed", "open"] as const)).map((key) => (
          <button key={key} type="button" onClick={() => setTab(key)} className={`rounded-lg px-3 py-1.5 text-sm font-medium ${tab === key ? "bg-brand-purple text-white" : "text-purple-100 hover:bg-white/10"}`}>
            {key === "closed" ? `Closed trades (${total})` : `Open positions (${positions.length})`}
          </button>
        ))}
        {tab === "closed" ? (
          <Button size="sm" variant="outline" className="ml-auto gap-2 border-white/15 bg-white/5 text-white" disabled={exporting || total === 0} onClick={() => void exportCsv()} title="Download the closed trades for the current filters as a CSV file">
            <Download className="h-4 w-4" /> {exporting ? "Exporting..." : "Export CSV"}
          </Button>
        ) : null}
      </div>
      {tab === "closed" ? (
        <>
          {rows.length ? <ClosedTradesTable rows={rows} currency={currency} timeBasis={timeBasis} showAccount={Boolean(combined)} onEdit={setEditing} /> : <p className="py-6 text-center text-sm text-purple-200/70">{loading ? "Loading trades..." : "No closed trades for these filters"}</p>}
          {pages > 1 ? (
            <div className="mt-3 flex items-center justify-between text-sm text-purple-200">
              <span>Page {page} of {pages}</span>
              <div className="flex gap-2">
                <Button size="sm" variant="outline" disabled={page <= 1 || loading} onClick={() => setPage(page - 1)}>Previous</Button>
                <Button size="sm" variant="outline" disabled={page >= pages || loading} onClick={() => setPage(page + 1)}>Next</Button>
              </div>
            </div>
          ) : null}
        </>
      ) : (
        <>
          <p className="mb-2 text-xs text-purple-200/70">As of last sync{openAsOf ? ` · ${formatDateTimeIST(openAsOf)}` : ""}</p>
          {positions.length ? (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[560px] text-sm">
                <thead><tr className="text-left text-xs uppercase tracking-wide text-purple-200/70"><th className="py-2 pr-3 font-medium">Symbol</th><th className="py-2 pr-3 font-medium">Side</th><th className="py-2 pr-3 text-right font-medium">Qty</th><th className="py-2 pr-3 text-right font-medium">Open price</th><th className="py-2 pr-3 font-medium">Opened</th><th className="py-2 text-right font-medium">Unrealized</th></tr></thead>
                <tbody>
                  {positions.map((p, index) => (
                    <tr key={p.id || index} className="border-t border-white/5">
                      <td className="py-2 pr-3 text-white">{p.symbol || "—"}</td>
                      <td className="py-2 pr-3 text-purple-100">{sideText(p.side)}</td>
                      <td className="py-2 pr-3 text-right text-purple-100">{num(p.quantity)}</td>
                      <td className="py-2 pr-3 text-right text-purple-100">{num(p.open_price)}</td>
                      <td className="whitespace-nowrap py-2 pr-3 text-purple-100">{p.opened_at ? formatDateTimeIST(p.opened_at) : "—"}</td>
                      <td className={`py-2 text-right font-semibold ${tone(p.unrealized_pnl == null ? null : Number(p.unrealized_pnl))}`}>{p.unrealized_pnl == null ? "—" : formatAmount(Number(p.unrealized_pnl), currency, true)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p className="py-6 text-center text-sm text-purple-200/70">No open positions at the last sync</p>}
        </>
      )}
      <JournalDialog trade={editing} accountId={accountId} currency={currency} suggestions={suggestions} onClose={() => setEditing(null)} onSaved={saved} />
    </div>
  );
}

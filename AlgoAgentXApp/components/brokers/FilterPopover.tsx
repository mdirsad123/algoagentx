"use client";

import { useEffect, useState } from "react";
import { Filter } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { EMPTY_FILTERS, RANGE_LABELS, activeFilterCount, type DateRange, type OverviewFilterState } from "./overview-filters";

const selectClass = "mt-1 w-full rounded-lg border border-white/10 bg-navy-800 px-3 py-2 text-sm normal-case tracking-normal text-white";

/** Date, symbol, side and journal tag. Filters only change statistics that come from saved closed trades. */
export function FilterPopover({ filters, symbols, tags, onFilters, note }: {
  filters: OverviewFilterState;
  symbols: string[];
  tags: string[];
  onFilters: (next: OverviewFilterState) => void;
  note?: string;
}) {
  const [draft, setDraft] = useState(filters);
  const [open, setOpen] = useState(false);
  useEffect(() => { if (open) setDraft(filters); }, [open, filters]);
  const count = activeFilterCount(filters);
  const tagOptions = draft.tag && !tags.some((t) => t.toLowerCase() === draft.tag.toLowerCase()) ? [draft.tag, ...tags] : tags;

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="outline" className="gap-2 border-white/15 bg-white/5 text-white"><Filter className="h-4 w-4" /> Filter{count ? ` (${count})` : ""}</Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80 space-y-3">
        <label className="block text-xs font-semibold uppercase tracking-wide text-muted-foreground">Date
          <select value={draft.range} onChange={(e) => setDraft({ ...draft, range: e.target.value as DateRange })} className={selectClass}>
            {(Object.keys(RANGE_LABELS) as DateRange[]).map((key) => <option key={key} value={key}>{RANGE_LABELS[key]}</option>)}
          </select>
        </label>
        {draft.range === "custom" ? (
          <div className="grid grid-cols-2 gap-2">
            <label className="text-xs text-muted-foreground">From<input type="date" value={draft.from} onChange={(e) => setDraft({ ...draft, from: e.target.value })} className="mt-1 w-full rounded-lg border border-white/10 bg-navy-800 px-2 py-1.5 text-sm text-white" /></label>
            <label className="text-xs text-muted-foreground">To<input type="date" value={draft.to} onChange={(e) => setDraft({ ...draft, to: e.target.value })} className="mt-1 w-full rounded-lg border border-white/10 bg-navy-800 px-2 py-1.5 text-sm text-white" /></label>
          </div>
        ) : null}
        <label className="block text-xs font-semibold uppercase tracking-wide text-muted-foreground">Symbol
          <select value={draft.symbol} onChange={(e) => setDraft({ ...draft, symbol: e.target.value })} className={selectClass}>
            <option value="">All symbols</option>
            {symbols.map((symbol) => <option key={symbol} value={symbol}>{symbol}</option>)}
          </select>
        </label>
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Side</p>
          <div className="mt-1 grid grid-cols-3 gap-1 rounded-lg border border-white/10 p-1">
            {(["", "LONG", "SHORT"] as const).map((side) => (
              <button key={side || "all"} type="button" onClick={() => setDraft({ ...draft, side })} className={`rounded-md px-2 py-1 text-sm ${draft.side === side ? "bg-brand-purple text-white" : "text-purple-100 hover:bg-white/10"}`}>{side ? side.charAt(0) + side.slice(1).toLowerCase() : "All"}</button>
            ))}
          </div>
        </div>
        <label className="block text-xs font-semibold uppercase tracking-wide text-muted-foreground">Tag
          <select value={draft.tag} onChange={(e) => setDraft({ ...draft, tag: e.target.value })} className={selectClass} disabled={!tagOptions.length}>
            <option value="">{tagOptions.length ? "All tags" : "No tags yet"}</option>
            {tagOptions.map((tag) => <option key={tag} value={tag}>{tag}</option>)}
          </select>
        </label>
        <p className="text-xs text-muted-foreground">{note || "Filters change closed-trade statistics only. Balance, equity, today P&L and funded limits always show the latest saved values."}</p>
        <div className="flex justify-between gap-2">
          <Button type="button" variant="ghost" size="sm" onClick={() => { onFilters(EMPTY_FILTERS); setOpen(false); }}>Reset</Button>
          <Button type="button" size="sm" className="bg-brand-purple text-white" onClick={() => { onFilters(draft); setOpen(false); }}>Apply</Button>
        </div>
      </PopoverContent>
    </Popover>
  );
}

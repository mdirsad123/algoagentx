"use client";

import { useEffect, useState } from "react";
import { X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useToast } from "@/components/shared/toast";
import { brokerAnalyticsApi, type AccountTrade } from "@/lib/api/broker-analytics";
import { formatDateTimeIST } from "@/lib/timezone";
import { formatAmount } from "./broker-utils";

export const MAX_TAGS = 10;
export const MAX_TAG_LENGTH = 30;
export const MAX_NOTE_LENGTH = 5000;

/** Same rules as the API: trimmed, single spaces, at most 30 characters, unique ignoring case, at most 10. */
export function addTag(tags: string[], raw: string): string[] {
  const tag = raw.split(/\s+/).filter(Boolean).join(" ").slice(0, MAX_TAG_LENGTH).trim();
  if (!tag || tags.length >= MAX_TAGS || tags.some((t) => t.toLowerCase() === tag.toLowerCase())) return tags;
  return [...tags, tag];
}

/** Note and tags of one closed trade. Saved in our database only; nothing is sent to the broker. */
export function JournalDialog({ trade, accountId, currency, suggestions, onClose, onSaved }: {
  trade: AccountTrade | null;
  accountId: string;
  currency: string;
  suggestions: string[];
  onClose: () => void;
  onSaved: (trade: AccountTrade, note: string | null, tags: string[]) => void;
}) {
  const { showToast } = useToast();
  const [note, setNote] = useState("");
  const [tags, setTags] = useState<string[]>([]);
  const [input, setInput] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setNote(trade?.note || "");
    setTags(trade?.tags || []);
    setInput("");
  }, [trade]);

  const commitInput = () => {
    if (!input.trim()) return;
    setTags((current) => addTag(current, input));
    setInput("");
  };

  const save = async () => {
    if (!trade) return;
    const finalTags = input.trim() ? addTag(tags, input) : tags;
    try {
      setSaving(true);
      const result = await brokerAnalyticsApi.saveJournal(trade.account_id || accountId, trade.id, { note: note.trim() || null, tags: finalTags });
      onSaved(trade, result.note, result.tags);
      showToast("Journal saved", "success");
      onClose();
    } catch (err: any) {
      showToast(err?.message || "Could not save the journal", "error");
    } finally {
      setSaving(false);
    }
  };

  const unused = suggestions.filter((s) => !tags.some((t) => t.toLowerCase() === s.toLowerCase())).slice(0, 12);

  return (
    <Dialog open={trade !== null} onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle className="text-white">Trade journal</DialogTitle>
          <DialogDescription>
            {trade ? `${trade.symbol || "—"} · ${trade.side === "SHORT" ? "Short" : trade.side === "LONG" ? "Long" : "—"} · ${formatAmount(trade.net_pnl, currency, true)} · closed ${formatDateTimeIST(trade.closed_at)}` : ""}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div>
            <p className="mb-1 text-xs font-semibold uppercase tracking-wide text-muted-foreground">Tags ({tags.length}/{MAX_TAGS})</p>
            <div className="flex min-h-[2.5rem] flex-wrap items-center gap-1.5 rounded-lg border border-white/10 bg-navy-800 px-2 py-1.5">
              {tags.map((tag) => (
                <span key={tag} className="inline-flex items-center gap-1 rounded-full bg-brand-purple/30 px-2 py-0.5 text-xs text-white">
                  {tag}
                  <button type="button" aria-label={`Remove ${tag}`} onClick={() => setTags(tags.filter((t) => t !== tag))} className="text-purple-200 hover:text-white"><X className="h-3 w-3" /></button>
                </span>
              ))}
              <input
                value={input}
                maxLength={MAX_TAG_LENGTH}
                disabled={tags.length >= MAX_TAGS}
                onChange={(e) => {
                  const value = e.target.value;
                  if (value.endsWith(",")) { setTags((current) => addTag(current, value.slice(0, -1))); setInput(""); }
                  else setInput(value);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") { e.preventDefault(); commitInput(); }
                  else if (e.key === "Backspace" && !input && tags.length) setTags(tags.slice(0, -1));
                }}
                onBlur={commitInput}
                placeholder={tags.length ? "" : "e.g. Breakout, London, Mistake"}
                className="min-w-[8rem] flex-1 bg-transparent px-1 py-0.5 text-sm text-white outline-none placeholder:text-purple-200/40"
              />
            </div>
            {unused.length ? (
              <div className="mt-2 flex flex-wrap gap-1.5">
                {unused.map((s) => (
                  <button key={s} type="button" disabled={tags.length >= MAX_TAGS} onClick={() => setTags(addTag(tags, s))} className="rounded-full border border-white/10 px-2 py-0.5 text-xs text-purple-100 hover:bg-white/10 disabled:opacity-40">+ {s}</button>
                ))}
              </div>
            ) : null}
          </div>
          <label className="block text-xs font-semibold uppercase tracking-wide text-muted-foreground">Note
            <textarea
              value={note}
              maxLength={MAX_NOTE_LENGTH}
              onChange={(e) => setNote(e.target.value)}
              rows={5}
              placeholder="Why did you take this trade? What went well or wrong?"
              className="mt-1 w-full resize-y rounded-lg border border-white/10 bg-navy-800 px-3 py-2 text-sm normal-case tracking-normal text-white placeholder:text-purple-200/40"
            />
            <span className="block text-right text-[11px] font-normal normal-case text-purple-200/60">{note.length}/{MAX_NOTE_LENGTH}</span>
          </label>
          <div className="flex justify-end gap-2">
            <Button type="button" variant="ghost" onClick={onClose} disabled={saving}>Cancel</Button>
            <Button type="button" className="bg-brand-purple text-white" onClick={() => void save()} disabled={saving}>{saving ? "Saving..." : "Save"}</Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { AlertCircle, Archive, ArchiveRestore, Copy, Globe2, Loader2, Lock, Pencil, PlayCircle, RefreshCcw, ShieldCheck, Wand2 } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { userStrategiesApi, type UserStrategyQuota } from "@/lib/api/user-strategies";
import { formatDateTimeIST } from "@/lib/timezone";
import type { UserStrategy } from "@/types/strategy-authoring";
import { LifecycleBadge, VERIFICATION_IN_PROGRESS, VerificationReport, VisibilityBadge } from "./UserStrategyStatus";

const METHOD_LABEL: Record<string, string> = {
  INDICATOR_BUILDER: "Indicator Builder",
  PYTHON_EDITOR: "Python code",
  PYTHON_UPLOAD: "Uploaded .py",
};

const errorText = (error: unknown, fallback: string) => (error instanceof Error && error.message ? error.message : fallback);
const actionBtn = "h-8 rounded-lg border-border/60 bg-card/30 px-2.5 text-xs text-foreground hover:bg-card/50";

export interface MyCreatedStrategiesProps {
  onEdit: (strategyId: string) => void;
  onCreate: () => void;
  /** Bumped by the parent when the create panel changed something. */
  refreshKey?: number;
}

/** Strategies the signed-in user authored (Builder / Python / upload), from /api/v1/user-strategies. */
export function MyCreatedStrategies({ onEdit, onCreate, refreshKey = 0 }: MyCreatedStrategiesProps) {
  const [items, setItems] = useState<UserStrategy[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showArchived, setShowArchived] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [quota, setQuota] = useState<UserStrategyQuota | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const data = await userStrategiesApi.list(showArchived);
      setItems(Array.isArray(data) ? data : []);
      userStrategiesApi.quota().then(setQuota).catch(() => setQuota(null));
    } catch (err) {
      setError(errorText(err, "Could not load your created strategies."));
    } finally {
      setLoading(false);
    }
  }, [showArchived]);

  useEffect(() => {
    setLoading(true);
    void load();
  }, [load, refreshKey]);

  // Refresh while any verification is in progress.
  const anyVerifying = items.some((item) => VERIFICATION_IN_PROGRESS.has(item.lifecycleStatus));
  useEffect(() => {
    if (!anyVerifying) return;
    const timer = window.setInterval(() => void load(), 3000);
    return () => window.clearInterval(timer);
  }, [anyVerifying, load]);

  const act = async (id: string, action: (id: string) => Promise<UserStrategy>, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusyId(id);
    setError(null);
    try {
      await action(id);
      await load();
    } catch (err) {
      setError(errorText(err, "The action failed."));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold tracking-tight text-foreground">My Created Strategies</h2>
          <p className="text-sm text-muted-foreground">Strategies you built yourself. Private until you publish them; your source code is never shared.</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
            <input type="checkbox" checked={showArchived} onChange={(e) => setShowArchived(e.target.checked)} className="accent-primary" />
            Show archived
          </label>
          <Button variant="outline" onClick={() => void load()} className={actionBtn} aria-label="Refresh">
            <RefreshCcw className="h-3.5 w-3.5" />
          </Button>
          <Button onClick={onCreate} className="h-8 rounded-lg bg-primary px-3 text-xs text-primary-foreground hover:bg-primary/90">
            <Wand2 className="mr-1.5 h-3.5 w-3.5" /> Create strategy
          </Button>
        </div>
      </div>

      {quota ? (
        <p className={`rounded-lg border px-3 py-2 text-xs ${quota.can_create ? "border-border/50 bg-card/20 text-muted-foreground" : "border-amber-400/30 bg-amber-400/10 text-amber-200"}`}>
          {quota.active} of {quota.limit} active custom strategies used on your {quota.plan_code} plan.
          {quota.over_limit
            ? " You are above your plan limit: existing strategies are kept, but archive some or upgrade to create new ones."
            : !quota.can_create
              ? " Archive a strategy or upgrade to create more."
              : ""}
          {!quota.can_create ? (
            <Link href="/pricing" className="ml-1 font-semibold underline">View plans</Link>
          ) : null}
        </p>
      ) : null}

      {error ? (
        <p role="alert" className="flex items-center gap-2 rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
          <AlertCircle className="h-3.5 w-3.5" /> {error}
        </p>
      ) : null}

      {loading ? (
        <div className="flex items-center gap-2 rounded-xl border border-border/50 bg-card/20 p-5 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" /> Loading your strategies…
        </div>
      ) : !items.length ? (
        <div className="rounded-xl border border-dashed border-border/60 bg-card/15 p-5 text-sm text-muted-foreground">
          You have not saved any strategies of your own yet. Use <span className="text-foreground">Create Strategy</span> to build one with the
          Indicator Builder, Python code or a .py upload.
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
          {items.map((item) => {
            const busy = busyId === item.id;
            const archived = item.lifecycleStatus === "ARCHIVED";
            return (
              <div key={item.id} className="space-y-3 rounded-xl border border-border/50 bg-card/25 p-4 shadow-lg backdrop-blur-xl">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <p className="truncate text-sm font-semibold text-foreground" title={item.name}>{item.name}</p>
                    <p className="mt-0.5 text-[11px] text-muted-foreground">
                      {METHOD_LABEL[item.creationMethod ?? ""] ?? "Custom"}
                      {item.market ? ` · ${item.market}` : ""}
                      {item.timeframe ? ` · ${item.timeframe}` : ""}
                      {item.updatedAt ? ` · updated ${formatDateTimeIST(item.updatedAt)}` : ""}
                    </p>
                  </div>
                  {busy ? <Loader2 className="h-4 w-4 shrink-0 animate-spin text-muted-foreground" /> : null}
                </div>
                <div className="flex flex-wrap gap-1.5">
                  <LifecycleBadge status={item.lifecycleStatus} />
                  <VisibilityBadge visibility={item.visibility} />
                  {item.verification && !item.verification.isCurrent ? (
                    <Badge className="border-amber-500/30 bg-amber-500/10 text-amber-200">Edited since last verification</Badge>
                  ) : null}
                </div>
                {item.description ? <p className="line-clamp-2 text-xs leading-5 text-muted-foreground">{item.description}</p> : null}

                <div className="flex flex-wrap gap-1.5">
                  {!archived ? (
                    <Button variant="outline" disabled={busy} onClick={() => onEdit(item.id)} className={actionBtn}>
                      <Pencil className="mr-1 h-3.5 w-3.5" /> Edit
                    </Button>
                  ) : null}
                  {!archived && !VERIFICATION_IN_PROGRESS.has(item.lifecycleStatus) ? (
                    <Button variant="outline" disabled={busy} onClick={() => void act(item.id, userStrategiesApi.verify)} className={actionBtn}>
                      <ShieldCheck className="mr-1 h-3.5 w-3.5" /> {item.verification ? "Verify again" : "Verify"}
                    </Button>
                  ) : null}
                  {item.backtestReady ? (
                    <Link href={`/backtest?strategyId=${encodeURIComponent(item.id)}`} className={`${actionBtn} inline-flex items-center border text-emerald-200`}>
                      <PlayCircle className="mr-1 h-3.5 w-3.5" /> Backtest
                    </Link>
                  ) : null}
                  {item.visibility === "PUBLIC" ? (
                    <Button variant="outline" disabled={busy} onClick={() => void act(item.id, userStrategiesApi.unpublish)} className={actionBtn}>
                      <Lock className="mr-1 h-3.5 w-3.5" /> Unpublish
                    </Button>
                  ) : item.backtestReady ? (
                    <Button
                      variant="outline"
                      disabled={busy}
                      onClick={() => void act(item.id, userStrategiesApi.publish, "Publish this strategy? Other users will be able to discover and backtest it. Your source code stays private.")}
                      className={actionBtn}
                    >
                      <Globe2 className="mr-1 h-3.5 w-3.5" /> Publish
                    </Button>
                  ) : null}
                  <Button variant="outline" disabled={busy} onClick={() => void act(item.id, userStrategiesApi.duplicate)} className={actionBtn}>
                    <Copy className="mr-1 h-3.5 w-3.5" /> Duplicate
                  </Button>
                  {archived ? (
                    <Button variant="outline" disabled={busy} onClick={() => void act(item.id, userStrategiesApi.restore)} className={actionBtn}>
                      <ArchiveRestore className="mr-1 h-3.5 w-3.5" /> Restore
                    </Button>
                  ) : (
                    <Button
                      variant="outline"
                      disabled={busy}
                      onClick={() => void act(item.id, userStrategiesApi.archive, "Archive this strategy? It will be unpublished and hidden from your list. You can restore it later.")}
                      className={actionBtn}
                    >
                      <Archive className="mr-1 h-3.5 w-3.5" /> Archive
                    </Button>
                  )}
                  {item.verification ? (
                    <Button variant="outline" onClick={() => setExpanded(expanded === item.id ? null : item.id)} className={actionBtn}>
                      {expanded === item.id ? "Hide result" : "View result"}
                    </Button>
                  ) : null}
                </div>
                {expanded === item.id && item.verification ? <VerificationReport run={item.verification} /> : null}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}

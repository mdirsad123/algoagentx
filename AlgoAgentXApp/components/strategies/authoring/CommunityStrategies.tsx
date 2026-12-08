"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { Loader2, PlayCircle, ShieldCheck, Users } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { userStrategiesApi } from "@/lib/api/user-strategies";
import { hasSession } from "@/lib/auth/session";
import { formatDateTimeIST } from "@/lib/timezone";
import type { PublicUserStrategy } from "@/types/strategy-authoring";

/**
 * Verified strategies other users chose to publish. Metadata only: the API never returns
 * their source code or builder settings. Requires sign-in; hidden for guests.
 */
export function CommunityStrategies() {
  const [items, setItems] = useState<PublicUserStrategy[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!hasSession()) {
      setItems([]);
      return;
    }
    userStrategiesApi
      .listPublic()
      .then((data) => setItems(Array.isArray(data) ? data : []))
      .catch((err) => {
        setItems([]);
        setError(err instanceof Error && err.message ? err.message : "Could not load community strategies.");
      });
  }, []);

  if (items === null) {
    return (
      <div className="flex items-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" /> Loading community strategies…
      </div>
    );
  }
  if (!items.length && !error) return null;

  return (
    <section className="space-y-4">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h2 className="flex items-center gap-2 text-lg font-semibold tracking-tight text-foreground">
            <Users className="h-4 w-4 text-violet-300" /> Community Strategies
          </h2>
          <p className="text-sm text-muted-foreground">Published by other traders and verified for backtesting. Source code stays with the author.</p>
        </div>
        <Badge className="border-border/60 bg-card/40 text-muted-foreground">{items.length} available</Badge>
      </div>
      {error ? <p className="text-xs text-rose-200">{error}</p> : null}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
        {items.map((item) => (
          <div key={item.id} className="flex flex-col justify-between gap-3 rounded-xl border border-border/50 bg-card/25 p-4 shadow-lg backdrop-blur-xl">
            <div className="space-y-1.5">
              <div className="flex items-start justify-between gap-2">
                <p className="text-sm font-semibold text-foreground">{item.name}</p>
                {item.isMine ? <Badge className="border-primary/30 bg-primary/10 text-violet-300">Yours</Badge> : null}
              </div>
              <p className="text-[11px] text-muted-foreground">
                by {item.creatorName || "a community member"}
                {item.market ? ` · ${item.market}` : ""}
                {item.timeframe ? ` · ${item.timeframe}` : ""}
              </p>
              {item.description ? <p className="line-clamp-3 text-xs leading-5 text-muted-foreground">{item.description}</p> : null}
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="flex items-center gap-1 text-[11px] text-emerald-300">
                <ShieldCheck className="h-3.5 w-3.5" /> Verified{item.verifiedAt ? ` ${formatDateTimeIST(item.verifiedAt)}` : ""}
              </span>
              <Link
                href={`/backtest?strategyId=${encodeURIComponent(item.id)}`}
                className="inline-flex items-center rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-2.5 py-1.5 text-xs text-emerald-200 hover:bg-emerald-500/20"
              >
                <PlayCircle className="mr-1 h-3.5 w-3.5" /> Backtest
              </Link>
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}

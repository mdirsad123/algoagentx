"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { ArrowUpRight, BookOpen, Headset, Lock, Search } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { GlassCard } from "@/components/ui/GlassCard";
import { Input } from "@/components/ui/input";
import { PageHeader } from "@/components/ui/PageHeader";
import { GUIDE_ARTICLES, GUIDE_CATEGORIES, searchGuide } from "@/lib/user-guide/guide";

export default function UserGuidePage() {
  const [query, setQuery] = useState("");
  const results = useMemo(() => searchGuide(query), [query]);

  return (
    <div className="mx-auto w-full min-w-0 max-w-6xl space-y-6">
      <PageHeader
        title="User Guide"
        subtitle="How each page of AlgoAgentX works, step by step, with fixes for common problems."
        actions={
          <Button asChild variant="outline" className="rounded-xl">
            <Link href="/support-tickets"><Headset className="mr-2 h-4 w-4" />Ask Support</Link>
          </Button>
        }
      />

      <div className="relative">
        <Search className="pointer-events-none absolute left-4 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
        <Input
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Search the guide, e.g. credits, drawdown, password…"
          aria-label="Search the user guide"
          className="h-12 rounded-xl border-white/[0.12] bg-card/30 pl-11"
        />
      </div>

      {results.length === 0 ? (
        <GlassCard hoverEffect={false} className="p-6 text-sm text-muted-foreground">
          No guide matches “{query}”. Try another word, or ask the AI Assistant on the{" "}
          <Link href="/support-tickets" className="text-purple-300 underline underline-offset-2">Support</Link> page.
        </GlassCard>
      ) : (
        GUIDE_CATEGORIES.map((category) => {
          const articles = results.filter((article) => article.category === category.key);
          if (!articles.length) return null;
          return (
            <section key={category.key} aria-labelledby={`guide-${category.key}`} className="space-y-3">
              <div>
                <h2 id={`guide-${category.key}`} className="flex items-center gap-2 text-base font-semibold text-white">
                  {category.key === "restricted" ? <Lock className="h-4 w-4 text-amber-300" /> : <BookOpen className="h-4 w-4 text-violet-300" />}
                  {category.title}
                </h2>
                <p className="text-xs text-muted-foreground">{category.description}</p>
              </div>
              <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
                {articles.map((article) => (
                  <Link
                    key={article.slug}
                    href={`/help/${article.slug}`}
                    className="group rounded-2xl border border-white/[0.08] bg-card/30 p-4 transition-colors hover:border-brand-lavender/40 hover:bg-card/50"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <h3 className="font-semibold text-white">{article.title}</h3>
                      <ArrowUpRight className="h-4 w-4 shrink-0 text-muted-foreground group-hover:text-brand-lavender" />
                    </div>
                    <p className="mt-1.5 text-sm text-muted-foreground">{article.summary}</p>
                    {article.access ? (
                      <Badge className="mt-3 border-amber-400/30 bg-amber-400/10 text-amber-100">Needs approval or plan</Badge>
                    ) : null}
                  </Link>
                ))}
              </div>
            </section>
          );
        })
      )}

      <p className="text-xs text-muted-foreground">
        {GUIDE_ARTICLES.length} guides. Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss.
      </p>
    </div>
  );
}

"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";
import { AlertTriangle, ArrowLeft, ArrowRight, Headset, Loader2, Lock, RefreshCw } from "lucide-react";

import { GuideMarkdown } from "@/components/user-guide/GuideMarkdown";
import { Button } from "@/components/ui/button";
import { GlassCard } from "@/components/ui/GlassCard";
import { PageHeader } from "@/components/ui/PageHeader";
import { findGuideArticle, guideArticleUrl, guideNeighbours, stripGuideTitle } from "@/lib/user-guide/guide";

type LoadState = { status: "loading" } | { status: "ready"; source: string } | { status: "error" };

export default function UserGuideArticlePage() {
  const params = useParams<{ slug: string }>();
  const slug = String(params?.slug || "");
  const article = findGuideArticle(slug);
  const { previous, next } = guideNeighbours(slug);
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (!article) return;
    let cancelled = false;
    setState({ status: "loading" });
    fetch(guideArticleUrl(article.slug), { cache: "no-cache" })
      .then((response) => (response.ok ? response.text() : Promise.reject(new Error(String(response.status)))))
      .then((text) => !cancelled && setState({ status: "ready", source: stripGuideTitle(text) }))
      .catch(() => !cancelled && setState({ status: "error" }));
    return () => {
      cancelled = true;
    };
  }, [article, attempt]);

  // Links from the AI Assistant point at a section ("/help/<slug>#<anchor>"): scroll there once loaded.
  useEffect(() => {
    if (state.status !== "ready" || typeof window === "undefined" || !window.location.hash) return;
    const target = document.getElementById(decodeURIComponent(window.location.hash.slice(1)));
    target?.scrollIntoView({ block: "start" });
  }, [state.status]);

  if (!article) {
    return (
      <div className="mx-auto max-w-3xl space-y-4">
        <PageHeader title="Guide not found" subtitle="This user guide article does not exist." />
        <Button asChild variant="outline" className="rounded-xl">
          <Link href="/help"><ArrowLeft className="mr-2 h-4 w-4" />Back to User Guide</Link>
        </Button>
      </div>
    );
  }

  return (
    <div className="mx-auto w-full min-w-0 max-w-4xl space-y-5">
      <PageHeader
        title={article.title}
        subtitle={article.summary}
        actions={
          <Button asChild variant="outline" className="rounded-xl">
            <Link href="/help"><ArrowLeft className="mr-2 h-4 w-4" />User Guide</Link>
          </Button>
        }
      />

      {article.access ? (
        <div role="note" className="flex items-start gap-2 rounded-xl border border-amber-400/30 bg-amber-400/10 p-3 text-sm text-amber-100">
          <Lock className="mt-0.5 h-4 w-4 shrink-0" />
          <span>{article.access}</span>
        </div>
      ) : null}

      <GlassCard hoverEffect={false} className="p-5 sm:p-7">
        {state.status === "loading" ? (
          <p className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />Loading guide…</p>
        ) : state.status === "error" ? (
          <div className="space-y-3 text-sm">
            <p className="flex items-center gap-2 text-rose-200"><AlertTriangle className="h-4 w-4" />This guide could not be loaded.</p>
            <Button variant="outline" size="sm" className="rounded-xl" onClick={() => setAttempt((value) => value + 1)}>
              <RefreshCw className="mr-2 h-4 w-4" />Retry
            </Button>
          </div>
        ) : (
          <GuideMarkdown source={state.source} />
        )}
      </GlassCard>

      <nav aria-label="More guides" className="grid gap-3 sm:grid-cols-2">
        {previous ? (
          <Link href={`/help/${previous.slug}`} className="rounded-xl border border-white/[0.08] bg-card/30 p-3 text-sm hover:border-brand-lavender/40">
            <span className="flex items-center gap-1 text-xs text-muted-foreground"><ArrowLeft className="h-3 w-3" />Previous</span>
            <span className="font-medium text-white">{previous.title}</span>
          </Link>
        ) : <span />}
        {next ? (
          <Link href={`/help/${next.slug}`} className="rounded-xl border border-white/[0.08] bg-card/30 p-3 text-right text-sm hover:border-brand-lavender/40">
            <span className="flex items-center justify-end gap-1 text-xs text-muted-foreground">Next<ArrowRight className="h-3 w-3" /></span>
            <span className="font-medium text-white">{next.title}</span>
          </Link>
        ) : null}
      </nav>

      <p className="flex flex-wrap items-center gap-1 text-xs text-muted-foreground">
        <Headset className="h-3.5 w-3.5" />Still stuck?
        <Link href="/support-tickets" className="text-purple-300 underline underline-offset-2">Ask the AI Assistant or open a ticket</Link>.
      </p>
    </div>
  );
}

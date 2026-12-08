"use client";

import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, BookX, ClipboardCheck, Loader2, MessageSquareWarning, Sparkles } from "lucide-react";
import { toast } from "sonner";

import { formatPct } from "@/components/admin/kb/kb-logic";
import { Badge, Denied, Empty, Panel, selectClass, Stat, Tabs, textareaClass } from "@/components/admin/kb/ui";
import { cx, errorMessage, formatDate } from "@/components/admin/support/shared";
import { Button } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/PageHeader";
import { aiQualityApi, FEEDBACK_OPTIONS, QualityMetrics, QualityQuery, ReviewItem } from "@/lib/api/admin-kb";
import { parseApiError } from "@/lib/api/error";

const KB_CATEGORIES = [
  ["getting_started", "Getting Started"], ["account_authentication", "Account & Authentication"], ["subscription_credits", "Subscription & Credits"],
  ["broker_integration", "Broker Integration"], ["strategy_builder", "Strategy Builder"], ["backtesting", "Backtesting"], ["funded_backtesting", "Funded Backtesting"],
  ["live_trading", "Live Trading"], ["alerts", "Alerts"], ["technical_troubleshooting", "Technical Troubleshooting"], ["common_errors", "Common Errors"],
] as const;

const ms = (v: number | null | undefined) => (v === null || v === undefined ? "—" : v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`);
const usd = (v: number) => `$${v.toFixed(v < 1 ? 4 : 2)}`;

export default function AIQualityPage() {
  const [tab, setTab] = useState<"overview" | "review">("overview");
  const [query, setQuery] = useState<QualityQuery>({ days: 30 });
  const [metrics, setMetrics] = useState<QualityMetrics | null>(null);
  const [denied, setDenied] = useState(false);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setMetrics(await aiQualityApi.metrics(query));
    } catch (err) {
      if (parseApiError(err)?.status === 403) setDenied(true);
      else toast.error(errorMessage(err, "Could not load AI quality metrics."));
    } finally {
      setLoading(false);
    }
  }, [query]);
  useEffect(() => { load(); }, [load]);

  if (denied) {
    return (
      <div className="space-y-5">
        <PageHeader title="AI Quality" subtitle="Copilot reliability, feedback and human review" />
        <Denied title="You do not have access to AI quality monitoring" />
      </div>
    );
  }
  const set = (patch: Partial<QualityQuery>) => setQuery((q) => ({ ...q, ...patch }));

  return (
    <div className="space-y-5">
      <PageHeader title="AI Quality" subtitle="Admin Copilot reliability, cost and human feedback. A successful AI response is not assumed to be correct: quality comes only from admin feedback." />
      <Tabs<"overview" | "review"> value={tab} onChange={setTab} items={[{ value: "overview", label: "Overview" }, { value: "review", label: "Review queue", count: metrics?.review_queue_open }]} />

      {tab === "review" ? (
        metrics && !metrics.permissions.review ? <Denied title="Reviewing needs the “AI quality review” permission" /> : <ReviewQueue onChanged={load} />
      ) : (
        <>
          <div className="flex flex-wrap items-end gap-2 rounded-2xl border border-white/10 bg-white/[0.03] p-3">
            <select aria-label="Period" value={query.days} onChange={(e) => set({ days: Number(e.target.value) })} className={cx(selectClass, "w-32")}>
              {[7, 30, 90].map((d) => <option key={d} value={d}>Last {d} days</option>)}
            </select>
            <select aria-label="Provider" value={query.provider || ""} onChange={(e) => set({ provider: e.target.value || undefined })} className={cx(selectClass, "w-36")}>
              <option value="">All providers</option><option value="openai">OpenAI</option><option value="anthropic">Anthropic</option><option value="cohere">Cohere</option>
            </select>
            <select aria-label="Model" value={query.model || ""} onChange={(e) => set({ model: e.target.value || undefined })} className={cx(selectClass, "w-44")}>
              <option value="">All models</option>
              {metrics?.by_model.filter((m) => m.model !== "none").map((m) => <option key={m.model} value={m.model}>{m.model}</option>)}
            </select>
            <select aria-label="Operation" value={query.operation || ""} onChange={(e) => set({ operation: e.target.value || undefined })} className={cx(selectClass, "w-44")}>
              <option value="">All operations</option>
              {["ticket_summary", "issue_analysis", "reply_generation", "next_steps", "ticket_classification", "sentiment_analysis", "translation"].map((o) => <option key={o} value={o}>{o.replace(/_/g, " ")}</option>)}
            </select>
            <select aria-label="Admin" value={query.admin_id || ""} onChange={(e) => set({ admin_id: e.target.value || undefined })} className={cx(selectClass, "w-40")}>
              <option value="">All admins</option>
              {metrics?.admins.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
            </select>
            <select aria-label="Outcome" value={query.outcome || ""} onChange={(e) => set({ outcome: (e.target.value || undefined) as QualityQuery["outcome"] })} className={cx(selectClass, "w-36")}>
              <option value="">Any outcome</option><option value="success">Succeeded</option><option value="failed">Failed</option>
            </select>
            {loading && <Loader2 className="mb-2.5 h-4 w-4 animate-spin text-purple-100/60" />}
          </div>
          {metrics && <Overview m={metrics} />}
        </>
      )}
    </div>
  );
}

function Overview({ m }: { m: QualityMetrics }) {
  const o = m.overall;
  return (
    <>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4 2xl:grid-cols-8">
        <Stat label="Requests" value={o.requests} hint={o.in_progress ? `${o.in_progress} in progress` : undefined} />
        <Stat label="Success rate" value={formatPct(o.success_rate_pct)} hint={`${o.success} ok · ${o.failed} failed · ${o.invalid_output} invalid`} tone={o.success_rate_pct !== null && o.success_rate_pct < 90 ? "warn" : undefined} />
        <Stat label="Fallback rate" value={formatPct(o.fallback_rate_pct)} />
        <Stat label="Latency" value={ms(o.avg_latency_ms)} hint={`p95 ${ms(o.p95_latency_ms)}`} />
        <Stat label="Tokens" value={o.total_tokens.toLocaleString()} />
        <Stat label="Estimated cost" value={usd(o.estimated_cost_usd)} hint="from configured model pricing" />
        <Stat label="Rated helpful" value={formatPct(m.feedback.helpful_pct, "No feedback")} hint={`${m.feedback.rated_requests} rated · ${formatPct(m.feedback.coverage_pct)} coverage`} />
        <Stat label="No documentation" value={formatPct(m.documentation.no_documentation_pct)} hint={`${m.documentation.no_documentation} requests`} tone={m.documentation.no_documentation ? "warn" : undefined} />
      </div>

      <div className="grid gap-5 xl:grid-cols-3">
        <Panel title="Reply drafts" icon={<ClipboardCheck className="h-4 w-4 text-purple-200" />} description="Reported by the admin's browser. Drafts are never sent automatically.">
          <dl className="grid grid-cols-2 gap-2 text-sm">
            <dt className="text-purple-100/60">Generated</dt><dd className="text-right tabular-nums text-white">{m.drafts.drafts_generated}</dd>
            <dt className="text-purple-100/60">Inserted into reply</dt><dd className="text-right tabular-nums text-white">{m.drafts.inserted} ({formatPct(m.drafts.acceptance_rate_pct)})</dd>
            <dt className="text-purple-100/60">Discarded</dt><dd className="text-right tabular-nums text-white">{m.drafts.discarded}</dd>
            <dt className="text-purple-100/60">No action reported</dt><dd className="text-right tabular-nums text-white">{m.drafts.no_action_reported}</dd>
            <dt className="text-purple-100/60">Sent after edits</dt><dd className="text-right tabular-nums text-white">{m.drafts.sent_edited} of {m.drafts.sent} ({formatPct(m.drafts.edit_rate_pct)})</dd>
          </dl>
        </Panel>
        <Panel title="Admin feedback" icon={<MessageSquareWarning className="h-4 w-4 text-purple-200" />} description={m.feedback.note}>
          <ul className="space-y-1 text-sm">
            {FEEDBACK_OPTIONS.map((f) => (
              <li key={f.value} className="flex justify-between"><span className="text-purple-100/70">{f.label}</span><span className="tabular-nums text-white">{m.feedback.counts[f.value] || 0}</span></li>
            ))}
          </ul>
        </Panel>
        <Panel title="Failures" icon={<AlertTriangle className="h-4 w-4 text-purple-200" />}>
          {m.errors.length === 0 ? <Empty>No failures.</Empty> : (
            <ul className="space-y-1 text-sm">
              {m.errors.map((e) => <li key={e.error_kind} className="flex justify-between"><span className="font-mono text-xs text-purple-100/70">{e.error_kind}</span><span className="tabular-nums text-white">{e.count}</span></li>)}
            </ul>
          )}
          {m.repeated_failures.length > 0 && (
            <>
              <p className="mt-3 text-xs font-semibold text-purple-100/70">Repeated failures (same ticket & action)</p>
              <ul className="mt-1 space-y-1 text-xs">
                {m.repeated_failures.map((r, i) => (
                  <li key={i} className="flex justify-between gap-2">
                    {r.ticket_id ? <a className="font-mono text-purple-300 hover:underline" href={`/admin/support-tickets?ticket=${r.ticket_id}`}>#{r.ticket_id.slice(0, 8)}</a> : <span>—</span>}
                    <span className="text-purple-100/60">{r.operation.replace(/_/g, " ")}</span>
                    <span className="tabular-nums text-rose-200">{r.failures}×</span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </Panel>
      </div>

      <div className="grid gap-5 xl:grid-cols-2">
        <BucketTable title="By operation" rows={m.by_operation.map((r) => ({ key: r.label, ...r }))} />
        <BucketTable title="By provider / model" rows={[...m.by_provider.map((r) => ({ key: r.provider, ...r })), ...m.by_model.map((r) => ({ key: `  ${r.model}`, ...r }))]} />
      </div>

      <Panel title="Questions without documentation" icon={<BookX className="h-4 w-4 text-purple-200" />} description="Copilot requests where no approved article matched. Use Knowledge Base → Knowledge gaps to turn recurring ones into articles.">
        {m.documentation.recent.length === 0 ? <Empty>None in this period.</Empty> : (
          <ul className="flex flex-wrap gap-1.5 text-xs">
            {m.documentation.recent.map((r) => (
              <li key={r.usage_id}>
                {r.ticket_id ? <a href={`/admin/support-tickets?ticket=${r.ticket_id}`} className="rounded bg-white/5 px-1.5 py-0.5 font-mono text-purple-200 hover:bg-white/10">#{r.ticket_id.slice(0, 8)} · {r.operation.replace(/_/g, " ")}</a> : <span>{r.operation}</span>}
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </>
  );
}

function BucketTable({ title, rows }: { title: string; rows: Array<{ key: string; requests: number; success_rate_pct: number | null; fallback_rate_pct: number | null; avg_latency_ms: number | null; total_tokens: number; estimated_cost_usd: number }> }) {
  return (
    <Panel title={title}>
      {rows.length === 0 ? <Empty>No requests.</Empty> : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="text-purple-100/55"><tr><th className="py-2 pr-3" /><th className="pr-3 text-right">Requests</th><th className="pr-3 text-right">Success</th><th className="pr-3 text-right">Fallback</th><th className="pr-3 text-right">Avg latency</th><th className="pr-3 text-right">Tokens</th><th className="text-right">Cost</th></tr></thead>
            <tbody className="divide-y divide-white/5 text-purple-50">
              {rows.map((r) => (
                <tr key={r.key}>
                  <td className="whitespace-pre py-2 pr-3">{r.key}</td>
                  <td className="pr-3 text-right tabular-nums">{r.requests}</td>
                  <td className="pr-3 text-right tabular-nums">{formatPct(r.success_rate_pct)}</td>
                  <td className="pr-3 text-right tabular-nums">{formatPct(r.fallback_rate_pct)}</td>
                  <td className="pr-3 text-right tabular-nums">{ms(r.avg_latency_ms)}</td>
                  <td className="pr-3 text-right tabular-nums">{r.total_tokens.toLocaleString()}</td>
                  <td className="text-right tabular-nums">{usd(r.estimated_cost_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}

function ReviewQueue({ onChanged }: { onChanged: () => void }) {
  const [status, setStatus] = useState<"open" | "reviewed" | "dismissed">("open");
  const [items, setItems] = useState<ReviewItem[] | null>(null);
  const load = useCallback(async () => {
    try {
      setItems((await aiQualityApi.review(status)).items);
    } catch (err) {
      toast.error(errorMessage(err, "Could not load the review queue."));
    }
  }, [status]);
  useEffect(() => { load(); }, [load]);

  return (
    <Panel
      title="Review queue"
      icon={<Sparkles className="h-4 w-4 text-purple-200" />}
      description="Copilot results rated negatively by admins. Reviewing never changes documentation or tickets; it can raise a knowledge-base task."
      actions={
        <select aria-label="Review status" value={status} onChange={(e) => setStatus(e.target.value as typeof status)} className={cx(selectClass, "h-9 w-auto")}>
          <option value="open">Open</option><option value="reviewed">Reviewed</option><option value="dismissed">Dismissed</option>
        </select>
      }
    >
      {!items ? <Loader2 className="h-4 w-4 animate-spin text-purple-100/60" /> : items.length === 0 ? <Empty>No {status} items.</Empty> : (
        <ul className="space-y-3">
          {items.map((item) => <ReviewCard key={item.id} item={item} onDone={() => { load(); onChanged(); }} />)}
        </ul>
      )}
    </Panel>
  );
}

function ReviewCard({ item, onDone }: { item: ReviewItem; onDone: () => void }) {
  const [note, setNote] = useState(item.review_note || "");
  const [task, setTask] = useState(false);
  const [category, setCategory] = useState("common_errors");
  const [busy, setBusy] = useState(false);
  const [showResponse, setShowResponse] = useState(false);

  const decide = async (next: "reviewed" | "dismissed") => {
    setBusy(true);
    try {
      const res = await aiQualityApi.decide(item.id, { status: next, note, create_kb_task: task, kb_task_category: task ? category : undefined });
      toast.success(res.kb_task_id && task ? "Reviewed; knowledge-base task created" : "Review saved");
      onDone();
    } catch (err) {
      toast.error(errorMessage(err, "Could not save the review."));
    } finally {
      setBusy(false);
    }
  };

  return (
    <li className="rounded-2xl border border-white/10 bg-white/[0.04] p-4" data-testid="review-item">
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <Badge>{item.reason.replace(/_/g, " ")}</Badge>
        <span className="font-medium text-white">{item.operation_label}</span>
        {item.ticket_id && <a href={`/admin/support-tickets?ticket=${item.ticket_id}`} className="font-mono text-purple-300 hover:underline">#{item.ticket_id.slice(0, 8)}</a>}
        <span className="text-purple-100/55">{item.provider || "—"} / {item.model || "—"}{item.fallback_used ? " (fallback)" : ""} · {item.admin_name || "—"} · {formatDate(item.requested_at)}</span>
        {item.failure_reason && <Badge className="border-rose-400/30 bg-rose-400/10 text-rose-200">{item.failure_reason}</Badge>}
      </div>
      {item.feedback.map((f, i) => (
        <p key={i} className="mt-2 text-sm text-purple-50">
          <span className="font-semibold">{FEEDBACK_OPTIONS.find((o) => o.value === f.rating)?.label || f.rating}</span>
          {f.comment && <> — “{f.comment}”</>}
          {f.article_refs.length > 0 && <span className="text-xs text-purple-100/55"> · refs: {f.article_refs.join(", ")}</span>}
        </p>
      ))}
      <div className="mt-2 text-xs text-purple-100/65">
        Documentation: {item.documentation_found === null ? "n/a" : item.documentation_found ? "found" : "none matched"}
        {item.retrieved_articles.length > 0 && (
          <ul className="mt-1 space-y-0.5">
            {item.retrieved_articles.map((a) => <li key={a.label}>[{a.label}] {a.title} <span className="text-purple-100/45">score {a.score ?? "—"}{a.cited ? " · cited" : ""}</span></li>)}
          </ul>
        )}
      </div>
      {item.response_retained ? (
        <div className="mt-2">
          <button type="button" className="text-xs text-purple-300 hover:underline" onClick={() => setShowResponse(!showResponse)}>{showResponse ? "Hide" : "Show"} generated response (redacted)</button>
          {showResponse && <pre className="mt-1 max-h-64 overflow-auto whitespace-pre-wrap rounded-xl bg-black/30 p-3 text-xs text-purple-50">{JSON.stringify(item.response, null, 2)}</pre>}
        </div>
      ) : (
        <p className="mt-2 text-xs text-purple-100/45">Generated response no longer retained (retention period passed).</p>
      )}
      {item.status === "open" ? (
        <div className="mt-3 space-y-2">
          <textarea value={note} onChange={(e) => setNote(e.target.value)} maxLength={1000} rows={2} placeholder="Review note (optional)" className={textareaClass} />
          <label className="flex flex-wrap items-center gap-2 text-xs text-purple-50">
            <input type="checkbox" checked={task} onChange={(e) => setTask(e.target.checked)} className="h-3.5 w-3.5 accent-purple-500" />
            Create a knowledge-base improvement task
            {task && (
              <select aria-label="Task category" value={category} onChange={(e) => setCategory(e.target.value)} className={cx(selectClass, "h-8 w-auto text-xs")}>
                {KB_CATEGORIES.map(([k, l]) => <option key={k} value={k}>{l}</option>)}
              </select>
            )}
          </label>
          <div className="flex gap-2">
            <Button size="sm" disabled={busy} onClick={() => decide("reviewed")}>Mark reviewed</Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => decide("dismissed")}>Dismiss</Button>
          </div>
        </div>
      ) : (
        <p className="mt-2 text-xs text-purple-100/55">{item.status} by {item.reviewer_name || "—"} {formatDate(item.reviewed_at)}{item.review_note ? ` — “${item.review_note}”` : ""}</p>
      )}
    </li>
  );
}

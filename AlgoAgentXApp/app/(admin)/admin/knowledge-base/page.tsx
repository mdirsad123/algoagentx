"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { BookOpen, FileUp, Lightbulb, Loader2, Plus, RefreshCcw, Search, ScrollText, X } from "lucide-react";
import { toast } from "sonner";

import { ArticleEditor } from "@/components/admin/kb/ArticleEditor";
import { formatBytes, STATUS_BADGE, validateUpload, VERIFICATION_BADGE } from "@/components/admin/kb/kb-logic";
import { Badge, Denied, Empty, inputClass, Panel, selectClass, Tabs } from "@/components/admin/kb/ui";
import { cx, errorMessage, formatDate } from "@/components/admin/support/shared";
import { Button } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/PageHeader";
import { AuditEntry, KBArticle, KBMeta, KnowledgeGap, knowledgeBaseApi, RetrievalPreview } from "@/lib/api/admin-kb";
import { parseApiError } from "@/lib/api/error";

type Tab = "articles" | "gaps" | "retrieval" | "audit";
const PAGE_SIZE = 25;

export default function KnowledgeBasePage() {
  const [meta, setMeta] = useState<KBMeta | null>(null);
  const [denied, setDenied] = useState(false);
  const [tab, setTab] = useState<Tab>("articles");

  useEffect(() => {
    knowledgeBaseApi
      .meta()
      .then(setMeta)
      .catch((err) => (parseApiError(err)?.status === 403 ? setDenied(true) : toast.error(errorMessage(err, "Could not load the knowledge base."))));
  }, []);

  if (denied) {
    return (
      <div className="space-y-5">
        <PageHeader title="Knowledge Base" subtitle="Support documentation used by the AI assistants" />
        <Denied title="You do not have access to the knowledge base" />
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <PageHeader title="Knowledge Base" subtitle="Approved support documentation. Only published articles are used by the AI assistants, always with source references." />
      {!meta ? (
        <div className="flex items-center gap-2 text-sm text-purple-100/60"><Loader2 className="h-4 w-4 animate-spin" /> Loading…</div>
      ) : (
        <>
          <Tabs<Tab> value={tab} onChange={setTab} items={[
            { value: "articles", label: "Articles" },
            { value: "gaps", label: "Knowledge gaps" },
            { value: "retrieval", label: "AI retrieval test" },
            { value: "audit", label: "Audit log" },
          ]} />
          {tab === "articles" && <ArticlesTab meta={meta} />}
          {tab === "gaps" && <GapsTab meta={meta} onOpenArticle={() => setTab("articles")} />}
          {tab === "retrieval" && <RetrievalTab />}
          {tab === "audit" && <AuditTab />}
        </>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ articles

function ArticlesTab({ meta }: { meta: KBMeta }) {
  const [filters, setFilters] = useState({ q: "", status: "", category: "", verification: "" });
  const [page, setPage] = useState(1);
  const [items, setItems] = useState<KBArticle[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState<KBArticle | null>(null);
  const [creating, setCreating] = useState(false);
  const [uploadCategory, setUploadCategory] = useState("common_errors");
  const [uploading, setUploading] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const perms = meta.permissions;

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await knowledgeBaseApi.list({ ...filters, page, page_size: PAGE_SIZE });
      setItems(data.items);
      setTotal(data.total);
    } catch (err) {
      toast.error(errorMessage(err, "Could not load articles."));
    } finally {
      setLoading(false);
    }
  }, [filters, page]);

  useEffect(() => {
    const t = setTimeout(load, filters.q ? 300 : 0);
    return () => clearTimeout(t);
  }, [load, filters.q]);

  const open = async (id: string) => {
    setCreating(false);
    try {
      setSelected(await knowledgeBaseApi.get(id));
    } catch (err) {
      toast.error(errorMessage(err, "Could not open the article."));
    }
  };

  const upload = async (file: File) => {
    const problem = validateUpload(file, meta.upload.max_bytes, meta.upload.types);
    if (problem) return toast.error(problem);
    setUploading(true);
    try {
      const article = await knowledgeBaseApi.upload(file, uploadCategory);
      toast.success("Imported as a draft. Review it before publishing.");
      setCreating(false);
      setSelected(article);
      load();
    } catch (err) {
      const parsed = parseApiError(err);
      toast.error(parsed?.message || "Upload failed.");
    } finally {
      setUploading(false);
      if (fileRef.current) fileRef.current.value = "";
    }
  };

  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const editorOpen = creating || selected;

  return (
    <div className={cx("grid gap-5", editorOpen && "2xl:grid-cols-[minmax(360px,440px)_1fr]")}>
      <Panel
        title={`Articles (${total})`}
        icon={<BookOpen className="h-4 w-4 text-purple-200" />}
        actions={
          perms.manage_knowledge && (
            <div className="flex flex-wrap gap-2">
              <Button size="sm" onClick={() => { setSelected(null); setCreating(true); }}><Plus className="mr-1 h-4 w-4" /> New</Button>
              <select aria-label="Upload category" value={uploadCategory} onChange={(e) => setUploadCategory(e.target.value)} className={cx(selectClass, "h-9 w-auto")}>
                {meta.categories.map((c) => <option key={c.key} value={c.key}>{c.label}</option>)}
              </select>
              <Button size="sm" variant="outline" disabled={uploading} onClick={() => fileRef.current?.click()}>
                {uploading ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <FileUp className="mr-1 h-4 w-4" />} Upload
              </Button>
              <input ref={fileRef} type="file" accept={meta.upload.types.join(",")} className="hidden" onChange={(e) => e.target.files?.[0] && upload(e.target.files[0])} />
            </div>
          )
        }
        description={perms.manage_knowledge ? `PDF, DOCX or TXT up to ${formatBytes(meta.upload.max_bytes)}. Uploads become drafts that must be reviewed before publishing.` : undefined}
      >
        <div className="mb-3 grid gap-2 sm:grid-cols-2">
          <label className="relative sm:col-span-2">
            <Search className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-purple-100/40" />
            <input value={filters.q} onChange={(e) => { setPage(1); setFilters({ ...filters, q: e.target.value }); }} placeholder="Search title and content" className={cx(inputClass, "pl-9")} />
          </label>
          <select aria-label="Status" value={filters.status} onChange={(e) => { setPage(1); setFilters({ ...filters, status: e.target.value }); }} className={selectClass}>
            <option value="">All statuses</option><option value="draft">Draft</option><option value="published">Published</option><option value="archived">Archived</option>
          </select>
          <select aria-label="Verification" value={filters.verification} onChange={(e) => { setPage(1); setFilters({ ...filters, verification: e.target.value }); }} className={selectClass}>
            <option value="">Any verification</option><option value="verified">Verified</option><option value="needs_review">Needs review</option><option value="unverified">Unverified</option>
          </select>
          <select aria-label="Category" value={filters.category} onChange={(e) => { setPage(1); setFilters({ ...filters, category: e.target.value }); }} className={cx(selectClass, "sm:col-span-2")}>
            <option value="">All categories</option>
            {meta.categories.map((c) => <option key={c.key} value={c.key}>{c.label} ({c.published} published)</option>)}
          </select>
        </div>
        {loading ? (
          <div className="flex items-center gap-2 p-4 text-sm text-purple-100/60"><Loader2 className="h-4 w-4 animate-spin" /> Loading…</div>
        ) : items.length === 0 ? (
          <Empty>No articles match. {perms.manage_knowledge && "Create the first one with “New”."}</Empty>
        ) : (
          <ul className="divide-y divide-white/5">
            {items.map((a) => (
              <li key={a.id}>
                <button type="button" onClick={() => open(a.id)} className={cx("w-full rounded-xl px-2 py-2.5 text-left transition hover:bg-white/[0.05]", selected?.id === a.id && "bg-white/[0.07]")}>
                  <p className="truncate text-sm font-medium text-white">{a.title}</p>
                  <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-purple-100/55">
                    <Badge className={STATUS_BADGE[a.status]}>{a.status}</Badge>
                    {a.verification_status !== "unverified" && <Badge className={VERIFICATION_BADGE[a.verification_status]}>{a.verification_status.replace("_", " ")}</Badge>}
                    {a.has_unpublished_changes && <Badge className="border-amber-400/30 bg-amber-400/10 text-amber-200">unpublished edits</Badge>}
                    <span>{a.category_label}</span>
                    <span>· {formatDate(a.updated_at)}</span>
                  </div>
                </button>
              </li>
            ))}
          </ul>
        )}
        {pages > 1 && (
          <div className="mt-3 flex items-center justify-between text-xs text-purple-100/60">
            <Button size="sm" variant="ghost" disabled={page <= 1} onClick={() => setPage(page - 1)}>Previous</Button>
            <span>Page {page} of {pages}</span>
            <Button size="sm" variant="ghost" disabled={page >= pages} onClick={() => setPage(page + 1)}>Next</Button>
          </div>
        )}
      </Panel>

      {editorOpen && (
        <Panel
          title={creating ? "New article" : selected?.title}
          actions={<button type="button" aria-label="Close editor" onClick={() => { setSelected(null); setCreating(false); }} className="rounded-lg p-1 text-purple-100/60 hover:bg-white/10 hover:text-white"><X className="h-4 w-4" /></button>}
        >
          <ArticleEditor
            article={creating ? null : selected}
            categories={meta.categories}
            permissions={perms}
            onClose={() => { setSelected(null); setCreating(false); }}
            onSaved={(a) => { setCreating(false); setSelected(a); load(); }}
          />
        </Panel>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ gaps

function GapsTab({ meta, onOpenArticle }: { meta: KBMeta; onOpenArticle: () => void }) {
  const [status, setStatus] = useState<"open" | "converted" | "dismissed">("open");
  const [items, setItems] = useState<KnowledgeGap[] | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setItems((await knowledgeBaseApi.gaps(status)).items);
    } catch (err) {
      toast.error(errorMessage(err, "Could not load suggestions."));
    }
  }, [status]);
  useEffect(() => { load(); }, [load]);

  const act = async (key: string, fn: () => Promise<unknown>, message: string) => {
    setBusy(key);
    try {
      await fn();
      toast.success(message);
      await load();
    } catch (err) {
      toast.error(errorMessage(err, "The action failed."));
    } finally {
      setBusy(null);
    }
  };

  return (
    <Panel
      title="Knowledge gaps"
      icon={<Lightbulb className="h-4 w-4 text-purple-200" />}
      description="Groups of open, reopened or undocumented support questions with no good article, and tasks raised from AI reviews. Detection is rule-based; converting creates a draft that still needs review and publishing."
      actions={
        <div className="flex gap-2">
          <select aria-label="Gap status" value={status} onChange={(e) => setStatus(e.target.value as typeof status)} className={cx(selectClass, "h-9 w-auto")}>
            <option value="open">Open</option><option value="converted">Converted</option><option value="dismissed">Dismissed</option>
          </select>
          {meta.permissions.manage_knowledge && (
            <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => act("refresh", () => knowledgeBaseApi.refreshGaps(60), "Suggestions refreshed")}>
              {busy === "refresh" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <RefreshCcw className="mr-1 h-4 w-4" />} Detect gaps
            </Button>
          )}
        </div>
      }
    >
      {!items ? (
        <Loader2 className="h-4 w-4 animate-spin text-purple-100/60" />
      ) : items.length === 0 ? (
        <Empty>No {status} suggestions.</Empty>
      ) : (
        <ul className="space-y-2">
          {items.map((g) => (
            <li key={g.id} className="rounded-2xl border border-white/10 bg-white/[0.04] p-3">
              <div className="flex flex-wrap items-center gap-2">
                <Badge className={g.kind === "missing" ? "border-rose-400/30 bg-rose-400/10 text-rose-200" : g.kind === "outdated" ? "border-amber-400/30 bg-amber-400/10 text-amber-200" : undefined}>{g.kind.replace("_", " ")}</Badge>
                <p className="text-sm font-medium text-white">{g.title}</p>
                <span className="text-xs text-purple-100/55">{g.ticket_count} ticket{g.ticket_count === 1 ? "" : "s"} · last seen {formatDate(g.last_seen_at)}</span>
              </div>
              <p className="mt-1 text-xs text-purple-100/65">{g.detail}</p>
              {g.ticket_refs.length > 0 && (
                <p className="mt-1.5 flex flex-wrap gap-1 text-[11px]">
                  {g.ticket_refs.slice(0, 8).map((id) => (
                    <a key={id} href={`/admin/support-tickets?ticket=${id}`} className="rounded bg-white/5 px-1.5 py-0.5 font-mono text-purple-200 hover:bg-white/10">#{id.slice(0, 8)}</a>
                  ))}
                  {g.ticket_refs.length > 8 && <span className="text-purple-100/50">+{g.ticket_refs.length - 8} more</span>}
                </p>
              )}
              {g.status === "open" && meta.permissions.manage_knowledge && (
                <div className="mt-2 flex gap-2">
                  <Button size="sm" disabled={busy !== null} onClick={() => act(g.id, () => knowledgeBaseApi.convertGap(g.id), g.kind === "outdated" ? "Article flagged for review" : "Draft article created")}>
                    {g.kind === "outdated" ? "Flag article for review" : "Create draft article"}
                  </Button>
                  <Button size="sm" variant="ghost" disabled={busy !== null} onClick={() => act(g.id, () => knowledgeBaseApi.dismissGap(g.id), "Dismissed")}>Dismiss</Button>
                </div>
              )}
              {g.draft_article_id && <button type="button" onClick={onOpenArticle} className="mt-2 text-xs text-purple-300 hover:underline">Open in Articles (drafts)</button>}
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}

// ------------------------------------------------------------------ retrieval test

function RetrievalTab() {
  const [q, setQ] = useState("");
  const [result, setResult] = useState<RetrievalPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    if (q.trim().length < 2) return;
    setBusy(true);
    try {
      setResult(await knowledgeBaseApi.retrievalPreview(q.trim()));
    } catch (err) {
      toast.error(errorMessage(err, "Search failed."));
    } finally {
      setBusy(false);
    }
  };
  return (
    <Panel title="AI retrieval test" icon={<Search className="h-4 w-4 text-purple-200" />} description="Shows which approved documents the AI would receive for a question. No AI request is made.">
      <form onSubmit={(e) => { e.preventDefault(); run(); }} className="flex gap-2">
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="e.g. my MT5 bridge keeps disconnecting" className={inputClass} />
        <Button type="submit" disabled={busy}>{busy ? <Loader2 className="h-4 w-4 animate-spin" /> : "Test"}</Button>
      </form>
      {result && (
        <div className="mt-4 space-y-2">
          {!result.documentation_found && <p className="rounded-xl border border-amber-400/30 bg-amber-400/10 px-3 py-2 text-xs text-amber-100">No approved documentation is relevant enough. The AI will say so instead of guessing.</p>}
          {result.results.map((r) => (
            <div key={r.id} className={cx("rounded-xl border p-3", r.used ? "border-emerald-400/25 bg-emerald-400/5" : "border-white/10 bg-white/[0.03] opacity-70")}>
              <p className="text-sm font-medium text-white">{r.title}</p>
              <p className="text-[11px] text-purple-100/55">{r.source} · score {r.score} · {r.used ? "would be used" : "below threshold"}</p>
              <p className="mt-1 line-clamp-3 text-xs text-purple-100/70">{r.excerpt}</p>
            </div>
          ))}
        </div>
      )}
    </Panel>
  );
}

// ------------------------------------------------------------------ audit

function AuditTab() {
  const [items, setItems] = useState<AuditEntry[] | null>(null);
  useEffect(() => {
    knowledgeBaseApi.audit({}).then((d) => setItems(d.items)).catch((err) => toast.error(errorMessage(err, "Could not load the audit log.")));
  }, []);
  return (
    <Panel title="Audit log" icon={<ScrollText className="h-4 w-4 text-purple-200" />} description="Append-only, hash-chained record of knowledge-base and AI-settings decisions.">
      {!items ? (
        <Loader2 className="h-4 w-4 animate-spin text-purple-100/60" />
      ) : items.length === 0 ? (
        <Empty>No entries yet.</Empty>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="text-purple-100/55"><tr><th className="py-2 pr-3">When</th><th className="pr-3">Who</th><th className="pr-3">Action</th><th className="pr-3">Entity</th><th>Details</th></tr></thead>
            <tbody className="divide-y divide-white/5 text-purple-50">
              {items.map((e) => (
                <tr key={e.id}>
                  <td className="whitespace-nowrap py-2 pr-3">{formatDate(e.created_at)}</td>
                  <td className="pr-3">{e.actor_name || "System"}</td>
                  <td className="pr-3 font-mono">{e.action}</td>
                  <td className="pr-3 font-mono text-purple-100/60">{e.entity_type}{e.entity_id ? `:${e.entity_id.slice(0, 8)}` : ""}</td>
                  <td className="max-w-[360px] truncate font-mono text-purple-100/60">{JSON.stringify(e.details)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}

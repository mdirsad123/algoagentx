"use client";

import { useEffect, useMemo, useState } from "react";
import { Archive, CheckCircle2, Eye, History, Loader2, PencilLine, RotateCcw, Save, Send, ShieldAlert, Undo2 } from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { cx, errorMessage, formatDate } from "@/components/admin/support/shared";
import { ArticleInput, KBArticle, KBCategory, KBPermissions, KBVersion, knowledgeBaseApi } from "@/lib/api/admin-kb";
import { parseApiError } from "@/lib/api/error";

import { aiVisibility, articleActions, parseTags, STATUS_BADGE, VERIFICATION_BADGE } from "./kb-logic";
import { SafeMarkdown } from "./SafeMarkdown";
import { Badge, inputClass, selectClass, textareaClass } from "./ui";

interface Props {
  article: KBArticle | null; // null = new article
  categories: KBCategory[];
  permissions: KBPermissions;
  onSaved: (article: KBArticle) => void;
  onClose: () => void;
}

const empty = (category: string): ArticleInput & { tagsText: string } => ({ title: "", summary: "", body: "", category, tags: [], change_note: "", tagsText: "" });

export function ArticleEditor({ article, categories, permissions, onSaved, onClose }: Props) {
  const [form, setForm] = useState(() =>
    article ? { title: article.title, summary: article.summary, body: article.body || "", category: article.category, tags: article.tags, change_note: "", tagsText: article.tags.join(", ") } : empty(categories[0]?.key || "getting_started"),
  );
  const [mode, setMode] = useState<"edit" | "preview" | "split">("split");
  const [busy, setBusy] = useState<string | null>(null);
  const [versions, setVersions] = useState<KBVersion[] | null>(null);
  const [viewing, setViewing] = useState<KBVersion | null>(null);
  const [markVerified, setMarkVerified] = useState(false);

  useEffect(() => {
    setVersions(null);
    setViewing(null);
    setMarkVerified(false);
    if (article) setForm({ title: article.title, summary: article.summary, body: article.body || "", category: article.category, tags: article.tags, change_note: "", tagsText: article.tags.join(", ") });
  }, [article?.id, article?.current_version]); // eslint-disable-line react-hooks/exhaustive-deps

  const actions = article ? articleActions(article, permissions) : null;
  const canEdit = article ? Boolean(actions?.edit) : permissions.manage_knowledge;
  const dirty = useMemo(() => {
    if (!article) return Boolean(form.title || form.body);
    return form.title !== article.title || form.summary !== article.summary || form.body !== (article.body || "") || form.category !== article.category || parseTags(form.tagsText).join(",") !== article.tags.join(",");
  }, [form, article]);

  const run = async (key: string, fn: () => Promise<KBArticle>, message: string) => {
    setBusy(key);
    try {
      const saved = await fn();
      toast.success(message);
      onSaved(saved);
    } catch (err) {
      const parsed = parseApiError(err);
      if (parsed?.code === "ADMIN_REAUTH_REQUIRED") toast.error("Please sign in again (password + OTP) to publish or archive.");
      else toast.error(errorMessage(err, "The action failed."));
    } finally {
      setBusy(null);
    }
  };

  const save = () => {
    const input: ArticleInput = { title: form.title.trim(), summary: form.summary.trim(), body: form.body, category: form.category, tags: parseTags(form.tagsText), change_note: form.change_note?.trim() };
    if (input.title.length < 3) return toast.error("Give the article a title (at least 3 characters).");
    return run("save", () => (article ? knowledgeBaseApi.update(article.id, { ...input, base_version: article.current_version }) : knowledgeBaseApi.create(input)), article ? "Saved as a new version" : "Draft created");
  };

  const loadVersions = async () => {
    if (!article) return;
    try {
      setVersions((await knowledgeBaseApi.versions(article.id)).items);
    } catch (err) {
      toast.error(errorMessage(err, "Could not load versions."));
    }
  };

  return (
    <div className="space-y-4" data-testid="kb-editor">
      <div className="flex flex-wrap items-center gap-2">
        {article ? (
          <>
            <Badge className={STATUS_BADGE[article.status]}>{article.status}</Badge>
            <Badge className={VERIFICATION_BADGE[article.verification_status]}>{article.verification_status.replace("_", " ")}</Badge>
            <span className="text-xs text-purple-100/55">v{article.current_version}{article.published_version ? ` · published v${article.published_version}` : ""}</span>
            {article.source_type === "upload" && <Badge>Uploaded: {String(article.source_meta?.filename || "file")}</Badge>}
          </>
        ) : (
          <Badge>New draft</Badge>
        )}
        <div className="ml-auto flex gap-1">
          {(["edit", "split", "preview"] as const).map((m) => (
            <button key={m} type="button" onClick={() => setMode(m)} className={cx("rounded-lg px-2.5 py-1 text-xs capitalize", mode === m ? "bg-white/15 text-white" : "text-purple-100/60 hover:text-white")}>
              {m === "edit" ? <PencilLine className="mr-1 inline h-3 w-3" /> : m === "preview" ? <Eye className="mr-1 inline h-3 w-3" /> : null}
              {m}
            </button>
          ))}
        </div>
      </div>

      {article && <p className="rounded-xl border border-white/10 bg-white/[0.04] px-3 py-2 text-xs text-purple-100/70">{aiVisibility(article)}</p>}
      {article?.sensitive_content && article.sensitive_content.length > 0 && (
        <p className="flex items-center gap-2 rounded-xl border border-amber-400/30 bg-amber-400/10 px-3 py-2 text-xs text-amber-100">
          <ShieldAlert className="h-4 w-4" /> The imported text contains what looks like credentials ({article.sensitive_content.join(", ")}). Remove them; publishing is blocked until you do.
        </p>
      )}

      <div className="grid gap-3 md:grid-cols-2">
        <label className="block md:col-span-2">
          <span className="mb-1 block text-xs font-medium text-purple-100/70">Title</span>
          <input value={form.title} maxLength={200} disabled={!canEdit} onChange={(e) => setForm({ ...form, title: e.target.value })} className={inputClass} />
        </label>
        <label className="block">
          <span className="mb-1 block text-xs font-medium text-purple-100/70">Category</span>
          <select value={form.category} disabled={!canEdit} onChange={(e) => setForm({ ...form, category: e.target.value })} className={selectClass}>
            {categories.map((c) => <option key={c.key} value={c.key}>{c.label}</option>)}
          </select>
        </label>
        <label className="block">
          <span className="mb-1 block text-xs font-medium text-purple-100/70">Tags (comma separated)</span>
          <input value={form.tagsText} disabled={!canEdit} onChange={(e) => setForm({ ...form, tagsText: e.target.value })} className={inputClass} placeholder="mt5, bridge" />
        </label>
        <label className="block md:col-span-2">
          <span className="mb-1 block text-xs font-medium text-purple-100/70">Summary</span>
          <input value={form.summary} maxLength={500} disabled={!canEdit} onChange={(e) => setForm({ ...form, summary: e.target.value })} className={inputClass} />
        </label>
      </div>

      <div className={cx("grid gap-3", mode === "split" && "xl:grid-cols-2")}>
        {mode !== "preview" && (
          <label className="block">
            <span className="mb-1 block text-xs font-medium text-purple-100/70">Body (Markdown: ## headings, lists, **bold**, `code`, [links](/relative))</span>
            <textarea value={form.body} disabled={!canEdit} onChange={(e) => setForm({ ...form, body: e.target.value })} rows={18} className={cx(textareaClass, "font-mono text-xs")} />
          </label>
        )}
        {mode !== "edit" && (
          <div className="min-h-[200px] rounded-xl border border-white/10 bg-black/20 p-4">
            <p className="mb-2 text-[11px] uppercase tracking-wide text-purple-100/45">Preview</p>
            <h1 className="text-xl font-semibold text-white">{form.title || "Untitled"}</h1>
            {form.summary && <p className="mt-1 text-sm text-purple-100/70">{form.summary}</p>}
            <div className="mt-3"><SafeMarkdown source={form.body} /></div>
          </div>
        )}
      </div>

      {canEdit && (
        <div className="flex flex-wrap items-end gap-2">
          <label className="block min-w-[220px] flex-1">
            <span className="mb-1 block text-xs font-medium text-purple-100/70">Change note (optional)</span>
            <input value={form.change_note || ""} maxLength={300} onChange={(e) => setForm({ ...form, change_note: e.target.value })} className={inputClass} />
          </label>
          <Button onClick={save} disabled={busy !== null || !dirty}>
            {busy === "save" ? <Loader2 className="mr-1.5 h-4 w-4 animate-spin" /> : <Save className="mr-1.5 h-4 w-4" />}
            {article ? "Save new version" : "Create draft"}
          </Button>
          <Button variant="ghost" onClick={onClose}>Close</Button>
        </div>
      )}

      {article && actions && (
        <div className="space-y-3 rounded-2xl border border-white/10 bg-white/[0.03] p-3">
          <p className="text-xs font-semibold text-purple-100/70">Publishing {dirty && <span className="font-normal text-amber-200">· save your changes first</span>}</p>
          {actions.publish && actions.publishNeedsVerification && (
            <label className="flex items-center gap-2 text-xs text-purple-50">
              <input type="checkbox" checked={markVerified} onChange={(e) => setMarkVerified(e.target.checked)} className="h-3.5 w-3.5 accent-purple-500" />
              I reviewed this uploaded document and confirm it is accurate (marks it verified)
            </label>
          )}
          <div className="flex flex-wrap gap-2">
            {actions.publish && (
              <Button size="sm" disabled={busy !== null || dirty || (actions.publishNeedsVerification && !markVerified)}
                onClick={() => run("publish", () => knowledgeBaseApi.publish(article.id, { version: article.current_version, mark_verified: markVerified }), `Version ${article.current_version} published`)}>
                <Send className="mr-1.5 h-4 w-4" /> Publish v{article.current_version}
              </Button>
            )}
            {actions.unpublish && (
              <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => run("unpublish", () => knowledgeBaseApi.unpublish(article.id), "Unpublished")}>
                <Undo2 className="mr-1.5 h-4 w-4" /> Unpublish
              </Button>
            )}
            {actions.verify && !actions.publishNeedsVerification && (
              <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => run("verify", () => knowledgeBaseApi.setVerification(article.id, "verified"), "Marked verified")}>
                <CheckCircle2 className="mr-1.5 h-4 w-4" /> Mark verified
              </Button>
            )}
            {actions.flagReview && (
              <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => run("review", () => knowledgeBaseApi.setVerification(article.id, "needs_review"), "Flagged for review")}>
                <ShieldAlert className="mr-1.5 h-4 w-4" /> Needs review
              </Button>
            )}
            {actions.archive && (
              <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => window.confirm("Archive this article? It stops being used by AI.") && run("archive", () => knowledgeBaseApi.archive(article.id), "Archived")}>
                <Archive className="mr-1.5 h-4 w-4" /> Archive
              </Button>
            )}
            {actions.restore && (
              <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => run("restore", () => knowledgeBaseApi.restore(article.id), "Restored as draft")}>
                <RotateCcw className="mr-1.5 h-4 w-4" /> Restore
              </Button>
            )}
            <Button size="sm" variant="ghost" onClick={loadVersions}><History className="mr-1.5 h-4 w-4" /> History</Button>
          </div>
          {!permissions.publish_knowledge && <p className="text-xs text-purple-100/50">Publishing needs the “Knowledge base: publish” permission.</p>}
        </div>
      )}

      {versions && (
        <div className="rounded-2xl border border-white/10 bg-white/[0.03] p-3" data-testid="kb-versions">
          <p className="mb-2 text-xs font-semibold text-purple-100/70">Version history</p>
          <ul className="space-y-1">
            {versions.map((v) => (
              <li key={v.version} className="flex flex-wrap items-center gap-2 text-xs text-purple-50">
                <span className="font-semibold">v{v.version}</span>
                {article?.published_version === v.version && <Badge className={STATUS_BADGE.published}>published</Badge>}
                <span className="text-purple-100/55">{formatDate(v.created_at)} · {v.created_by_name || "—"}</span>
                {v.change_note && <span className="truncate text-purple-100/70">“{v.change_note}”</span>}
                <span className="ml-auto flex gap-1">
                  <button type="button" className="text-purple-300 hover:underline" onClick={async () => setViewing(await knowledgeBaseApi.version(article!.id, v.version))}>View</button>
                  {actions?.edit && v.version !== article?.current_version && (
                    <button type="button" className="text-purple-300 hover:underline" onClick={() => run("restore-v", () => knowledgeBaseApi.restoreVersion(article!.id, v.version), `Version ${v.version} restored as a new version`)}>Restore</button>
                  )}
                </span>
              </li>
            ))}
          </ul>
          {viewing && (
            <div className="mt-3 rounded-xl border border-white/10 bg-black/20 p-3">
              <p className="mb-1 text-[11px] uppercase tracking-wide text-purple-100/45">Version {viewing.version}</p>
              <h3 className="font-semibold text-white">{viewing.title}</h3>
              <SafeMarkdown source={viewing.body || ""} />
            </div>
          )}
        </div>
      )}
    </div>
  );
}

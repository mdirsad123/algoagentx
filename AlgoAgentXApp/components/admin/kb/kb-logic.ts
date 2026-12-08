import type { KBArticle, KBPermissions } from "@/lib/api/admin-kb";

/** Pure helpers for the AS-4 admin pages (unit-tested without a DOM). */

/**
 * Query params for the article list. "All statuses" / "Any verification" / "All categories" are
 * empty strings in the UI; they must be omitted, because the API validates status and verification
 * against their enums and rejects "" (axios would otherwise send `status=`).
 */
export function articleListParams<T extends Record<string, string | number | null | undefined>>(params: T): Partial<T> {
  const out: Partial<T> = {};
  for (const [key, value] of Object.entries(params) as Array<[keyof T, T[keyof T]]>) {
    if (value === null || value === undefined) continue;
    if (typeof value === "string" && value.trim() === "") continue;
    out[key] = value;
  }
  return out;
}

export const STATUS_BADGE: Record<string, string> = {
  draft: "border-slate-400/30 bg-slate-400/10 text-slate-200",
  published: "border-emerald-400/30 bg-emerald-400/10 text-emerald-200",
  archived: "border-white/10 bg-white/5 text-purple-100/50",
};

export const VERIFICATION_BADGE: Record<string, string> = {
  verified: "border-emerald-400/30 bg-emerald-400/10 text-emerald-200",
  needs_review: "border-amber-400/30 bg-amber-400/10 text-amber-200",
  unverified: "border-white/10 bg-white/5 text-purple-100/60",
};

export function parseTags(value: string): string[] {
  const out: string[] = [];
  for (const raw of value.split(",")) {
    const tag = raw.trim().toLowerCase();
    if (tag && !out.includes(tag)) out.push(tag);
  }
  return out.slice(0, 15);
}

export interface ArticleActions {
  edit: boolean;
  publish: boolean;
  unpublish: boolean;
  archive: boolean;
  restore: boolean;
  verify: boolean;
  flagReview: boolean;
  /** Uploaded documents must be verified before (or while) publishing. */
  publishNeedsVerification: boolean;
}

export function articleActions(article: Pick<KBArticle, "status" | "verification_status" | "source_type" | "has_unpublished_changes" | "published_version" | "current_version">, perms: Pick<KBPermissions, "manage_knowledge" | "publish_knowledge">): ArticleActions {
  const archived = article.status === "archived";
  const publishable = !archived && (article.status !== "published" || article.published_version !== article.current_version);
  return {
    edit: perms.manage_knowledge && !archived,
    publish: perms.publish_knowledge && publishable,
    unpublish: perms.publish_knowledge && article.status === "published",
    archive: perms.publish_knowledge && !archived,
    restore: perms.manage_knowledge && archived,
    verify: perms.publish_knowledge && article.verification_status !== "verified" && !archived,
    flagReview: (perms.manage_knowledge || perms.publish_knowledge) && article.verification_status !== "needs_review" && !archived,
    publishNeedsVerification: article.source_type === "upload" && article.verification_status !== "verified",
  };
}

export function aiVisibility(article: Pick<KBArticle, "status" | "published_version" | "current_version">): string {
  if (article.status === "archived") return "Archived: not used by AI.";
  if (article.status !== "published" || !article.published_version) return "Draft: not used by AI until published.";
  if (article.published_version !== article.current_version)
    return `AI uses published version ${article.published_version}. Your newer edits (version ${article.current_version}) are not used until published.`;
  return `AI uses this article (version ${article.published_version}).`;
}

export function formatMinutes(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  if (value < 60) return `${Math.round(value)} min`;
  if (value < 60 * 48) return `${(value / 60).toFixed(1)} h`;
  return `${(value / 1440).toFixed(1)} d`;
}

export function formatPct(value: number | null | undefined, empty = "—"): string {
  return value === null || value === undefined ? empty : `${value}%`;
}

export function formatBytes(value: number): string {
  if (value >= 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(value % (1024 * 1024) ? 1 : 0)} MB`;
  return `${Math.round(value / 1024)} KB`;
}

export function validateUpload(file: { name: string; size: number }, maxBytes: number, types: string[]): string | null {
  const ext = file.name.includes(".") ? "." + file.name.split(".").pop()!.toLowerCase() : "";
  if (!types.includes(ext)) return `Only ${types.join(", ")} files can be uploaded.`;
  if (file.size === 0) return "The file is empty.";
  if (file.size > maxBytes) return `The file is larger than ${formatBytes(maxBytes)}.`;
  return null;
}

/** Copilot draft outcome: was the inserted draft changed before sending? Whitespace-only changes do not count. */
export function draftWasEdited(inserted: string, sent: string): boolean {
  const norm = (v: string) => v.replace(/\s+/g, " ").trim();
  return norm(inserted) !== norm(sent);
}

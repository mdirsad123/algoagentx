import axiosInstance from "../axios";
import { articleListParams } from "@/components/admin/kb/kb-logic";

/**
 * AS-4 admin APIs: knowledge base, support analytics and AI quality. Every call is authorised on
 * the server; the UI only hides what the server would refuse anyway.
 */

const unwrap = <T>(payload: any): T => (payload?.success ? payload.data : payload);
const KB = "/api/v1/admin/knowledge-base";
const AN = "/api/v1/admin/support-analytics";
const Q = "/api/v1/admin/ai-quality";

// ------------------------------------------------------------------ knowledge base

export type ArticleStatus = "draft" | "published" | "archived";
export type VerificationStatus = "unverified" | "verified" | "needs_review";

export interface KBCategory {
  key: string;
  label: string;
  published: number;
  draft: number;
  archived: number;
}

export interface KBPermissions {
  use_copilot: boolean;
  configure: boolean;
  view_usage: boolean;
  manage_knowledge: boolean;
  publish_knowledge: boolean;
  view_analytics: boolean;
  view_performance: boolean;
  review_ai_quality: boolean;
}

export interface KBMeta {
  categories: KBCategory[];
  permissions: KBPermissions;
  upload: { max_bytes: number; types: string[] };
  ai_policy: string;
}

export interface KBArticle {
  id: string;
  slug: string;
  kb_id: string;
  title: string;
  summary: string;
  body?: string;
  category: string;
  category_label: string;
  tags: string[];
  status: ArticleStatus;
  verification_status: VerificationStatus;
  owner_id: string | null;
  owner_name: string | null;
  current_version: number;
  published_version: number | null;
  has_unpublished_changes: boolean;
  used_by_ai: boolean;
  source_type: "manual" | "upload" | "gap_suggestion";
  source_meta: Record<string, any> | null;
  created_at: string | null;
  updated_at: string | null;
  published_at: string | null;
  archived_at: string | null;
  verified_at: string | null;
  updated_by_name: string | null;
  published?: KBVersion;
  sensitive_content?: string[];
}

export interface KBVersion {
  version: number;
  title: string;
  summary: string;
  category: string;
  tags: string[];
  change_note: string;
  created_by_name: string | null;
  created_at: string | null;
  body?: string;
}

export interface ArticleInput {
  title: string;
  summary: string;
  body: string;
  category: string;
  tags: string[];
  change_note?: string;
}

export interface Paged<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
}

export interface RetrievalPreview {
  query: string;
  min_score: number;
  documentation_found: boolean;
  results: Array<{ id: string; title: string; source: string; score: number; used: boolean; excerpt: string }>;
}

export interface KnowledgeGap {
  id: string;
  kind: "missing" | "outdated" | "review_task";
  source: "detected" | "ai_review";
  category: string | null;
  category_label: string | null;
  title: string;
  keywords: string[];
  ticket_count: number;
  ticket_refs: string[];
  article_id: string | null;
  detail: string;
  status: "open" | "converted" | "dismissed";
  draft_article_id: string | null;
  first_seen_at: string | null;
  last_seen_at: string | null;
}

export interface AuditEntry {
  id: number;
  actor_id: string | null;
  actor_name: string | null;
  action: string;
  entity_type: string;
  entity_id: string | null;
  details: Record<string, any>;
  created_at: string | null;
  entry_hash: string;
}

export const knowledgeBaseApi = {
  meta: async (): Promise<KBMeta> => unwrap((await axiosInstance.get(`${KB}/meta`)).data),
  list: async (params: { q?: string; status?: string; category?: string; verification?: string; page?: number; page_size?: number }): Promise<Paged<KBArticle>> =>
    unwrap((await axiosInstance.get(`${KB}/articles`, { params: articleListParams(params) })).data),
  get: async (id: string): Promise<KBArticle> => unwrap((await axiosInstance.get(`${KB}/articles/${id}`)).data),
  create: async (input: ArticleInput): Promise<KBArticle> => unwrap((await axiosInstance.post(`${KB}/articles`, input)).data),
  update: async (id: string, input: ArticleInput & { base_version: number }): Promise<KBArticle> =>
    unwrap((await axiosInstance.put(`${KB}/articles/${id}`, input)).data),
  versions: async (id: string): Promise<{ current_version: number; published_version: number | null; items: KBVersion[] }> =>
    unwrap((await axiosInstance.get(`${KB}/articles/${id}/versions`)).data),
  version: async (id: string, version: number): Promise<KBVersion> => unwrap((await axiosInstance.get(`${KB}/articles/${id}/versions/${version}`)).data),
  restoreVersion: async (id: string, version: number): Promise<KBArticle> =>
    unwrap((await axiosInstance.post(`${KB}/articles/${id}/versions/${version}/restore`)).data),
  publish: async (id: string, body: { version?: number; mark_verified?: boolean } = {}): Promise<KBArticle> =>
    unwrap((await axiosInstance.post(`${KB}/articles/${id}/publish`, body)).data),
  unpublish: async (id: string): Promise<KBArticle> => unwrap((await axiosInstance.post(`${KB}/articles/${id}/unpublish`)).data),
  archive: async (id: string): Promise<KBArticle> => unwrap((await axiosInstance.post(`${KB}/articles/${id}/archive`)).data),
  restore: async (id: string): Promise<KBArticle> => unwrap((await axiosInstance.post(`${KB}/articles/${id}/restore`)).data),
  setVerification: async (id: string, status: VerificationStatus): Promise<KBArticle> =>
    unwrap((await axiosInstance.post(`${KB}/articles/${id}/verification`, { status })).data),
  upload: async (file: File, category: string): Promise<KBArticle> => {
    const form = new FormData();
    form.append("file", file);
    form.append("category", category);
    return unwrap((await axiosInstance.post(`${KB}/uploads`, form, { headers: { "Content-Type": "multipart/form-data" }, timeout: 120_000 })).data);
  },
  retrievalPreview: async (q: string): Promise<RetrievalPreview> => unwrap((await axiosInstance.get(`${KB}/retrieval-preview`, { params: { q } })).data),
  gaps: async (status = "open", page = 1): Promise<Paged<KnowledgeGap>> => unwrap((await axiosInstance.get(`${KB}/gaps`, { params: { status, page } })).data),
  refreshGaps: async (days = 60): Promise<{ tickets_considered: number; created: number; updated: number }> =>
    unwrap((await axiosInstance.post(`${KB}/gaps/refresh`, null, { params: { days } })).data),
  convertGap: async (id: string): Promise<{ article_id: string; created: boolean }> => unwrap((await axiosInstance.post(`${KB}/gaps/${id}/convert`)).data),
  dismissGap: async (id: string): Promise<KnowledgeGap> => unwrap((await axiosInstance.post(`${KB}/gaps/${id}/dismiss`)).data),
  audit: async (params: { entity_type?: string; entity_id?: string; page?: number }): Promise<Paged<AuditEntry>> =>
    unwrap((await axiosInstance.get(`${KB}/audit`, { params })).data),
};

// ------------------------------------------------------------------ support analytics

export interface AnalyticsQuery {
  days?: number;
  from?: string;
  to?: string;
  tz?: string;
  category?: string;
  priority?: string;
  status?: string;
  assigned_admin_id?: string;
}

export interface SLAStats {
  met: number;
  breached: number;
  pending: number;
  compliance_pct: number | null;
}

export interface CohortStats {
  created: number;
  resolved: number;
  resolution_rate_pct: number | null;
  avg_first_response_minutes: number | null;
  median_first_response_minutes: number | null;
  awaiting_first_response: number;
  avg_resolution_minutes: number | null;
  median_resolution_minutes: number | null;
  resolution_time_unknown: number;
  reopened_tickets: number;
  sla: { first_response: SLAStats; resolution: SLAStats } | null;
}

export interface BreakdownRow {
  category?: string;
  priority?: string;
  created: number;
  resolved: number;
  open: number;
  resolution_rate_pct: number | null;
  avg_first_response_minutes: number | null;
  avg_resolution_minutes: number | null;
  reopened_tickets: number;
  sla_first_response_pct: number | null;
}

export interface SupportAnalytics {
  period: { start: string; end: string; timezone: string; label: string };
  snapshot: {
    total: number;
    open: number;
    backlog: number;
    waiting_admin: number;
    waiting_user: number;
    unassigned: number;
    urgent: number;
    resolved_or_closed: number;
    overdue: number | null;
  };
  cohort: CohortStats;
  activity: { resolved_in_period: number; reopened_in_period: number; avg_resolution_minutes_of_resolved: number | null };
  by_category: BreakdownRow[];
  by_priority: BreakdownRow[];
  daily: Array<{ date: string; created: number; resolved: number; reopened: number; avg_first_response_minutes: number | null }>;
  sla_configured: boolean;
  sla_policy: SLAPolicy;
  csat: { available: boolean; reason: string };
  permissions: { view_performance: boolean; configure_sla: boolean };
  generated_at: string;
}

export interface AdminPerformanceRow {
  admin_id: string;
  name: string;
  assigned: number;
  resolved: number;
  resolution_rate_pct: number | null;
  avg_first_response_minutes: number | null;
  avg_resolution_minutes: number | null;
  reopened_tickets: number;
  outstanding: number;
  urgent_or_high_share_pct: number | null;
  sla_first_response_pct: number | null;
  sla_resolution_pct: number | null;
}

export interface AdminPerformance {
  admins: AdminPerformanceRow[];
  sla_configured: boolean;
  note: string;
}

export interface SLAPolicy {
  enabled: boolean;
  targets: Record<string, { first_response_minutes: number; resolution_minutes: number }>;
}

const clean = (q: AnalyticsQuery) => Object.fromEntries(Object.entries(q).filter(([, v]) => v !== undefined && v !== ""));

export const supportAnalyticsApi = {
  get: async (q: AnalyticsQuery): Promise<SupportAnalytics> => unwrap((await axiosInstance.get(AN, { params: clean(q) })).data),
  performance: async (q: AnalyticsQuery): Promise<AdminPerformance> => unwrap((await axiosInstance.get(`${AN}/performance`, { params: clean(q) })).data),
  exportCsv: async (q: AnalyticsQuery): Promise<Blob> => (await axiosInstance.get(`${AN}/export.csv`, { params: clean(q), responseType: "blob" })).data,
  getSla: async (): Promise<{ policy: SLAPolicy; can_edit: boolean }> => unwrap((await axiosInstance.get(`${AN}/sla`)).data),
  saveSla: async (policy: SLAPolicy): Promise<{ policy: SLAPolicy }> => unwrap((await axiosInstance.put(`${AN}/sla`, policy)).data),
};

// ------------------------------------------------------------------ AI quality

export type FeedbackRating = "helpful" | "partially_helpful" | "not_helpful" | "incorrect_information" | "missing_documentation" | "outdated_documentation";

export const FEEDBACK_OPTIONS: Array<{ value: FeedbackRating; label: string }> = [
  { value: "helpful", label: "Helpful" },
  { value: "partially_helpful", label: "Partially helpful" },
  { value: "not_helpful", label: "Not helpful" },
  { value: "incorrect_information", label: "Incorrect information" },
  { value: "missing_documentation", label: "Missing documentation" },
  { value: "outdated_documentation", label: "Outdated documentation" },
];

export interface QualityBucket {
  requests: number;
  success: number;
  failed: number;
  invalid_output: number;
  in_progress: number;
  success_rate_pct: number | null;
  fallback_rate_pct: number | null;
  total_tokens: number;
  estimated_cost_usd: number;
  avg_latency_ms: number | null;
  p95_latency_ms?: number | null;
}

export interface QualityMetrics {
  period: { days: number; start: string; end: string };
  overall: QualityBucket;
  by_provider: Array<QualityBucket & { provider: string }>;
  by_model: Array<QualityBucket & { model: string }>;
  by_operation: Array<QualityBucket & { operation: string; label: string }>;
  errors: Array<{ error_kind: string; count: number }>;
  feedback: { counts: Record<FeedbackRating, number>; rated_requests: number; helpful_pct: number | null; coverage_pct: number | null; note: string };
  drafts: {
    drafts_generated: number;
    inserted: number;
    discarded: number;
    no_action_reported: number;
    sent: number;
    sent_edited: number;
    acceptance_rate_pct: number | null;
    edit_rate_pct: number | null;
  };
  documentation: {
    no_documentation: number;
    requests_with_retrieval: number;
    no_documentation_pct: number | null;
    recent: Array<{ usage_id: string; ticket_id: string | null; operation: string; created_at: string | null }>;
  };
  repeated_failures: Array<{ ticket_id: string | null; operation: string; failures: number }>;
  review_queue_open: number;
  admins: Array<{ id: string; name: string }>;
  permissions: { review: boolean; view_usage: boolean };
}

export interface ReviewItem {
  id: string;
  usage_id: string;
  reason: string;
  status: "open" | "reviewed" | "dismissed";
  operation: string;
  operation_label: string;
  ticket_id: string | null;
  admin_name: string | null;
  provider: string | null;
  model: string | null;
  usage_status: string;
  failure_reason: string | null;
  fallback_used: boolean;
  prompt_version: string | null;
  documentation_found: boolean | null;
  retrieved_articles: Array<{ label: string; id: string; title: string; score: number | null; cited: boolean }>;
  response: any;
  response_retained: boolean;
  feedback: Array<{ rating: FeedbackRating; comment: string; article_refs: string[]; admin_name: string | null; created_at: string | null }>;
  reviewer_name: string | null;
  review_note: string;
  kb_task_id: string | null;
  created_at: string | null;
  reviewed_at: string | null;
  requested_at: string | null;
}

export interface QualityQuery {
  days?: number;
  provider?: string;
  model?: string;
  operation?: string;
  admin_id?: string;
  outcome?: "success" | "failed" | "";
}

export const aiQualityApi = {
  metrics: async (q: QualityQuery): Promise<QualityMetrics> =>
    unwrap((await axiosInstance.get(`${Q}/metrics`, { params: Object.fromEntries(Object.entries(q).filter(([, v]) => v)) })).data),
  review: async (status = "open", page = 1): Promise<Paged<ReviewItem>> => unwrap((await axiosInstance.get(`${Q}/review`, { params: { status, page } })).data),
  decide: async (id: string, body: { status: "reviewed" | "dismissed" | "open"; note?: string; create_kb_task?: boolean; kb_task_title?: string; kb_task_category?: string }) =>
    unwrap<{ id: string; status: string; kb_task_id: string | null }>((await axiosInstance.post(`${Q}/review/${id}`, body)).data),
  feedback: async (usageId: string, body: { rating: FeedbackRating; comment?: string; article_refs?: string[] }) =>
    unwrap<{ usage_id: string; rating: FeedbackRating; queued_for_review: boolean }>((await axiosInstance.post(`${Q}/results/${usageId}/feedback`, body)).data),
  outcome: async (usageId: string, action: "inserted" | "discarded" | "sent", edited?: boolean) =>
    unwrap((await axiosInstance.post(`${Q}/results/${usageId}/outcome`, edited === undefined ? { action } : { action, edited })).data),
};

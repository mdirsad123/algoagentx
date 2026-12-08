import axiosInstance from "../axios";
import { getApiBaseUrl } from "../api-base";

const API_BASE_URL = getApiBaseUrl();

const unwrap = <T>(payload: any): T => (payload?.success ? payload.data : payload);
const toArray = <T>(value: any): T[] => {
  if (Array.isArray(value)) return value as T[];
  if (Array.isArray(value?.items)) return value.items as T[];
  if (Array.isArray(value?.data?.items)) return value.data.items as T[];
  return [];
};

export type SupportCategory = "ask_ai" | "technical" | "billing" | "broker" | "live_trading" | "backtest" | "strategy" | "other";
export type SupportPriority = "low" | "medium" | "high" | "urgent";
export type SupportStatus = "open" | "in_progress" | "waiting_user" | "resolved" | "closed";
export type SupportSenderRole = "user" | "admin" | "system";

export interface SupportAttachment {
  id: string;
  ticket_id: string;
  message_id?: string | null;
  original_filename: string;
  stored_filename?: string;
  content_type?: string | null;
  size_bytes: number;
  created_at?: string | null;
  download_url?: string | null;
}

export interface SupportMessage {
  id: string;
  ticket_id: string;
  sender_id?: string | null;
  sender_role: SupportSenderRole;
  sender_name?: string | null;
  message: string;
  created_at: string;
  attachments?: SupportAttachment[];
}

export interface SupportReply extends SupportMessage {
  user_id?: string | null;
}

export interface SupportTicket {
  id: string;
  user_id: string;
  user_email?: string | null;
  user_name?: string | null;
  subject: string;
  title?: string;
  category: SupportCategory;
  priority: SupportPriority;
  status: SupportStatus;
  message: string;
  assigned_admin_id?: string | null;
  assigned_admin_name?: string | null;
  assigned_admin_email?: string | null;
  last_reply_by?: SupportSenderRole | string | null;
  last_reply_at?: string | null;
  created_at: string;
  updated_at: string;
  closed_at?: string | null;
  attachments?: SupportAttachment[];
  messages?: SupportMessage[];
  replies?: SupportReply[];
  unread_count?: number;
  unread?: boolean;
  // Admin-only fields (admin list/detail endpoints)
  first_admin_reply_at?: string | null;
  waiting_on?: "admin" | "user" | null;
  last_activity_at?: string | null;
}

export interface SupportListResponse {
  items: SupportTicket[];
  total: number;
  skip?: number;
  limit?: number;
}

export interface CreateTicketPayload {
  subject: string;
  category: SupportCategory;
  priority: SupportPriority;
  message: string;
  attachments?: File[];
}

export interface AdminSupportListParams {
  skip?: number;
  limit?: number;
  status?: SupportStatus | "";
  category?: SupportCategory | "";
  priority?: SupportPriority | "";
  search?: string;
  user_id?: string;
  queue?: AdminSupportQueue;
  sort?: AdminSupportSort;
}

export type AdminSupportQueue = "all" | "mine" | "unassigned" | "urgent" | "waiting_admin" | "waiting_user" | "resolved";
export type AdminSupportSort = "updated" | "oldest_waiting" | "priority" | "created";

export type AdminSupportStats = Record<AdminSupportQueue | "active", number>;

export interface AdminSupportAssignee {
  id: string;
  email: string;
  name: string;
  is_me: boolean;
}

export interface AdminInternalNote {
  id: string;
  ticket_id: string;
  author_id?: string | null;
  author_name: string;
  body: string;
  created_at: string;
  internal: true;
}

export interface AdminTicketEvent {
  id: string;
  event_type: string;
  actor_role: string;
  actor_name: string;
  from_value?: string | null;
  to_value?: string | null;
  created_at: string;
  derived?: boolean;
}

export interface AdminCustomerContext {
  customer: {
    id: string;
    email: string;
    name: string;
    role: string;
    created_at?: string | null;
    email_verified: boolean;
    auth_provider?: string | null;
    last_login_at?: string | null;
    is_active?: boolean | null;
  };
  plan: {
    plan_code: string;
    billing_period: string;
    subscription_status: string;
    subscription_active: boolean;
    end_at?: string | null;
    support_level: string;
  } | null;
  tickets: {
    total: number;
    open: number;
    recent: Array<Pick<SupportTicket, "id" | "subject" | "status" | "priority" | "category" | "created_at" | "updated_at">>;
  };
  references: { broker_connections: number | null; live_deployments: number | null };
}

export interface AdminSupportUpdatePayload {
  status?: SupportStatus;
  priority?: SupportPriority;
  category?: SupportCategory;
  assigned_admin_id?: string | null;
}

const withFiles = (payload: { [key: string]: any; attachments?: File[] }) => {
  const files = payload.attachments || [];
  if (!files.length) {
    const { attachments: _attachments, ...json } = payload;
    return { body: json, config: undefined as any };
  }

  const formData = new FormData();
  Object.entries(payload).forEach(([key, value]) => {
    if (key === "attachments") return;
    if (value !== undefined && value !== null) formData.append(key, String(value));
  });
  files.forEach((file) => formData.append("attachments", file));
  return {
    body: formData,
    config: { headers: { "Content-Type": "multipart/form-data" } },
  };
};

const normalizeTicket = (ticket: any): SupportTicket => ({
  ...ticket,
  subject: ticket?.subject || ticket?.title || "Untitled ticket",
  title: ticket?.title || ticket?.subject || "Untitled ticket",
  category: (ticket?.category || "other").toLowerCase() as SupportCategory,
  priority: (ticket?.priority || "medium").toLowerCase() as SupportPriority,
  status: (ticket?.status || "open").toLowerCase() as SupportStatus,
  messages: Array.isArray(ticket?.messages)
    ? ticket.messages
    : Array.isArray(ticket?.replies)
      ? ticket.replies
      : undefined,
});

const normalizeList = (data: SupportListResponse | SupportTicket[] | any): SupportListResponse => {
  const items = toArray<SupportTicket>(data).map(normalizeTicket);
  if (Array.isArray(data)) return { items, total: items.length };
  return {
    items,
    total: Number(data?.total ?? items.length),
    skip: data?.skip,
    limit: data?.limit,
  };
};

export const buildAttachmentUrl = (downloadUrl?: string | null) => {
  if (!downloadUrl) return "#";
  if (/^https?:\/\//i.test(downloadUrl)) return downloadUrl;
  return `${API_BASE_URL}${downloadUrl.startsWith("/") ? downloadUrl : `/${downloadUrl}`}`;
};


const getAttachmentDownloadPath = (attachment: SupportAttachment) => {
  const url = attachment.download_url;
  if (url) {
    if (/^https?:\/\//i.test(url)) {
      try {
        const parsed = new URL(url);
        return `${parsed.pathname}${parsed.search}`;
      } catch {
        return url;
      }
    }
    return url.startsWith("/") ? url : `/${url}`;
  }

  if (!attachment.ticket_id || !attachment.id) {
    throw new Error("Attachment download URL is missing.");
  }
  return `/api/v1/support-tickets/${attachment.ticket_id}/attachments/${attachment.id}`;
};

const getFilenameFromDisposition = (disposition?: string | null) => {
  if (!disposition) return null;
  const utf8 = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
  if (utf8) return decodeURIComponent(utf8.replace(/["']/g, ""));
  const plain = disposition.match(/filename="?([^";]+)"?/i)?.[1];
  return plain || null;
};

export const supportApi = {
  list: async (): Promise<SupportTicket[]> => {
    const data = unwrap<SupportListResponse | SupportTicket[]>((await axiosInstance.get("/api/v1/support-tickets")).data);
    return normalizeList(data).items;
  },

  listWithMeta: async (params?: { skip?: number; limit?: number; status?: SupportStatus }): Promise<SupportListResponse> => {
    const data = unwrap<SupportListResponse | SupportTicket[]>((await axiosInstance.get("/api/v1/support-tickets", { params })).data);
    return normalizeList(data);
  },

  get: async (ticketId: string): Promise<SupportTicket> => {
    return normalizeTicket(unwrap<SupportTicket>((await axiosInstance.get(`/api/v1/support-tickets/${ticketId}`)).data));
  },

  create: async (payload: CreateTicketPayload): Promise<SupportTicket> => {
    const { body, config } = withFiles(payload);
    return normalizeTicket(unwrap<SupportTicket>((await axiosInstance.post("/api/v1/support-tickets", body, config)).data));
  },

  reply: async (ticketId: string, message: string, attachments: File[] = []): Promise<SupportMessage> => {
    const { body, config } = withFiles({ message, attachments });
    return unwrap<SupportMessage>((await axiosInstance.post(`/api/v1/support-tickets/${ticketId}/messages`, body, config)).data);
  },

  close: async (ticketId: string): Promise<{ id: string; status: SupportStatus }> => {
    return unwrap<{ id: string; status: SupportStatus }>((await axiosInstance.patch(`/api/v1/support-tickets/${ticketId}/close`)).data);
  },



  downloadAttachment: async (attachment: SupportAttachment): Promise<void> => {
    const path = getAttachmentDownloadPath(attachment);
    const response = await axiosInstance.get(path, { responseType: "blob" });
    const blob = response.data as Blob;
    const filename =
      getFilenameFromDisposition(response.headers?.["content-disposition"]) ||
      attachment.original_filename ||
      "support-attachment";

    const objectUrl = window.URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.URL.revokeObjectURL(objectUrl);
  },
  adminList: async (params?: AdminSupportListParams): Promise<SupportListResponse> => {
    const cleaned = Object.fromEntries(
      Object.entries(params || {}).filter(([, value]) => value !== undefined && value !== null && value !== "")
    );
    const data = unwrap<SupportListResponse | SupportTicket[]>((await axiosInstance.get("/api/v1/admin/support-tickets", { params: cleaned })).data);
    return normalizeList(data);
  },

  adminGet: async (ticketId: string): Promise<SupportTicket> => {
    return normalizeTicket(unwrap<SupportTicket>((await axiosInstance.get(`/api/v1/admin/support-tickets/${ticketId}`)).data));
  },

  adminReply: async (ticketId: string, message: string, attachments: File[] = [], status: SupportStatus = "waiting_user"): Promise<SupportMessage> => {
    const { body, config } = withFiles({ message, attachments, status });
    return unwrap<SupportMessage>((await axiosInstance.post(`/api/v1/admin/support-tickets/${ticketId}/messages`, body, config)).data);
  },

  adminUpdate: async (ticketId: string, payload: AdminSupportUpdatePayload): Promise<SupportTicket> => {
    return normalizeTicket(unwrap<SupportTicket>((await axiosInstance.patch(`/api/v1/admin/support-tickets/${ticketId}`, payload)).data));
  },

  /** Assign to me (no adminId), to another admin, or unassign ({ unassign: true }). */
  adminAssign: async (ticketId: string, adminId?: string | null, options?: { unassign?: boolean }): Promise<{ id: string; assigned_admin_id: string | null; status: SupportStatus }> => {
    const payload = options?.unassign ? { unassign: true } : adminId ? { admin_id: adminId } : {};
    return unwrap<{ id: string; assigned_admin_id: string | null; status: SupportStatus }>((await axiosInstance.post(`/api/v1/admin/support-tickets/${ticketId}/assign`, payload)).data);
  },

  adminStats: async (): Promise<AdminSupportStats> =>
    unwrap<AdminSupportStats>((await axiosInstance.get("/api/v1/admin/support-tickets/stats")).data),

  adminAssignees: async (): Promise<AdminSupportAssignee[]> =>
    toArray<AdminSupportAssignee>(unwrap((await axiosInstance.get("/api/v1/admin/support-tickets/assignees")).data)),

  /** Private admin notes: never returned by any customer endpoint. */
  adminNotes: async (ticketId: string): Promise<AdminInternalNote[]> =>
    toArray<AdminInternalNote>(unwrap((await axiosInstance.get(`/api/v1/admin/support-tickets/${ticketId}/notes`)).data)),

  adminAddNote: async (ticketId: string, body: string): Promise<AdminInternalNote> =>
    unwrap<AdminInternalNote>((await axiosInstance.post(`/api/v1/admin/support-tickets/${ticketId}/notes`, { body })).data),

  adminActivity: async (ticketId: string): Promise<AdminTicketEvent[]> =>
    toArray<AdminTicketEvent>(unwrap((await axiosInstance.get(`/api/v1/admin/support-tickets/${ticketId}/activity`)).data)),

  adminCustomerContext: async (ticketId: string): Promise<AdminCustomerContext> =>
    unwrap<AdminCustomerContext>((await axiosInstance.get(`/api/v1/admin/support-tickets/${ticketId}/context`)).data),

  /** Authenticated fetch of an attachment's bytes (for in-app previews; never a public URL). */
  fetchAttachmentBlob: async (attachment: SupportAttachment): Promise<Blob> => {
    const response = await axiosInstance.get(getAttachmentDownloadPath(attachment), { responseType: "blob" });
    return response.data as Blob;
  },
};

// ---------------------------------------------------------------------------
// Support AI assistant (/api/v1/support-ai). Answers come only from the approved
// AlgoAgentX knowledge base; escalation creates a normal support ticket on the
// server (no separate ticket API is used here).
// ---------------------------------------------------------------------------

export type SupportAIOutcome = "answered" | "no_evidence" | "model_declined" | "provider_error" | "blocked";
export type SupportAIFeedback = "helpful" | "not_helpful";

export interface SupportAISource {
  id: string;
  title: string;
  url: string;
  label?: string;
}

export interface SupportAIMessage {
  id: string;
  conversation_id: string;
  role: "user" | "assistant";
  content: string;
  sources: SupportAISource[];
  outcome?: SupportAIOutcome | null;
  escalation_suggested?: boolean;
  feedback?: SupportAIFeedback | null;
  created_at: string | null;
}

export interface SupportAIConversation {
  id: string;
  title: string;
  status: "active" | "escalated" | "closed";
  escalated_ticket_id?: string | null;
  message_count: number;
  created_at?: string | null;
  updated_at?: string | null;
  last_message_at?: string | null;
  messages?: SupportAIMessage[];
}

export interface SupportAIStatus {
  enabled: boolean;
  access: boolean;
  daily_limit: number;
  used_today: number;
  remaining_today: number;
  max_input_chars: number;
  ai_available: boolean;
  reason?: string | null;
}

export interface SupportAISendResult {
  conversation: SupportAIConversation;
  user_message: SupportAIMessage;
  assistant_message: SupportAIMessage;
  escalation: { suggested: boolean; available: boolean; requires_consent: boolean };
}

export interface SupportAIEscalationPreview {
  conversation_id: string;
  already_escalated: boolean;
  ticket_id?: string | null;
  suggested_subject: string;
  summary: string;
}

export interface SupportAIEscalatePayload {
  consent: true;
  include_transcript?: boolean;
  category?: SupportCategory;
  subject?: string;
  note?: string;
}

export interface SupportAIArticle extends SupportAISource {
  body: string;
  source: string;
}

/** AI answers can take a while (provider failover); still bounded so the UI can offer retry. */
const SUPPORT_AI_TIMEOUT_MS = 90_000;
const AI_BASE = "/api/v1/support-ai";

export const supportAiApi = {
  /** Availability and today's quota. Read-only: never triggers an AI request. */
  status: async (): Promise<SupportAIStatus> =>
    unwrap<SupportAIStatus>((await axiosInstance.get(`${AI_BASE}/status`)).data),

  listConversations: async (limit = 20): Promise<SupportAIConversation[]> =>
    toArray<SupportAIConversation>(unwrap((await axiosInstance.get(`${AI_BASE}/conversations`, { params: { limit } })).data)),

  getConversation: async (conversationId: string): Promise<SupportAIConversation> =>
    unwrap<SupportAIConversation>((await axiosInstance.get(`${AI_BASE}/conversations/${conversationId}`)).data),

  createConversation: async (title?: string): Promise<SupportAIConversation> => {
    const data = unwrap<{ conversation: SupportAIConversation }>((await axiosInstance.post(`${AI_BASE}/conversations`, title ? { title } : {})).data);
    return data.conversation;
  },

  sendMessage: async (conversationId: string, message: string): Promise<SupportAISendResult> =>
    unwrap<SupportAISendResult>(
      (await axiosInstance.post(`${AI_BASE}/conversations/${conversationId}/messages`, { message }, { timeout: SUPPORT_AI_TIMEOUT_MS })).data
    ),

  setFeedback: async (conversationId: string, messageId: string, rating: SupportAIFeedback | null): Promise<SupportAIMessage> =>
    unwrap<SupportAIMessage>((await axiosInstance.put(`${AI_BASE}/conversations/${conversationId}/messages/${messageId}/feedback`, { rating })).data),

  escalationPreview: async (conversationId: string): Promise<SupportAIEscalationPreview> =>
    unwrap<SupportAIEscalationPreview>((await axiosInstance.get(`${AI_BASE}/conversations/${conversationId}/escalation-preview`)).data),

  escalate: async (conversationId: string, payload: SupportAIEscalatePayload): Promise<{ ticket_id: string; created: boolean; conversation: SupportAIConversation }> =>
    unwrap((await axiosInstance.post(`${AI_BASE}/conversations/${conversationId}/escalate`, payload)).data),

  deleteConversation: async (conversationId: string): Promise<void> => {
    await axiosInstance.delete(`${AI_BASE}/conversations/${conversationId}`);
  },

  getArticle: async (articleId: string): Promise<SupportAIArticle> =>
    unwrap<SupportAIArticle>((await axiosInstance.get(`${AI_BASE}/articles/${articleId.split("/").map(encodeURIComponent).join("/")}`)).data),
};

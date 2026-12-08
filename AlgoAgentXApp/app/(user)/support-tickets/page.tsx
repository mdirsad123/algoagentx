"use client";

import { ChangeEvent, ReactNode, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  ArrowLeft,
  BarChart3,
  Bot,
  CheckCircle2,
  Clock3,
  Code2,
  FileArchive,
  FileText,
  Headset,
  HelpCircle,
  Inbox,
  Link2,
  Loader2,
  MessageCircle,
  MessageSquarePlus,
  Paperclip,
  ReceiptText,
  RefreshCcw,
  Send,
  Sparkles,
  Trash2,
  X,
  Zap,
} from "lucide-react";
import { toast } from "sonner";

import { SupportAssistant } from "@/components/support/SupportAssistant";
import { GlassCard } from "@/components/ui/GlassCard";
import { PageHeader } from "@/components/ui/PageHeader";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  supportApi,
  SupportAttachment,
  SupportCategory,
  SupportMessage,
  SupportPriority,
  SupportTicket,
} from "@/lib/api/support";
import { formatDateTimeIST, parseApiDateTime } from "@/lib/timezone";

type Mode = "assistant" | "tickets" | "create";

const MODES: Array<{ key: Mode; label: string; shortLabel: string; icon: any; description: string }> = [
  { key: "assistant", label: "AI Assistant", shortLabel: "Assistant", icon: Bot, description: "Instant answers" },
  { key: "tickets", label: "My Tickets", shortLabel: "Tickets", icon: Inbox, description: "Track requests" },
  { key: "create", label: "Create Ticket", shortLabel: "New ticket", icon: MessageSquarePlus, description: "Contact support" },
];

const categories: Array<{ value: SupportCategory; label: string; icon: any; tips: string[]; placeholder: string }> = [
  {
    value: "technical",
    label: "Technical",
    icon: AlertCircle,
    tips: ["Bugs or broken pages", "Login/session issues", "Upload or report problems"],
    placeholder: "Describe the bug, error message, page name, and steps to reproduce...",
  },
  {
    value: "billing",
    label: "Billing",
    icon: ReceiptText,
    tips: ["Credits", "Payments and invoices", "Subscriptions"],
    placeholder: "Share payment, credits, invoice, or subscription details...",
  },
  {
    value: "strategy",
    label: "Strategy",
    icon: Code2,
    tips: ["Verification errors", "Strategy requests", "Indicator or code questions"],
    placeholder: "Name the strategy, paste the verification error, and describe what you expected...",
  },
  {
    value: "backtest",
    label: "Backtest",
    icon: BarChart3,
    tips: ["Failed or stuck runs", "Unexpected results", "Report or export problems"],
    placeholder: "Share the instrument, timeframe, date range, and what went wrong...",
  },
  {
    value: "broker",
    label: "Broker",
    icon: Link2,
    tips: ["Connection problems", "Broker access requests", "Account sync"],
    placeholder: "Name the broker and describe the connection or account issue...",
  },
  {
    value: "live_trading",
    label: "Live trading",
    icon: Zap,
    tips: ["Deployment issues", "Order or position questions", "Live access requests"],
    placeholder: "Name the deployment or strategy, the time it happened, and what you saw...",
  },
  {
    value: "other",
    label: "Other",
    icon: HelpCircle,
    tips: ["Account questions", "Feedback", "Anything else"],
    placeholder: "Tell us how we can help...",
  },
];

// Kept for tickets created before the assistant had its own tab (and for assistant escalations).
const categoryLabel = (value?: string | null) => (value === "ask_ai" ? "AI Assistant" : String(value || "-").replace(/_/g, " "));

const allowedAccept = ".jpg,.jpeg,.png,.webp,.pdf,.txt,.csv,.xlsx,.docx,.zip";
const maxFileBytes = 10 * 1024 * 1024;

const statusClasses: Record<string, string> = {
  open: "bg-emerald-500/15 text-emerald-100 border-emerald-400/25",
  in_progress: "bg-blue-500/15 text-blue-100 border-blue-400/25",
  waiting_user: "bg-amber-500/15 text-amber-100 border-amber-400/25",
  resolved: "bg-purple-500/15 text-purple-100 border-purple-400/25",
  closed: "bg-slate-500/15 text-slate-200 border-slate-400/25",
};

const priorityClasses: Record<string, string> = {
  low: "bg-white/10 text-purple-100 border-white/10",
  medium: "bg-cyan-500/15 text-cyan-100 border-cyan-400/25",
  high: "bg-orange-500/15 text-orange-100 border-orange-400/25",
  urgent: "bg-rose-500/15 text-rose-100 border-rose-400/25",
};

const cx = (...classes: Array<string | false | null | undefined>) => classes.filter(Boolean).join(" ");

const labelize = (value?: string | null) => String(value || "-").replace(/_/g, " ");

const formatDate = (value?: string | null) => value ? formatDateTimeIST(value) : "-";

const formatBytes = (bytes?: number | null) => {
  const size = Number(bytes || 0);
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
};

function Pill({ children, className }: { children: ReactNode; className?: string }) {
  return <span className={cx("inline-flex items-center rounded-full border px-3 py-1 text-[11px] font-semibold uppercase tracking-wide", className)}>{children}</span>;
}

function AttachmentList({ attachments }: { attachments?: SupportAttachment[] }) {
  const [downloadingId, setDownloadingId] = useState<string | null>(null);

  const handleDownload = async (attachment: SupportAttachment) => {
    try {
      setDownloadingId(attachment.id);
      await supportApi.downloadAttachment(attachment);
    } catch (error: any) {
      toast.error(error?.message || "Unable to download attachment");
    } finally {
      setDownloadingId(null);
    }
  };

  if (!attachments?.length) return null;
  return (
    <div className="mt-3 flex flex-wrap gap-2">
      {attachments.map((attachment) => (
        <button
          key={attachment.id}
          type="button"
          onClick={() => handleDownload(attachment)}
          disabled={downloadingId === attachment.id}
          className="inline-flex max-w-full items-center gap-2 rounded-xl border border-white/10 bg-white/5 px-3 py-2 text-left text-xs text-purple-100/85 transition hover:bg-white/10 disabled:cursor-not-allowed disabled:opacity-60"
        >
          {downloadingId === attachment.id ? (
            <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-purple-200" />
          ) : (
            <Paperclip className="h-3.5 w-3.5 shrink-0 text-purple-200" />
          )}
          <span className="truncate">{attachment.original_filename}</span>
          <span className="shrink-0 text-purple-100/45">{formatBytes(attachment.size_bytes)}</span>
        </button>
      ))}
    </div>
  );
}

function MessageBubble({ message }: { message: SupportMessage }) {
  const isUser = message.sender_role === "user";
  const isSystem = message.sender_role === "system";
  return (
    <div className={cx("flex", isUser ? "justify-end" : "justify-start")}>
      <div
        className={cx(
          "max-w-[92%] rounded-2xl border p-4 shadow-lg md:max-w-[78%]",
          isUser && "border-purple-400/25 bg-purple-500/15",
          message.sender_role === "admin" && "border-blue-400/25 bg-blue-500/15",
          isSystem && "border-white/10 bg-white/5"
        )}
      >
        <div className="mb-2 flex items-center justify-between gap-4 text-xs text-purple-100/55">
          <span className="font-semibold uppercase tracking-wide text-purple-100/75">{isUser ? "You" : isSystem ? "System" : "Support Team"}</span>
          <span>{formatDate(message.created_at)}</span>
        </div>
        <p className="whitespace-pre-wrap break-words text-sm leading-6 text-purple-50/90">{message.message}</p>
        <AttachmentList attachments={message.attachments} />
      </div>
    </div>
  );
}

export default function SupportTicketsPage() {
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const replyFileInputRef = useRef<HTMLInputElement | null>(null);

  const [mode, setMode] = useState<Mode>("assistant");
  const [tickets, setTickets] = useState<SupportTicket[]>([]);
  const [selectedTicket, setSelectedTicket] = useState<SupportTicket | null>(null);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [replying, setReplying] = useState(false);
  const [closing, setClosing] = useState(false);
  const [form, setForm] = useState({
    category: "technical" as SupportCategory,
    subject: "",
    message: "",
    priority: "medium" as SupportPriority,
  });
  const [attachments, setAttachments] = useState<File[]>([]);
  const [replyMessage, setReplyMessage] = useState("");
  const [replyAttachments, setReplyAttachments] = useState<File[]>([]);

  const activeCategory = categories.find((category) => category.value === form.category) || categories[0];

  const fetchTickets = async (showToast = false) => {
    try {
      setError(null);
      setLoading(true);
      const data = await supportApi.list();
      setTickets(data);
      if (selectedTicket) {
        const stillSelected = data.find((ticket) => ticket.id === selectedTicket.id);
        if (!stillSelected) setSelectedTicket(null);
      }
      if (showToast) toast.success("Tickets refreshed");
    } catch (err: any) {
      const message = err?.message || err?.response?.data?.detail || "Failed to load support tickets";
      setError(message);
      toast.error(message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    // Deep links: ?tab=tickets|create|assistant and ?ticket=<id>. Reading the URL here (not
    // useSearchParams) keeps this page statically renderable. No AI request is made on load.
    const params = new URLSearchParams(window.location.search);
    const tab = params.get("tab");
    const ticketId = params.get("ticket");
    if (ticketId) {
      setMode("tickets");
      openTicket(ticketId);
    } else if (tab === "tickets" || tab === "create" || tab === "assistant") {
      setMode(tab);
    }
    fetchTickets();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const orderedTickets = useMemo(
    () => [...tickets].sort((a, b) => (parseApiDateTime(b.updated_at || b.created_at)?.getTime() || 0) - (parseApiDateTime(a.updated_at || a.created_at)?.getTime() || 0)),
    [tickets]
  );

  const attentionCount = useMemo(
    () => tickets.filter((ticket) => ticket.unread || Number(ticket.unread_count || 0) > 0 || ticket.status === "waiting_user").length,
    [tickets]
  );

  const selectedMessages = useMemo(() => {
    if (!selectedTicket) return [];
    const messages = selectedTicket.messages?.length
      ? selectedTicket.messages
      : selectedTicket.replies?.length
        ? selectedTicket.replies
        : [
            {
              id: `${selectedTicket.id}-initial`,
              ticket_id: selectedTicket.id,
              sender_role: "user" as const,
              message: selectedTicket.message,
              created_at: selectedTicket.created_at,
              attachments: selectedTicket.attachments || [],
            },
          ];
    return [...messages].sort((a, b) => (parseApiDateTime(a.created_at)?.getTime() || 0) - (parseApiDateTime(b.created_at)?.getTime() || 0));
  }, [selectedTicket]);

  const validateFiles = (incoming: FileList | File[]) => {
    const files = Array.from(incoming);
    const valid: File[] = [];
    files.forEach((file) => {
      if (file.size > maxFileBytes) {
        toast.error(`${file.name} is larger than 10MB`);
        return;
      }
      valid.push(file);
    });
    return valid;
  };

  const handleTicketFiles = (event: ChangeEvent<HTMLInputElement>) => {
    const files = validateFiles(event.target.files || []);
    setAttachments((prev) => [...prev, ...files]);
    event.target.value = "";
  };

  const handleReplyFiles = (event: ChangeEvent<HTMLInputElement>) => {
    const files = validateFiles(event.target.files || []);
    setReplyAttachments((prev) => [...prev, ...files]);
    event.target.value = "";
  };

  const submitTicket = async () => {
    if (!form.subject.trim() || !form.message.trim()) {
      toast.error("Please add a subject and message.");
      return;
    }

    try {
      setSubmitting(true);
      const ticket = await supportApi.create({
        subject: form.subject.trim(),
        category: form.category,
        priority: form.priority,
        message: form.message.trim(),
        attachments,
      });
      toast.success("Support ticket submitted");
      setForm({ category: "technical", subject: "", message: "", priority: "medium" });
      setAttachments([]);
      setMode("tickets");
      await fetchTickets();
      await openTicket(ticket.id);
    } catch (err: any) {
      toast.error(err?.message || err?.response?.data?.detail || "Failed to submit ticket");
    } finally {
      setSubmitting(false);
    }
  };

  const openTicket = async (ticketId: string) => {
    try {
      setDetailLoading(true);
      const detail = await supportApi.get(ticketId);
      setSelectedTicket(detail);
      setReplyMessage("");
      setReplyAttachments([]);
    } catch (err: any) {
      toast.error(err?.message || err?.response?.data?.detail || "Failed to open ticket");
    } finally {
      setDetailLoading(false);
    }
  };

  const sendReply = async () => {
    if (!selectedTicket) return;
    if (!replyMessage.trim() && replyAttachments.length === 0) {
      toast.error("Add a reply message or attachment.");
      return;
    }

    try {
      setReplying(true);
      await supportApi.reply(selectedTicket.id, replyMessage.trim(), replyAttachments);
      setReplyMessage("");
      setReplyAttachments([]);
      toast.success("Reply sent");
      await openTicket(selectedTicket.id);
      await fetchTickets();
    } catch (err: any) {
      toast.error(err?.message || err?.response?.data?.detail || "Failed to send reply");
    } finally {
      setReplying(false);
    }
  };

  const closeTicket = async () => {
    if (!selectedTicket) return;
    try {
      setClosing(true);
      await supportApi.close(selectedTicket.id);
      toast.success("Ticket closed");
      await openTicket(selectedTicket.id);
      await fetchTickets();
    } catch (err: any) {
      toast.error(err?.message || err?.response?.data?.detail || "Failed to close ticket");
    } finally {
      setClosing(false);
    }
  };

  /** A ticket was created (or already existed) from an AI conversation: show it in My Tickets. */
  const handleEscalated = async (ticketId: string) => {
    setMode("tickets");
    await Promise.all([fetchTickets(), openTicket(ticketId)]);
  };

  const canClose = selectedTicket && ["open", "in_progress", "waiting_user"].includes(selectedTicket.status);
  const showDetailOnMobile = Boolean(selectedTicket || detailLoading);

  return (
    <div className="min-w-0 space-y-4 sm:space-y-6">
      <PageHeader title="Support" subtitle="Get instant answers from the AI Assistant, or reach our support team with a ticket." />

      <div role="tablist" aria-label="Support modes" className="grid grid-cols-3 gap-1.5 rounded-2xl border border-white/10 bg-white/[0.04] p-1.5 sm:inline-grid sm:w-auto sm:min-w-[560px]">
        {MODES.map((item) => {
          const Icon = item.icon;
          const active = mode === item.key;
          return (
            <button
              key={item.key}
              type="button"
              role="tab"
              id={`support-tab-${item.key}`}
              aria-selected={active}
              aria-controls={`support-panel-${item.key}`}
              onClick={() => setMode(item.key)}
              className={cx(
                "relative flex min-w-0 flex-col items-center justify-center gap-0.5 rounded-xl px-2 py-2 text-xs font-semibold transition sm:flex-row sm:gap-2 sm:px-4 sm:py-2.5 sm:text-sm",
                active ? "bg-gradient-to-r from-brand-purple to-brand-violet text-white shadow-lg" : "text-purple-100/70 hover:bg-white/5 hover:text-white"
              )}
            >
              <Icon className="h-4 w-4 shrink-0" />
              <span className="truncate sm:hidden">{item.shortLabel}</span>
              <span className="hidden truncate sm:inline">{item.label}</span>
              {item.key === "tickets" && attentionCount > 0 && (
                <span className="absolute right-1.5 top-1.5 inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-amber-400 px-1 text-[10px] font-bold text-slate-950 sm:static">
                  {attentionCount}
                </span>
              )}
            </button>
          );
        })}
      </div>

      {mode === "assistant" && (
        <div role="tabpanel" id="support-panel-assistant" aria-labelledby="support-tab-assistant" className="min-w-0">
          <SupportAssistant onEscalated={handleEscalated} onCreateTicket={() => setMode("create")} />
        </div>
      )}

      {mode === "create" && (
        <div role="tabpanel" id="support-panel-create" aria-labelledby="support-tab-create" className="mx-auto min-w-0 max-w-3xl">
          <button
            type="button"
            onClick={() => setMode("assistant")}
            className="mb-4 flex w-full items-center gap-3 rounded-2xl border border-purple-400/25 bg-purple-500/10 p-3 text-left text-sm text-purple-50 transition hover:bg-purple-500/15"
          >
            <Sparkles className="h-5 w-5 shrink-0 text-purple-300" />
            <span className="flex-1">Looking for a quick answer? <span className="font-semibold text-white">Ask the AI Assistant first</span> — most questions are answered instantly.</span>
            <Bot className="h-4 w-4 shrink-0 text-purple-200" />
          </button>

          <GlassCard className="min-w-0 rounded-3xl border border-white/10 p-4 hover:scale-100 sm:p-6">
            <div className="mb-5 flex items-center gap-3">
              <div className="rounded-2xl bg-gradient-to-br from-brand-purple to-brand-violet p-3 text-white shadow-lg">
                <MessageSquarePlus className="h-5 w-5" />
              </div>
              <div>
                <h2 className="text-xl font-semibold text-white">Create a support request</h2>
                <p className="text-sm text-purple-100/75">Report bugs, get billing help, or ask our team — attachments welcome.</p>
              </div>
            </div>

            <div className="space-y-4">
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                {categories.map((category) => {
                  const Icon = category.icon;
                  const active = form.category === category.value;
                  return (
                    <button
                      key={category.value}
                      type="button"
                      aria-pressed={active}
                      onClick={() => setForm((prev) => ({ ...prev, category: category.value }))}
                      className={cx(
                        "rounded-2xl border px-3 py-3 text-left text-sm font-medium transition-all",
                        active ? "border-purple-400/50 bg-purple-500/20 text-white shadow-lg" : "border-white/10 bg-white/5 text-purple-100/80 hover:bg-white/10"
                      )}
                    >
                      <Icon className="mb-2 h-4 w-4" />
                      {category.label}
                    </button>
                  );
                })}
              </div>

              <div className="rounded-2xl border border-white/10 bg-white/5 p-4">
                <div className="mb-3 flex items-center gap-2 text-white">
                  <Sparkles className="h-4 w-4 text-purple-300" />
                  <span className="text-sm font-semibold">Helpful details for {activeCategory.label}</span>
                </div>
                <div className="grid gap-2 sm:grid-cols-3">
                  {activeCategory.tips.map((tip) => (
                    <div key={tip} className="rounded-xl border border-white/10 bg-black/10 px-3 py-2 text-xs text-purple-100/80">
                      {tip}
                    </div>
                  ))}
                </div>
              </div>

              <Input
                value={form.subject}
                onChange={(event) => setForm((prev) => ({ ...prev, subject: event.target.value }))}
                placeholder="Short subject"
                maxLength={255}
                className="border-white/10 bg-white/10 text-white placeholder:text-purple-100/45"
              />

              <Textarea
                value={form.message}
                onChange={(event) => setForm((prev) => ({ ...prev, message: event.target.value }))}
                placeholder={activeCategory.placeholder}
                className="min-h-36 border-white/10 bg-white/10 text-white placeholder:text-purple-100/45"
              />

              <div className="grid gap-3 sm:grid-cols-[1fr_auto]">
                <select
                  value={form.priority}
                  onChange={(event) => setForm((prev) => ({ ...prev, priority: event.target.value as SupportPriority }))}
                  aria-label="Priority"
                  className="h-11 rounded-xl border border-white/10 bg-white/10 px-3 text-white outline-none"
                >
                  <option className="bg-slate-950" value="low">Low priority</option>
                  <option className="bg-slate-950" value="medium">Medium priority</option>
                  <option className="bg-slate-950" value="high">High priority</option>
                  <option className="bg-slate-950" value="urgent">Urgent priority</option>
                </select>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => fileInputRef.current?.click()}
                  className="border-white/15 bg-white/5 text-white hover:bg-white/10 hover:text-white"
                >
                  <Paperclip className="mr-2 h-4 w-4" /> Attach files
                </Button>
                <input ref={fileInputRef} type="file" multiple accept={allowedAccept} onChange={handleTicketFiles} className="hidden" />
              </div>

              {attachments.length > 0 && (
                <div className="rounded-2xl border border-white/10 bg-white/5 p-3">
                  <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-purple-100/60">Selected attachments</div>
                  <div className="space-y-2">
                    {attachments.map((file, index) => (
                      <div key={`${file.name}-${index}`} className="flex items-center justify-between gap-3 rounded-xl bg-black/10 px-3 py-2 text-sm text-purple-100/85">
                        <span className="truncate"><FileText className="mr-2 inline h-4 w-4 text-purple-200" />{file.name}</span>
                        <div className="flex items-center gap-3">
                          <span className="text-xs text-purple-100/45">{formatBytes(file.size)}</span>
                          <button type="button" aria-label={`Remove ${file.name}`} onClick={() => setAttachments((prev) => prev.filter((_, i) => i !== index))} className="text-purple-100/55 hover:text-white">
                            <X className="h-4 w-4" />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              <Button onClick={submitTicket} disabled={submitting} className="w-full rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-95">
                {submitting ? <><Loader2 className="mr-2 h-4 w-4 animate-spin" /> Submitting...</> : "Submit ticket"}
              </Button>
            </div>
          </GlassCard>
        </div>
      )}

      {mode === "tickets" && (
        <div role="tabpanel" id="support-panel-tickets" aria-labelledby="support-tab-tickets" className="grid min-w-0 gap-4 sm:gap-6 xl:grid-cols-[0.9fr_1.4fr]">
          <GlassCard className={cx("min-w-0 rounded-3xl border border-white/10 p-4 hover:scale-100 sm:p-6", showDetailOnMobile && "hidden xl:block")}>
            <div className="mb-5 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
              <div>
                <h2 className="text-xl font-semibold text-white">My tickets</h2>
                <p className="text-sm text-purple-100/75">Track replies from our support team.</p>
              </div>
              <div className="flex gap-2">
                <Button onClick={() => setMode("create")} className="flex-1 rounded-xl bg-white/10 text-white hover:bg-white/20 sm:flex-none">
                  <MessageSquarePlus className="mr-2 h-4 w-4" /> New
                </Button>
                <Button variant="outline" aria-label="Refresh tickets" onClick={() => fetchTickets(true)} className="border-white/15 bg-white/5 text-white hover:bg-white/10 hover:text-white">
                  <RefreshCcw className="h-4 w-4" />
                </Button>
              </div>
            </div>

            {loading ? (
              <div className="grid gap-4">
                {[1, 2, 3].map((item) => <div key={item} className="h-28 animate-pulse rounded-2xl bg-white/5" />)}
              </div>
            ) : error ? (
              <div className="rounded-2xl border border-rose-400/20 bg-rose-500/10 p-6 text-center">
                <AlertCircle className="mx-auto mb-3 h-8 w-8 text-rose-200" />
                <p className="text-sm text-rose-100">{error}</p>
                <Button onClick={() => fetchTickets()} className="mt-4 rounded-xl bg-white/10 text-white hover:bg-white/20">Retry</Button>
              </div>
            ) : orderedTickets.length === 0 ? (
              <div className="rounded-2xl border border-dashed border-white/15 bg-white/5 p-10 text-center text-purple-100/75">
                <Headset className="mx-auto mb-3 h-9 w-9 text-purple-300" />
                <p>No tickets yet.</p>
                <div className="mt-4 flex flex-col justify-center gap-2 sm:flex-row">
                  <Button onClick={() => setMode("assistant")} className="rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-95">
                    <Bot className="mr-2 h-4 w-4" /> Ask the AI Assistant
                  </Button>
                  <Button variant="outline" onClick={() => setMode("create")} className="border-white/15 bg-white/5 text-white hover:bg-white/10 hover:text-white">
                    Create a ticket
                  </Button>
                </div>
              </div>
            ) : (
              <div className="max-h-[720px] space-y-3 overflow-y-auto pr-1">
                {orderedTickets.map((ticket) => (
                  <button
                    key={ticket.id}
                    type="button"
                    onClick={() => openTicket(ticket.id)}
                    className={cx(
                      "w-full rounded-2xl border p-4 text-left transition hover:bg-white/10",
                      selectedTicket?.id === ticket.id ? "border-purple-400/40 bg-purple-500/15" : "border-white/10 bg-white/5"
                    )}
                  >
                    <div className="mb-3 flex flex-wrap items-center gap-2">
                      <Pill className={statusClasses[ticket.status] || statusClasses.open}>{labelize(ticket.status)}</Pill>
                      <Pill className={priorityClasses[ticket.priority] || priorityClasses.medium}>{ticket.priority}</Pill>
                      {ticket.unread || Number(ticket.unread_count || 0) > 0 ? <span className="h-2.5 w-2.5 rounded-full bg-purple-300 shadow-[0_0_12px_rgba(240,171,252,0.9)]" /> : null}
                    </div>
                    <h3 className="line-clamp-2 break-words text-base font-semibold text-white">{ticket.subject}</h3>
                    <div className="mt-3 grid min-w-0 gap-1 break-words text-xs text-purple-100/55">
                      <span>Category: {categoryLabel(ticket.category)}</span>
                      <span>Created: {formatDate(ticket.created_at)}</span>
                      <span>Last reply: {formatDate(ticket.last_reply_at || ticket.updated_at)}</span>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </GlassCard>

          <GlassCard className={cx("min-w-0 rounded-3xl border border-white/10 p-4 hover:scale-100 sm:p-6", !showDetailOnMobile && "hidden xl:block")}>
            {(selectedTicket || detailLoading) && (
              <button
                type="button"
                onClick={() => setSelectedTicket(null)}
                className="mb-4 inline-flex items-center gap-1.5 text-sm text-purple-100/75 hover:text-white xl:hidden"
              >
                <ArrowLeft className="h-4 w-4" /> All tickets
              </button>
            )}
            {detailLoading ? (
              <div className="flex min-h-[520px] items-center justify-center text-purple-100/75">
                <Loader2 className="mr-2 h-5 w-5 animate-spin" /> Loading conversation...
              </div>
            ) : !selectedTicket ? (
              <div className="flex min-h-[520px] flex-col items-center justify-center rounded-2xl border border-dashed border-white/15 bg-white/5 p-8 text-center">
                <MessageCircle className="mb-4 h-10 w-10 text-purple-300" />
                <h2 className="text-xl font-semibold text-white">Open a ticket conversation</h2>
                <p className="mt-2 max-w-md text-sm text-purple-100/65">Select a ticket from My tickets to view admin replies, uploaded files, and send follow-up messages.</p>
              </div>
            ) : (
              <div className="space-y-5">
                <div className="rounded-2xl border border-white/10 bg-white/5 p-4">
                  <div className="flex flex-col gap-3 md:flex-row md:items-start md:justify-between">
                    <div className="min-w-0">
                      <div className="mb-2 flex flex-wrap items-center gap-2">
                        <Pill className={statusClasses[selectedTicket.status] || statusClasses.open}>{labelize(selectedTicket.status)}</Pill>
                        <Pill className={priorityClasses[selectedTicket.priority] || priorityClasses.medium}>{selectedTicket.priority}</Pill>
                        <Pill className="border-white/10 bg-white/10 text-purple-100">{categoryLabel(selectedTicket.category)}</Pill>
                      </div>
                      <h2 className="break-words text-lg font-semibold text-white sm:text-xl">{selectedTicket.subject}</h2>
                      <p className="mt-1 text-xs text-purple-100/55">Created {formatDate(selectedTicket.created_at)} • Last reply {formatDate(selectedTicket.last_reply_at || selectedTicket.updated_at)}</p>
                    </div>
                    {canClose && (
                      <Button onClick={closeTicket} disabled={closing} variant="outline" className="shrink-0 border-emerald-400/25 bg-emerald-500/10 text-emerald-100 hover:bg-emerald-500/20 hover:text-white">
                        {closing ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <CheckCircle2 className="mr-2 h-4 w-4" />}
                        Close Ticket
                      </Button>
                    )}
                  </div>
                </div>

                <div className="max-h-[min(520px,62dvh)] space-y-4 overflow-y-auto rounded-2xl border border-white/10 bg-black/10 p-3 sm:p-4">
                  {selectedMessages.length === 0 ? (
                    <div className="p-8 text-center text-purple-100/65"><Clock3 className="mx-auto mb-3 h-8 w-8" />No messages yet.</div>
                  ) : (
                    selectedMessages.map((message) => <MessageBubble key={message.id} message={message} />)
                  )}
                </div>

                {selectedTicket.status === "closed" ? (
                  <div className="rounded-2xl border border-white/10 bg-white/5 p-4 text-sm text-purple-100/70">This ticket is closed. Sending a new reply will reopen it from backend if allowed.</div>
                ) : null}

                <div className="rounded-2xl border border-white/10 bg-white/5 p-4">
                  <Textarea
                    value={replyMessage}
                    onChange={(event) => setReplyMessage(event.target.value)}
                    placeholder="Write a reply to support team..."
                    className="min-h-24 border-white/10 bg-white/10 text-white placeholder:text-purple-100/45"
                  />
                  {replyAttachments.length > 0 && (
                    <div className="mt-3 space-y-2">
                      {replyAttachments.map((file, index) => (
                        <div key={`${file.name}-${index}`} className="flex items-center justify-between gap-3 rounded-xl bg-black/10 px-3 py-2 text-sm text-purple-100/85">
                          <span className="truncate"><FileArchive className="mr-2 inline h-4 w-4 text-purple-200" />{file.name}</span>
                          <button type="button" aria-label={`Remove ${file.name}`} onClick={() => setReplyAttachments((prev) => prev.filter((_, i) => i !== index))} className="text-purple-100/55 hover:text-white">
                            <Trash2 className="h-4 w-4" />
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                  <div className="mt-3 flex flex-col gap-3 sm:flex-row sm:justify-between">
                    <Button type="button" variant="outline" onClick={() => replyFileInputRef.current?.click()} className="border-white/15 bg-white/5 text-white hover:bg-white/10 hover:text-white">
                      <Paperclip className="mr-2 h-4 w-4" /> Attach
                    </Button>
                    <input ref={replyFileInputRef} type="file" multiple accept={allowedAccept} onChange={handleReplyFiles} className="hidden" />
                    <Button onClick={sendReply} disabled={replying} className="rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-95">
                      {replying ? <><Loader2 className="mr-2 h-4 w-4 animate-spin" /> Sending...</> : <><Send className="mr-2 h-4 w-4" /> Send reply</>}
                    </Button>
                  </div>
                </div>
              </div>
            )}
          </GlassCard>
        </div>
      )}
    </div>
  );
}

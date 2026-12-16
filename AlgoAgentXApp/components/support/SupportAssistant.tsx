"use client";

import { FormEvent, KeyboardEvent, ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  ArrowUpRight,
  BarChart3,
  Bot,
  BookOpen,
  Code2,
  Coins,
  ExternalLink,
  Headset,
  History,
  Link2,
  Loader2,
  MessageSquarePlus,
  Plus,
  RefreshCcw,
  Send,
  ShieldCheck,
  Sparkles,
  ThumbsDown,
  ThumbsUp,
  Trash2,
  User,
  Zap,
} from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { parseApiError } from "@/lib/api/error";
import {
  SupportAIArticle,
  SupportAIConversation,
  SupportAIEscalationPreview,
  SupportAIFeedback,
  SupportAIMessage,
  SupportAISource,
  SupportAIStatus,
  supportAiApi,
  SupportCategory,
} from "@/lib/api/support";
import { formatDateTimeIST, parseApiDateTime } from "@/lib/timezone";

const cx = (...classes: Array<string | false | null | undefined>) => classes.filter(Boolean).join(" ");

// ------------------------------------------------------------------ suggested questions

const SUGGESTION_TOPICS: Array<{ key: string; label: string; icon: any; questions: string[] }> = [
  {
    key: "strategy",
    label: "Strategy",
    icon: Code2,
    questions: [
      "Which imports can I use in my Python strategy?",
      "Why did my strategy fail verification?",
      "How do I avoid look-ahead bias in my strategy?",
    ],
  },
  {
    key: "backtesting",
    label: "Backtesting",
    icon: BarChart3,
    questions: [
      "What is backtesting and why should I do it?",
      "Which markets and timeframes are supported?",
      "How do warm-up candles work in a backtest?",
    ],
  },
  {
    key: "brokers",
    label: "Brokers",
    icon: Link2,
    questions: [
      "Is broker integration available to every account?",
      "Why can't I connect a broker account?",
      "How do I ask for broker access?",
    ],
  },
  {
    key: "credits",
    label: "Credits",
    icon: Coins,
    questions: [
      "How do credits work?",
      "How much does a backtest cost?",
      "What is the difference between Free, Monthly and Yearly plans?",
    ],
  },
  {
    key: "live",
    label: "Live trading",
    icon: Zap,
    questions: [
      "Is live trading available on my account?",
      "How do I get access to live trading?",
      "Why can't I open the Live Trading page?",
    ],
  },
];

const ESCALATION_CATEGORIES: Array<{ value: SupportCategory; label: string }> = [
  { value: "ask_ai", label: "Assistant follow-up" },
  { value: "technical", label: "Technical" },
  { value: "billing", label: "Billing & credits" },
  { value: "strategy", label: "Strategy" },
  { value: "backtest", label: "Backtest" },
  { value: "broker", label: "Broker" },
  { value: "live_trading", label: "Live trading" },
  { value: "other", label: "Other" },
];

// ------------------------------------------------------------------ errors

type ChatError = { message: string; retryable: boolean; blocking: boolean; code?: string };

const BLOCKING_CODES = new Set(["SUPPORT_AI_NOT_INCLUDED", "SUPPORT_AI_DISABLED", "SUPPORT_AI_DAILY_LIMIT", "SUPPORT_AI_TOKEN_BUDGET"]);

const STATUS_MESSAGES: Record<string, string> = {
  SUPPORT_AI_NOT_INCLUDED: "The AI Assistant isn't included in your current plan. Our support team can still help through a ticket.",
  SUPPORT_AI_DISABLED: "The AI Assistant is temporarily unavailable. Please create a support ticket instead.",
  SUPPORT_AI_DAILY_LIMIT: "You've used all of today's AI Assistant questions. You can create a support ticket, or come back tomorrow.",
  SUPPORT_AI_TOKEN_BUDGET: "You've reached today's AI Assistant usage limit. You can create a support ticket, or come back tomorrow.",
};

const toChatError = (err: unknown): ChatError => {
  const info = parseApiError(err);
  const code = info.code;
  if (code && BLOCKING_CODES.has(code)) {
    return { message: STATUS_MESSAGES[code] || info.message, retryable: false, blocking: true, code };
  }
  if (code === "CONVERSATION_FULL" || code === "CONVERSATION_CLOSED") {
    return { message: info.message, retryable: false, blocking: false, code };
  }
  if (info.status === 422 || info.status === 404) {
    return { message: info.message, retryable: false, blocking: false, code };
  }
  if (info.status === 429) {
    return { message: info.message || "You're sending messages too quickly. Please wait a moment and retry.", retryable: true, blocking: false, code };
  }
  // Network errors, timeouts and 5xx: worth retrying.
  return { message: info.message || "The assistant could not be reached.", retryable: true, blocking: false, code };
};

// ------------------------------------------------------------------ helpers

const formatTime = (value?: string | null) => {
  const parsed = parseApiDateTime(value);
  if (!parsed) return "";
  const sameDay = new Date().toDateString() === parsed.toDateString();
  return sameDay
    ? new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: true }).format(parsed)
    : formatDateTimeIST(value, { includeTimeZone: false });
};

const isInternalUrl = (url: string) => url.startsWith("/") && !url.startsWith("//");

type LocalMessage = SupportAIMessage & { local?: "pending" | "failed"; error?: ChatError };

/** Plain-text rendering with list support and citation chips. No HTML is ever injected. */
function AnswerText({ text, sources, onCitation }: { text: string; sources: SupportAISource[]; onCitation: (s: SupportAISource) => void }) {
  const byLabel = useMemo(() => new Map(sources.filter((s) => s.label).map((s) => [s.label as string, s])), [sources]);

  const renderInline = (line: string, key: string) => {
    const parts = line.split(/(\[S\d{1,2}\]|\*\*[^*]+\*\*)/g);
    return parts.map((part, i) => {
      const cite = part.match(/^\[(S\d{1,2})\]$/);
      if (cite) {
        const source = byLabel.get(cite[1]);
        if (!source) return null;
        const index = Array.from(byLabel.keys()).indexOf(cite[1]) + 1;
        return (
          <button
            key={`${key}-${i}`}
            type="button"
            onClick={() => onCitation(source)}
            title={source.title}
            className="mx-0.5 inline-flex h-4 min-w-4 -translate-y-0.5 items-center justify-center rounded bg-purple-400/25 px-1 text-[10px] font-semibold text-purple-50 hover:bg-purple-400/40"
          >
            {index}
          </button>
        );
      }
      const bold = part.match(/^\*\*([^*]+)\*\*$/);
      if (bold) return <strong key={`${key}-${i}`} className="font-semibold text-white">{bold[1]}</strong>;
      return <span key={`${key}-${i}`}>{part}</span>;
    });
  };

  const blocks: ReactNode[] = [];
  let list: { ordered: boolean; items: string[] } | null = null;
  const flush = () => {
    if (!list) return;
    const Tag = list.ordered ? "ol" : "ul";
    const k = `list-${blocks.length}`;
    blocks.push(
      <Tag key={k} className={cx("my-1 space-y-1 pl-5", list.ordered ? "list-decimal" : "list-disc")}>
        {list.items.map((item, i) => <li key={`${k}-${i}`}>{renderInline(item, `${k}-${i}`)}</li>)}
      </Tag>
    );
    list = null;
  };
  text.split("\n").forEach((raw, idx) => {
    const line = raw.trimEnd();
    const bullet = line.match(/^\s*[-*•]\s+(.*)$/);
    const numbered = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (bullet || numbered) {
      const ordered = Boolean(numbered);
      if (!list || list.ordered !== ordered) {
        flush();
        list = { ordered, items: [] };
      }
      list.items.push((bullet || numbered)![1]);
      return;
    }
    flush();
    if (!line.trim()) {
      blocks.push(<div key={`sp-${idx}`} className="h-2" />);
      return;
    }
    blocks.push(<p key={`p-${idx}`}>{renderInline(line, `p-${idx}`)}</p>);
  });
  flush();
  return <div className="space-y-0.5 break-words text-sm leading-6 text-purple-50/90">{blocks}</div>;
}

// ------------------------------------------------------------------ component

export interface SupportAssistantProps {
  /** Called after a ticket was created (or already existed) from a conversation. */
  onEscalated: (ticketId: string) => void;
  /** Open the manual Create Ticket form. */
  onCreateTicket: () => void;
}

export function SupportAssistant({ onEscalated, onCreateTicket }: SupportAssistantProps) {
  const [status, setStatus] = useState<SupportAIStatus | null>(null);
  const [statusLoading, setStatusLoading] = useState(true);
  const [statusError, setStatusError] = useState<string | null>(null);

  const [conversations, setConversations] = useState<SupportAIConversation[]>([]);
  const [conversation, setConversation] = useState<SupportAIConversation | null>(null);
  const [messages, setMessages] = useState<LocalMessage[]>([]);
  const [conversationLoading, setConversationLoading] = useState(false);

  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [blockingError, setBlockingError] = useState<ChatError | null>(null);
  const [topic, setTopic] = useState(SUGGESTION_TOPICS[0].key);
  const [feedbackPending, setFeedbackPending] = useState<string | null>(null);

  const [article, setArticle] = useState<{ source: SupportAISource; data?: SupportAIArticle; loading: boolean; error?: string } | null>(null);

  const [escalateOpen, setEscalateOpen] = useState(false);
  const [preview, setPreview] = useState<SupportAIEscalationPreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [escalating, setEscalating] = useState(false);
  const [escalation, setEscalation] = useState({ subject: "", note: "", category: "ask_ai" as SupportCategory, includeSummary: true, consent: false });

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);

  const maxChars = status?.max_input_chars || 2000;
  const unavailableReason = status && (!status.enabled || !status.access) ? status.reason || "SUPPORT_AI_NOT_INCLUDED" : null;
  const outOfQuota = Boolean(status?.access && status.remaining_today <= 0);
  const composerDisabled = Boolean(unavailableReason || outOfQuota || blockingError || sending || statusLoading);
  const isEscalated = Boolean(conversation?.escalated_ticket_id);
  const hasExchange = messages.some((m) => m.role === "assistant" && !m.local);
  const lastAssistant = [...messages].reverse().find((m) => m.role === "assistant" && !m.local);

  // ---- loading (read-only requests only: no AI call is made on page load) ----

  const loadStatus = useCallback(async () => {
    try {
      setStatusError(null);
      const data = await supportAiApi.status();
      setStatus(data);
    } catch (err) {
      setStatusError(parseApiError(err).message || "Unable to load the AI Assistant.");
    } finally {
      setStatusLoading(false);
    }
  }, []);

  const loadConversations = useCallback(async () => {
    try {
      setConversations(await supportAiApi.listConversations(20));
    } catch {
      // History is optional; the chat still works without it.
    }
  }, []);

  useEffect(() => {
    loadStatus();
    loadConversations();
  }, [loadStatus, loadConversations]);

  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }, [messages, sending]);

  const openConversation = async (id: string) => {
    if (sending || id === conversation?.id) return;
    try {
      setConversationLoading(true);
      const data = await supportAiApi.getConversation(id);
      setConversation(data);
      setMessages(data.messages || []);
      setBlockingError(null);
    } catch (err) {
      toast.error(parseApiError(err).message || "Unable to open conversation");
    } finally {
      setConversationLoading(false);
    }
  };

  const newConversation = () => {
    if (sending) return;
    setConversation(null);
    setMessages([]);
    setInput("");
    setBlockingError(null);
    inputRef.current?.focus();
  };

  const deleteConversation = async (id: string) => {
    if (!window.confirm("Delete this conversation? This cannot be undone.")) return;
    try {
      await supportAiApi.deleteConversation(id);
      setConversations((prev) => prev.filter((c) => c.id !== id));
      if (conversation?.id === id) newConversation();
      toast.success("Conversation deleted");
    } catch (err) {
      toast.error(parseApiError(err).message || "Unable to delete conversation");
    }
  };

  // ---- sending ----

  /** After a network failure the server may already have stored (and answered) the question. */
  const resyncConversation = async (conversationId: string): Promise<boolean> => {
    try {
      const data = await supportAiApi.getConversation(conversationId);
      const serverMessages = data.messages || [];
      const last = serverMessages[serverMessages.length - 1];
      if (last?.role === "assistant") {
        setConversation(data);
        setMessages(serverMessages);
        return true;
      }
    } catch {
      /* fall through to showing the error */
    }
    return false;
  };

  const send = async (raw: string, replaceLocalId?: string) => {
    const text = raw.trim();
    if (!text || sending) return;
    if (text.length > maxChars) {
      toast.error(`Please keep your question under ${maxChars} characters.`);
      return;
    }
    const localId = replaceLocalId || `local-${Date.now()}`;
    const optimistic: LocalMessage = {
      id: localId,
      conversation_id: conversation?.id || "",
      role: "user",
      content: text,
      sources: [],
      created_at: new Date().toISOString(),
      local: "pending",
    };
    setMessages((prev) => (replaceLocalId ? prev.map((m) => (m.id === localId ? optimistic : m)) : [...prev, optimistic]));
    setInput("");
    setSending(true);

    let conversationId = conversation?.id || null;
    try {
      if (!conversationId) {
        const created = await supportAiApi.createConversation();
        conversationId = created.id;
        setConversation(created);
      }
      const result = await supportAiApi.sendMessage(conversationId, text);
      setConversation(result.conversation);
      setMessages((prev) => [...prev.filter((m) => m.id !== localId), result.user_message, result.assistant_message]);
      setStatus((prev) => (prev ? { ...prev, used_today: prev.used_today + 1, remaining_today: Math.max(0, prev.remaining_today - 1) } : prev));
      loadConversations();
    } catch (err) {
      const error = toChatError(err);
      const noResponse = !parseApiError(err).status;
      if (noResponse && conversationId && (await resyncConversation(conversationId))) {
        loadConversations();
        return;
      }
      if (error.blocking) {
        setBlockingError(error);
        loadStatus();
      }
      if (!error.retryable && !error.blocking) setInput(text); // let the user edit and resend
      setMessages((prev) =>
        error.retryable || error.blocking
          ? prev.map((m) => (m.id === localId ? { ...m, local: "failed", error } : m))
          : prev.filter((m) => m.id !== localId)
      );
      if (!error.retryable) toast.error(error.message);
    } finally {
      setSending(false);
    }
  };

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    send(input);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      send(input);
    }
  };

  // ---- feedback ----

  const giveFeedback = async (message: SupportAIMessage, rating: SupportAIFeedback) => {
    if (!conversation || feedbackPending) return;
    const next = message.feedback === rating ? null : rating;
    setFeedbackPending(message.id);
    setMessages((prev) => prev.map((m) => (m.id === message.id ? { ...m, feedback: next } : m)));
    try {
      await supportAiApi.setFeedback(conversation.id, message.id, next);
      if (next === "helpful") toast.success("Thanks for the feedback!");
    } catch (err) {
      setMessages((prev) => prev.map((m) => (m.id === message.id ? { ...m, feedback: message.feedback } : m)));
      toast.error(parseApiError(err).message || "Unable to save feedback");
    } finally {
      setFeedbackPending(null);
    }
  };

  // ---- sources ----

  const openSource = async (source: SupportAISource) => {
    setArticle({ source, loading: true });
    try {
      const data = await supportAiApi.getArticle(source.id);
      setArticle({ source, data, loading: false });
    } catch (err) {
      setArticle({ source, loading: false, error: parseApiError(err).message || "Unable to load article" });
    }
  };

  // ---- escalation ----

  const startEscalation = async () => {
    if (!conversation || !hasExchange) {
      onCreateTicket();
      return;
    }
    if (conversation.escalated_ticket_id) {
      onEscalated(conversation.escalated_ticket_id);
      return;
    }
    setEscalateOpen(true);
    setPreview(null);
    setPreviewLoading(true);
    setEscalation({ subject: "", note: "", category: "ask_ai", includeSummary: true, consent: false });
    try {
      const data = await supportAiApi.escalationPreview(conversation.id);
      setPreview(data);
      setEscalation((prev) => ({ ...prev, subject: data.suggested_subject }));
    } catch (err) {
      toast.error(parseApiError(err).message || "Unable to prepare the ticket");
      setEscalateOpen(false);
    } finally {
      setPreviewLoading(false);
    }
  };

  const confirmEscalation = async () => {
    if (!conversation || !escalation.consent) return;
    try {
      setEscalating(true);
      const result = await supportAiApi.escalate(conversation.id, {
        consent: true,
        include_transcript: escalation.includeSummary,
        category: escalation.category,
        subject: escalation.subject.trim() || undefined,
        note: escalation.note.trim() || undefined,
      });
      setConversation(result.conversation);
      setConversations((prev) => prev.map((c) => (c.id === result.conversation.id ? { ...c, ...result.conversation } : c)));
      setEscalateOpen(false);
      toast.success(result.created ? "Support ticket created" : "This conversation already has a ticket");
      onEscalated(result.ticket_id);
    } catch (err) {
      toast.error(parseApiError(err).message || "Unable to create the support ticket");
    } finally {
      setEscalating(false);
    }
  };

  // ---- render ----

  const activeTopic = SUGGESTION_TOPICS.find((t) => t.key === topic) || SUGGESTION_TOPICS[0];
  const bannerMessage = blockingError?.message || (unavailableReason ? STATUS_MESSAGES[unavailableReason] || STATUS_MESSAGES.SUPPORT_AI_NOT_INCLUDED : outOfQuota ? STATUS_MESSAGES[status?.reason || "SUPPORT_AI_DAILY_LIMIT"] || STATUS_MESSAGES.SUPPORT_AI_DAILY_LIMIT : null);

  const historyList = (
    <div className="space-y-1.5">
      {conversations.length === 0 ? (
        <p className="px-2 py-3 text-xs text-purple-100/50">Your past conversations will appear here.</p>
      ) : (
        conversations.map((c) => (
          <div
            key={c.id}
            className={cx(
              "group flex items-center gap-2 rounded-xl border px-3 py-2 transition",
              c.id === conversation?.id ? "border-purple-400/40 bg-purple-500/15" : "border-transparent hover:bg-white/5"
            )}
          >
            <button type="button" onClick={() => openConversation(c.id)} className="min-w-0 flex-1 text-left">
              <div className="truncate text-sm text-white">{c.title}</div>
              <div className="flex items-center gap-1.5 text-[11px] text-purple-100/45">
                {c.escalated_ticket_id ? <span className="text-amber-200/80">Ticket created ·</span> : null}
                {formatTime(c.last_message_at)}
              </div>
            </button>
            <button
              type="button"
              onClick={() => deleteConversation(c.id)}
              aria-label="Delete conversation"
              className="rounded-lg p-1 text-purple-100/40 opacity-100 transition hover:bg-white/10 hover:text-rose-200 lg:opacity-0 lg:group-hover:opacity-100"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          </div>
        ))
      )}
    </div>
  );

  return (
    <div className="grid min-w-0 gap-4 lg:grid-cols-[260px_minmax(0,1fr)]">
      {/* History (desktop) */}
      <aside className="hidden min-w-0 flex-col rounded-3xl border border-white/10 bg-white/[0.03] p-3 lg:flex">
        <Button onClick={newConversation} disabled={sending} className="mb-3 w-full rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-95">
          <Plus className="mr-2 h-4 w-4" /> New conversation
        </Button>
        <div className="mb-2 flex items-center gap-2 px-2 text-xs font-semibold uppercase tracking-wide text-purple-100/55">
          <History className="h-3.5 w-3.5" /> Recent
        </div>
        <div className="max-h-[560px] overflow-y-auto pr-1">{historyList}</div>
        <div className="mt-auto rounded-2xl border border-white/10 bg-black/10 p-3 text-[11px] leading-5 text-purple-100/55">
          <ShieldCheck className="mb-1 h-4 w-4 text-emerald-300/80" />
          Answers come only from AlgoAgentX help articles. The assistant can&apos;t see your account or take actions. Conversations are private and deleted after 90 days of inactivity.
        </div>
      </aside>

      {/* Chat */}
      <section className="flex min-h-[min(640px,calc(100dvh-14rem))] min-w-0 flex-col overflow-hidden rounded-3xl border border-white/10 bg-white/[0.03]">
        <header className="flex flex-wrap items-center justify-between gap-3 border-b border-white/10 px-4 py-3 sm:px-5">
          <div className="flex min-w-0 items-center gap-3">
            <div className="rounded-2xl bg-gradient-to-br from-brand-purple to-brand-violet p-2.5 text-white shadow-lg">
              <Bot className="h-5 w-5" />
            </div>
            <div className="min-w-0">
              <h2 className="truncate text-base font-semibold text-white sm:text-lg">{conversation?.title || "AlgoAgentX Support Assistant"}</h2>
              <p className="text-xs text-purple-100/60">
                {statusLoading
                  ? "Checking availability…"
                  : status?.access
                    ? `${status.remaining_today} of ${status.daily_limit} questions left today`
                    : "Instant answers from our help articles"}
              </p>
            </div>
          </div>
          <div className="flex w-full items-center gap-2 sm:w-auto">
            <Button variant="outline" onClick={newConversation} disabled={sending} className="border-white/15 bg-white/5 text-white hover:bg-white/10 hover:text-white lg:hidden">
              <Plus className="h-4 w-4" />
              <span className="sr-only">New conversation</span>
            </Button>
            <Button
              onClick={startEscalation}
              disabled={sending}
              className={cx(
                "flex-1 rounded-xl sm:flex-none",
                isEscalated ? "bg-amber-500/20 text-amber-50 hover:bg-amber-500/30" : "bg-white/10 text-white hover:bg-white/20"
              )}
            >
              {isEscalated ? <ArrowUpRight className="mr-2 h-4 w-4" /> : <Headset className="mr-2 h-4 w-4" />}
              {isEscalated ? "View ticket" : "Create support ticket"}
            </Button>
          </div>
          {conversations.length > 0 ? (
            <select
              aria-label="Past conversations"
              value={conversation?.id || ""}
              onChange={(e) => (e.target.value ? openConversation(e.target.value) : newConversation())}
              className="h-10 w-full rounded-xl border border-white/10 bg-white/10 px-3 text-sm text-white outline-none lg:hidden"
            >
              <option className="bg-slate-950" value="">New conversation</option>
              {conversations.map((c) => (
                <option className="bg-slate-950" key={c.id} value={c.id}>{c.title}</option>
              ))}
            </select>
          ) : null}
        </header>

        <div ref={scrollRef} className="min-h-0 flex-1 space-y-4 overflow-y-auto px-3 py-4 sm:px-5" aria-live="polite">
          {conversationLoading ? (
            <div className="flex h-full items-center justify-center py-16 text-purple-100/70">
              <Loader2 className="mr-2 h-5 w-5 animate-spin" /> Loading conversation…
            </div>
          ) : messages.length === 0 ? (
            <div className="mx-auto max-w-2xl py-4 sm:py-8">
              <div className="text-center">
                <div className="mx-auto mb-4 flex h-14 w-14 items-center justify-center rounded-2xl bg-gradient-to-br from-brand-purple to-brand-violet text-white shadow-lg">
                  <Sparkles className="h-7 w-7" />
                </div>
                <h3 className="text-xl font-semibold text-white sm:text-2xl">How can we help?</h3>
                <p className="mx-auto mt-2 max-w-md text-sm text-purple-100/65">
                  Get instant answers about strategies, backtests, brokers, credits and live trading. If the assistant can&apos;t solve it, hand it to our support team in one click.
                </p>
              </div>
              <div className="mt-6 flex gap-2 overflow-x-auto pb-1 sm:flex-wrap sm:justify-center">
                {SUGGESTION_TOPICS.map((t) => {
                  const Icon = t.icon;
                  return (
                    <button
                      key={t.key}
                      type="button"
                      onClick={() => setTopic(t.key)}
                      className={cx(
                        "inline-flex shrink-0 items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium transition",
                        t.key === topic ? "border-purple-400/50 bg-purple-500/20 text-white" : "border-white/10 bg-white/5 text-purple-100/75 hover:bg-white/10"
                      )}
                    >
                      <Icon className="h-3.5 w-3.5" /> {t.label}
                    </button>
                  );
                })}
              </div>
              <div className="mt-4 grid gap-2 sm:grid-cols-3">
                {activeTopic.questions.map((q) => (
                  <button
                    key={q}
                    type="button"
                    disabled={composerDisabled}
                    onClick={() => send(q)}
                    className="group rounded-2xl border border-white/10 bg-white/5 p-3 text-left text-sm text-purple-50/90 transition hover:border-purple-400/40 hover:bg-purple-500/10 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    {q}
                    <Send className="mt-2 h-3.5 w-3.5 text-purple-300/60 transition group-hover:text-purple-200" />
                  </button>
                ))}
              </div>
            </div>
          ) : (
            messages.map((m) => {
              const isUser = m.role === "user";
              const isLatestAssistant = lastAssistant?.id === m.id;
              return (
                <div key={m.id} className={cx("flex gap-2.5", isUser ? "justify-end" : "justify-start")}>
                  {!isUser && (
                    <div className="mt-1 hidden h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-brand-purple to-brand-violet text-white sm:flex">
                      <Bot className="h-4 w-4" />
                    </div>
                  )}
                  <div className={cx("min-w-0 max-w-[88%] sm:max-w-[78%]", isUser && "flex flex-col items-end")}>
                    <div
                      className={cx(
                        "rounded-2xl border px-4 py-3 shadow-lg",
                        isUser
                          ? "rounded-br-md border-purple-400/30 bg-gradient-to-br from-purple-500/30 to-violet-500/20"
                          : "rounded-bl-md border-white/10 bg-white/[0.06]",
                        m.local === "failed" && "border-rose-400/40"
                      )}
                    >
                      {isUser ? (
                        <p className="whitespace-pre-wrap break-words text-sm leading-6 text-white">{m.content}</p>
                      ) : (
                        <AnswerText text={m.content} sources={m.sources || []} onCitation={openSource} />
                      )}

                      {!isUser && m.sources?.length > 0 && (
                        <div className="mt-3 border-t border-white/10 pt-2.5">
                          <div className="mb-1.5 flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-purple-100/50">
                            <BookOpen className="h-3.5 w-3.5" /> {m.outcome === "answered" ? "Sources" : "Related articles"}
                          </div>
                          <div className="flex flex-wrap gap-1.5">
                            {m.sources.map((s, i) => (
                              <button
                                key={s.id}
                                type="button"
                                onClick={() => openSource(s)}
                                className="inline-flex max-w-full items-center gap-1.5 rounded-lg border border-white/10 bg-black/20 px-2 py-1 text-left text-xs text-purple-100/85 transition hover:border-purple-400/40 hover:bg-purple-500/10"
                              >
                                {m.outcome === "answered" && <span className="font-semibold text-purple-200">{i + 1}</span>}
                                <span className="truncate">{s.title}</span>
                              </button>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>

                    <div className={cx("mt-1 flex flex-wrap items-center gap-2 px-1 text-[11px] text-purple-100/45", isUser && "justify-end")}>
                      {isUser && <User className="h-3 w-3" />}
                      {m.local === "pending" ? <span>Sending…</span> : <span>{formatTime(m.created_at)}</span>}
                      {!isUser && !m.local && (
                        <span className="flex items-center gap-1">
                          <span className="mr-0.5 hidden sm:inline">Helpful?</span>
                          {(["helpful", "not_helpful"] as SupportAIFeedback[]).map((rating) => {
                            const Icon = rating === "helpful" ? ThumbsUp : ThumbsDown;
                            const active = m.feedback === rating;
                            return (
                              <button
                                key={rating}
                                type="button"
                                aria-label={rating === "helpful" ? "Helpful" : "Not helpful"}
                                aria-pressed={active}
                                disabled={feedbackPending === m.id}
                                onClick={() => giveFeedback(m, rating)}
                                className={cx(
                                  "rounded-md p-1 transition hover:bg-white/10",
                                  active ? (rating === "helpful" ? "text-emerald-300" : "text-rose-300") : "text-purple-100/45 hover:text-white"
                                )}
                              >
                                <Icon className="h-3.5 w-3.5" />
                              </button>
                            );
                          })}
                        </span>
                      )}
                    </div>

                    {m.local === "failed" && m.error && (
                      <div className="mt-1 flex flex-wrap items-center justify-end gap-2 text-xs text-rose-200">
                        <AlertCircle className="h-3.5 w-3.5" /> {m.error.message}
                        {m.error.retryable && (
                          <button type="button" disabled={sending} onClick={() => send(m.content, m.id)} className="inline-flex items-center gap-1 rounded-lg bg-white/10 px-2 py-1 text-white hover:bg-white/20 disabled:opacity-50">
                            <RefreshCcw className="h-3 w-3" /> Retry
                          </button>
                        )}
                        <button type="button" onClick={() => setMessages((prev) => prev.filter((x) => x.id !== m.id))} className="text-rose-100/70 underline-offset-2 hover:underline">
                          Dismiss
                        </button>
                      </div>
                    )}

                    {!isUser && isLatestAssistant && !isEscalated && (m.escalation_suggested || m.feedback === "not_helpful") && (
                      <div className="mt-2 flex flex-col gap-2 rounded-2xl border border-amber-400/25 bg-amber-500/10 p-3 text-sm text-amber-50 sm:flex-row sm:items-center sm:justify-between">
                        <span>{m.feedback === "not_helpful" ? "Sorry that didn't help. Want our support team to take a look?" : "Need a person to look into this?"}</span>
                        <Button size="sm" onClick={startEscalation} className="shrink-0 rounded-xl bg-amber-400/90 text-slate-950 hover:bg-amber-300">
                          <Headset className="mr-1.5 h-4 w-4" /> Create support ticket
                        </Button>
                      </div>
                    )}
                  </div>
                </div>
              );
            })
          )}

          {sending && (
            <div className="flex gap-2.5">
              <div className="mt-1 hidden h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-brand-purple to-brand-violet text-white sm:flex">
                <Bot className="h-4 w-4" />
              </div>
              <div className="rounded-2xl rounded-bl-md border border-white/10 bg-white/[0.06] px-4 py-3" role="status">
                <span className="sr-only">Assistant is typing</span>
                <span className="flex gap-1">
                  {[0, 150, 300].map((delay) => (
                    <span key={delay} className="h-2 w-2 animate-bounce rounded-full bg-purple-200/70" style={{ animationDelay: `${delay}ms` }} />
                  ))}
                </span>
              </div>
            </div>
          )}
        </div>

        {isEscalated && (
          <div className="mx-3 mb-2 flex flex-col gap-2 rounded-2xl border border-amber-400/25 bg-amber-500/10 px-4 py-2.5 text-sm text-amber-50 sm:mx-5 sm:flex-row sm:items-center sm:justify-between">
            <span>A support ticket was created from this conversation.</span>
            <button type="button" onClick={() => onEscalated(conversation!.escalated_ticket_id!)} className="inline-flex items-center gap-1 font-medium text-amber-100 hover:text-white">
              Open ticket <ArrowUpRight className="h-4 w-4" />
            </button>
          </div>
        )}

        {(bannerMessage || statusError) && (
          <div className="mx-3 mb-2 flex flex-col gap-2 rounded-2xl border border-white/10 bg-white/5 px-4 py-3 text-sm text-purple-50/90 sm:mx-5 sm:flex-row sm:items-center sm:justify-between">
            <span className="flex items-start gap-2">
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-amber-300" />
              {statusError ? `${statusError} You can still create a support ticket.` : bannerMessage}
            </span>
            <div className="flex shrink-0 gap-2">
              {statusError && (
                <Button size="sm" variant="outline" onClick={() => { setStatusLoading(true); loadStatus(); }} className="border-white/15 bg-white/5 text-white hover:bg-white/10 hover:text-white">
                  <RefreshCcw className="mr-1.5 h-3.5 w-3.5" /> Retry
                </Button>
              )}
              <Button size="sm" onClick={onCreateTicket} className="rounded-xl bg-white/10 text-white hover:bg-white/20">
                <MessageSquarePlus className="mr-1.5 h-4 w-4" /> Create ticket
              </Button>
            </div>
          </div>
        )}

        <form onSubmit={onSubmit} className="border-t border-white/10 p-3 sm:p-4">
          <div className="flex items-end gap-2 rounded-2xl border border-white/10 bg-white/10 p-2 focus-within:border-purple-400/50">
            <Textarea
              ref={inputRef}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={onKeyDown}
              disabled={composerDisabled && !sending}
              maxLength={maxChars}
              rows={1}
              placeholder={composerDisabled && !sending && !statusLoading ? "The AI Assistant is unavailable right now" : "Ask about strategies, backtests, brokers, credits…"}
              aria-label="Message the support assistant"
              className="max-h-40 min-h-[44px] flex-1 resize-none border-0 bg-transparent text-white shadow-none placeholder:text-purple-100/45 focus-visible:ring-0"
            />
            <Button
              type="submit"
              disabled={composerDisabled || !input.trim()}
              aria-label="Send message"
              className="h-11 w-11 shrink-0 rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet p-0 text-white hover:opacity-95"
            >
              {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
            </Button>
          </div>
          <div className="mt-1.5 flex items-center justify-between gap-3 px-1 text-[11px] text-purple-100/45">
            <span>Enter to send · Shift+Enter for a new line · Never share passwords, codes or card numbers.</span>
            {input.length > maxChars * 0.8 && <span className={cx(input.length >= maxChars && "text-rose-300")}>{input.length}/{maxChars}</span>}
          </div>
        </form>
      </section>

      {/* Source article */}
      <Dialog open={Boolean(article)} onOpenChange={(open) => !open && setArticle(null)}>
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle className="pr-8 text-white">{article?.source.title}</DialogTitle>
            <DialogDescription className="text-purple-100/60">AlgoAgentX help article</DialogDescription>
          </DialogHeader>
          {article?.loading ? (
            <div className="flex items-center justify-center py-10 text-purple-100/70"><Loader2 className="mr-2 h-4 w-4 animate-spin" /> Loading…</div>
          ) : article?.error ? (
            <p className="text-sm text-rose-200">{article.error}</p>
          ) : (
            <div className="max-h-[55dvh] overflow-y-auto whitespace-pre-wrap rounded-xl border border-white/10 bg-black/20 p-4 text-sm leading-6 text-purple-50/90">{article?.data?.body}</div>
          )}
          {article?.source.url && isInternalUrl(article.source.url) && (
            <DialogFooter>
              <a
                href={article.source.url}
                target={article.source.url.startsWith("/guides/") ? "_blank" : undefined}
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5 text-sm font-medium text-purple-200 hover:text-white"
              >
                Open page <ExternalLink className="h-4 w-4" />
              </a>
            </DialogFooter>
          )}
        </DialogContent>
      </Dialog>

      {/* Escalation confirmation */}
      <Dialog open={escalateOpen} onOpenChange={(open) => !escalating && setEscalateOpen(open)}>
        <DialogContent className="max-w-xl">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-white"><Headset className="h-5 w-5 text-purple-300" /> Create a support ticket</DialogTitle>
            <DialogDescription className="text-purple-100/65">
              Our support team will follow up in My Tickets. Please review what will be shared.
            </DialogDescription>
          </DialogHeader>

          {previewLoading ? (
            <div className="flex items-center justify-center py-10 text-purple-100/70"><Loader2 className="mr-2 h-4 w-4 animate-spin" /> Preparing summary…</div>
          ) : preview ? (
            <div className="space-y-3">
              <label className="block text-xs font-medium text-purple-100/70">
                Subject
                <Input
                  value={escalation.subject}
                  maxLength={255}
                  onChange={(e) => setEscalation((p) => ({ ...p, subject: e.target.value }))}
                  className="mt-1 border-white/10 bg-white/10 text-white"
                />
              </label>
              <label className="block text-xs font-medium text-purple-100/70">
                Category
                <select
                  value={escalation.category}
                  onChange={(e) => setEscalation((p) => ({ ...p, category: e.target.value as SupportCategory }))}
                  className="mt-1 h-10 w-full rounded-xl border border-white/10 bg-white/10 px-3 text-sm text-white outline-none"
                >
                  {ESCALATION_CATEGORIES.map((c) => <option className="bg-slate-950" key={c.value} value={c.value}>{c.label}</option>)}
                </select>
              </label>
              <label className="block text-xs font-medium text-purple-100/70">
                Anything else we should know? (optional)
                <Textarea
                  value={escalation.note}
                  maxLength={maxChars}
                  onChange={(e) => setEscalation((p) => ({ ...p, note: e.target.value }))}
                  placeholder="Steps you tried, error messages, page names…"
                  className="mt-1 min-h-20 border-white/10 bg-white/10 text-white placeholder:text-purple-100/40"
                />
              </label>

              <div className="rounded-xl border border-white/10 bg-black/20 p-3">
                <label className="flex items-center gap-2 text-sm text-white">
                  <input
                    type="checkbox"
                    checked={escalation.includeSummary}
                    onChange={(e) => setEscalation((p) => ({ ...p, includeSummary: e.target.checked }))}
                    className="h-4 w-4 accent-purple-500"
                  />
                  Include this conversation summary
                </label>
                {escalation.includeSummary && (
                  <pre className="mt-2 max-h-40 overflow-y-auto whitespace-pre-wrap break-words font-sans text-xs leading-5 text-purple-100/70">{preview.summary}</pre>
                )}
              </div>

              <p className="text-xs text-purple-100/55">Need to attach screenshots or files? Add them by replying to the ticket once it&apos;s created.</p>

              <label className="flex items-start gap-2 rounded-xl border border-purple-400/25 bg-purple-500/10 p-3 text-sm text-white">
                <input
                  type="checkbox"
                  checked={escalation.consent}
                  onChange={(e) => setEscalation((p) => ({ ...p, consent: e.target.checked }))}
                  className="mt-0.5 h-4 w-4 accent-purple-500"
                />
                <span>I agree to share {escalation.includeSummary ? "this summary and my note" : "my note"} with the AlgoAgentX support team.</span>
              </label>
            </div>
          ) : null}

          <DialogFooter className="gap-2 sm:gap-2">
            <Button variant="outline" onClick={() => setEscalateOpen(false)} disabled={escalating} className="border-white/15 bg-white/5 text-white hover:bg-white/10 hover:text-white">
              Cancel
            </Button>
            <Button
              onClick={confirmEscalation}
              disabled={!preview || !escalation.consent || escalating}
              className="rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-95"
            >
              {escalating ? <><Loader2 className="mr-2 h-4 w-4 animate-spin" /> Creating…</> : "Create ticket"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

export default SupportAssistant;

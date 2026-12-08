"use client";

import { ChangeEvent, KeyboardEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertCircle,
  ArrowLeft,
  BookmarkPlus,
  Clipboard,
  Clock3,
  FileText,
  Hash,
  Loader2,
  Lock,
  MessageCircle,
  MessageSquareText,
  PanelRightClose,
  PanelRightOpen,
  Paperclip,
  RefreshCcw,
  Send,
  ShieldCheck,
  Sparkles,
  StickyNote,
  Trash2,
  UserRound,
  X,
} from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Textarea } from "@/components/ui/textarea";
import {
  AdminInternalNote,
  AdminSupportAssignee,
  AdminTicketEvent,
  supportApi,
  SupportCategory,
  SupportMessage,
  SupportPriority,
  SupportStatus,
  SupportTicket,
} from "@/lib/api/support";
import { parseApiDateTime } from "@/lib/timezone";
import type { CopilotStatus } from "@/lib/api/admin-copilot";
import { aiQualityApi } from "@/lib/api/admin-kb";
import { draftWasEdited } from "@/components/admin/kb/kb-logic";
import { AttachmentChips } from "./AttachmentChips";
import { CopilotPanel } from "./CopilotPanel";
import { mergeIntoComposer } from "./copilot-logic";
import { CustomerPanel } from "./CustomerPanel";
import {
  CATEGORY_OPTIONS,
  categoryLabel,
  ConfirmDialog,
  cx,
  errorMessage,
  FieldSelect,
  formatDate,
  formatDuration,
  labelize,
  Pill,
  PRIORITY_OPTIONS,
  PriorityPill,
  relativeTime,
  sinceMs,
  STATUS_OPTIONS,
  StatusPill,
  waitTone,
} from "./shared";
import { BUILT_IN_TEMPLATES, fillTemplate, ReplyTemplate, useCustomTemplates } from "./templates";

const ALLOWED_ACCEPT = ".jpg,.jpeg,.png,.webp,.pdf,.txt,.csv,.xlsx,.docx,.zip";
const MAX_FILE_BYTES = 10 * 1024 * 1024;
const NOTE_MAX_CHARS = 5000;

type TimelineFilter = "all" | "messages" | "notes" | "activity";
type ComposerMode = "reply" | "note";

type TimelineItem =
  | { kind: "message"; id: string; at: number; message: SupportMessage }
  | { kind: "note"; id: string; at: number; note: AdminInternalNote }
  | { kind: "event"; id: string; at: number; event: AdminTicketEvent };

// Events that duplicate a visible message/note in the combined view.
const MESSAGE_EVENTS = new Set(["user_reply", "admin_reply", "note_added"]);

type Confirm =
  | { kind: "unassign" }
  | { kind: "status"; status: SupportStatus }
  | { kind: "send-close" }
  | { kind: "delete-template"; template: ReplyTemplate }
  | { kind: "classify"; changes: { category?: string; priority?: string } }
  | null;

const ts = (value?: string | null) => parseApiDateTime(value)?.getTime() ?? 0;

export interface TicketWorkspaceProps {
  ticketId: string;
  assignees: AdminSupportAssignee[];
  /** Increments to trigger a silent background refresh (composer is preserved). */
  refreshKey: number;
  /** Called after any change so the inbox list and queue counts can refresh. */
  onChanged: () => void;
  onBack?: () => void;
  onOpenTicket: (ticketId: string) => void;
  /** AI Copilot availability (loaded once by the page; never triggers an AI request). */
  copilotStatus?: CopilotStatus | null;
  onCopilotUsed?: () => void;
}

export function TicketWorkspace({ ticketId, assignees, refreshKey, onChanged, onBack, onOpenTicket, copilotStatus = null, onCopilotUsed }: TicketWorkspaceProps) {
  const [ticket, setTicket] = useState<SupportTicket | null>(null);
  const [notes, setNotes] = useState<AdminInternalNote[]>([]);
  const [events, setEvents] = useState<AdminTicketEvent[]>([]);
  const [sideErrors, setSideErrors] = useState<{ notes?: boolean; activity?: boolean }>({});
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [filter, setFilter] = useState<TimelineFilter>("all");
  const [mode, setMode] = useState<ComposerMode>("reply");
  const [replyText, setReplyText] = useState("");
  const [noteText, setNoteText] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [replyStatus, setReplyStatus] = useState<SupportStatus>("waiting_user");
  const [confirm, setConfirm] = useState<Confirm>(null);
  const [customerOpen, setCustomerOpen] = useState(false); // sheet (< 2xl)
  const [customerDocked, setCustomerDocked] = useState(true); // docked column (2xl+)
  const [sidePanel, setSidePanel] = useState<"copilot" | "customer">("copilot"); // docked column tab
  const [copilotOpen, setCopilotOpen] = useState(false); // sheet (< 2xl)
  const composerRef = useRef<HTMLTextAreaElement | null>(null);
  const [templatesOpen, setTemplatesOpen] = useState(false);
  const [newTemplateTitle, setNewTemplateTitle] = useState("");
  const [now, setNow] = useState(() => Date.now());

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const timelineEndRef = useRef<HTMLDivElement | null>(null);
  const requestRef = useRef(0);
  const lastCountRef = useRef(0);
  const custom = useCustomTemplates();

  const me = useMemo(() => assignees.find((a) => a.is_me), [assignees]);

  const load = useCallback(
    async (silent = false) => {
      const requestId = ++requestRef.current;
      if (silent) setRefreshing(true);
      else {
        setLoading(true);
        setError(null);
      }
      try {
        const [detail, notesResult, activityResult] = await Promise.all([
          supportApi.adminGet(ticketId),
          supportApi.adminNotes(ticketId).then((v) => ({ ok: true as const, v }), () => ({ ok: false as const })),
          supportApi.adminActivity(ticketId).then((v) => ({ ok: true as const, v }), () => ({ ok: false as const })),
        ]);
        if (requestId !== requestRef.current) return;
        setTicket(detail);
        if (notesResult.ok) setNotes(notesResult.v);
        if (activityResult.ok) setEvents(activityResult.v);
        setSideErrors({ notes: !notesResult.ok, activity: !activityResult.ok });
        setError(null);
        setNow(Date.now());
      } catch (err) {
        if (requestId !== requestRef.current) return;
        // A failed silent refresh keeps the current view; only surface errors on explicit loads.
        if (!silent) setError(errorMessage(err, "Failed to load ticket"));
      } finally {
        if (requestId === requestRef.current) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [ticketId],
  );

  // New ticket selected: reset everything.
  useEffect(() => {
    setTicket(null);
    setNotes([]);
    setEvents([]);
    setReplyText("");
    setNoteText("");
    setFiles([]);
    setReplyStatus("waiting_user");
    setMode("reply");
    setFilter("all");
    lastCountRef.current = 0;
    load(false);
  }, [load]);

  // Background refresh from the page (keeps composer contents).
  const seenRefreshKey = useRef(refreshKey);
  useEffect(() => {
    if (refreshKey === seenRefreshKey.current) return;
    seenRefreshKey.current = refreshKey;
    load(true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshKey]);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);

  const messages: SupportMessage[] = useMemo(() => {
    if (!ticket) return [];
    if (ticket.messages?.length) return ticket.messages;
    return [
      {
        id: `${ticket.id}-root`,
        ticket_id: ticket.id,
        sender_role: "user",
        message: ticket.message,
        created_at: ticket.created_at,
        attachments: ticket.attachments,
      },
    ];
  }, [ticket]);

  const timeline = useMemo<TimelineItem[]>(() => {
    const items: TimelineItem[] = [];
    if (filter === "all" || filter === "messages") {
      messages.forEach((message) => items.push({ kind: "message", id: `m-${message.id}`, at: ts(message.created_at), message }));
    }
    if (filter === "all" || filter === "notes") {
      notes.forEach((note) => items.push({ kind: "note", id: `n-${note.id}`, at: ts(note.created_at), note }));
    }
    if (filter === "all" || filter === "activity") {
      events.forEach((event) => {
        if (filter === "all" && (MESSAGE_EVENTS.has(event.event_type) || event.event_type === "created")) return;
        items.push({ kind: "event", id: `e-${event.id}`, at: ts(event.created_at), event });
      });
    }
    // Stable chronological order; at equal timestamps show messages before notes before events.
    const rank = { message: 0, note: 1, event: 2 } as const;
    return items.sort((a, b) => a.at - b.at || rank[a.kind] - rank[b.kind]);
  }, [events, filter, messages, notes]);

  // Scroll to newest on first load and when new items arrive.
  useEffect(() => {
    if (!timeline.length) return;
    if (timeline.length !== lastCountRef.current) {
      timelineEndRef.current?.scrollIntoView({ block: "end" });
      lastCountRef.current = timeline.length;
    }
  }, [timeline.length]);

  const assigneeName = useCallback(
    (id?: string | null) => {
      if (!id) return "Unassigned";
      const match = assignees.find((a) => a.id === id);
      if (match) return match.is_me ? `${match.name || match.email} (you)` : match.name || match.email;
      if (ticket?.assigned_admin_id === id) return ticket.assigned_admin_name || ticket.assigned_admin_email || "Another admin";
      return "Another admin";
    },
    [assignees, ticket],
  );

  const describeEvent = (event: AdminTicketEvent) => {
    const actor = event.actor_name || labelize(event.actor_role);
    const from = event.from_value;
    const to = event.to_value;
    switch (event.event_type) {
      case "created":
        return `${actor} opened the ticket${to ? ` in ${categoryLabel(to)}` : ""}`;
      case "user_reply":
        return `${actor} replied`;
      case "admin_reply":
        return `${actor} replied to the customer`;
      case "note_added":
        return `${actor} added an internal note`;
      case "status_changed":
        return `${actor} changed status${from ? ` from ${labelize(from)}` : ""} to ${labelize(to)}`;
      case "priority_changed":
        return `${actor} changed priority${from ? ` from ${labelize(from)}` : ""} to ${labelize(to)}`;
      case "category_changed":
        return `${actor} changed category${from ? ` from ${categoryLabel(from)}` : ""} to ${categoryLabel(to)}`;
      case "assigned":
        return `${actor} assigned the ticket to ${assigneeName(to)}`;
      case "unassigned":
        return `${actor} unassigned the ticket`;
      case "closed_by_user":
        return `${actor} closed the ticket`;
      case "reopened":
        return `${actor} reopened the ticket by replying`;
      default:
        return `${actor}: ${labelize(event.event_type)}`;
    }
  };

  // ---- actions -------------------------------------------------------------

  const run = async (key: string, action: () => Promise<unknown>, success: string) => {
    setBusy(key);
    try {
      await action();
      toast.success(success);
      await load(true);
      onChanged();
      return true;
    } catch (err) {
      toast.error(errorMessage(err, "Action failed"));
      return false;
    } finally {
      setBusy(null);
    }
  };

  const changeAssignee = (value: string) => {
    if (!ticket || value === (ticket.assigned_admin_id || "")) return;
    if (!value) return setConfirm({ kind: "unassign" });
    const target = assignees.find((a) => a.id === value);
    run("assign", () => supportApi.adminAssign(ticket.id, value), target?.is_me ? "Assigned to you" : `Assigned to ${target?.name || target?.email || "admin"}`);
  };

  const assignToMe = () => ticket && run("assign", () => supportApi.adminAssign(ticket.id), "Assigned to you");

  const update = (payload: { status?: SupportStatus; priority?: SupportPriority; category?: SupportCategory }) =>
    ticket && run("update", () => supportApi.adminUpdate(ticket.id, payload), "Ticket updated");

  const changeStatus = (status: SupportStatus) => {
    if (!ticket || status === ticket.status) return;
    if (status === "closed") return setConfirm({ kind: "status", status });
    update({ status });
  };

  const onFilesSelected = (event: ChangeEvent<HTMLInputElement>) => {
    const valid: File[] = [];
    Array.from(event.target.files || []).forEach((file) => {
      if (file.size > MAX_FILE_BYTES) toast.error(`${file.name} is larger than 10MB`);
      else valid.push(file);
    });
    setFiles((prev) => [...prev, ...valid]);
    event.target.value = "";
  };

  const sendReply = async (confirmed = false) => {
    if (!ticket) return;
    if (!replyText.trim() && files.length === 0) {
      toast.error("Write a reply or attach a file first");
      return;
    }
    if (replyStatus === "closed" && !confirmed) return setConfirm({ kind: "send-close" });
    const sentText = replyText.trim();
    const ok = await run("reply", () => supportApi.adminReply(ticket.id, sentText, files, replyStatus), "Reply sent to customer");
    if (ok) {
      // AS-4 quality metric: was a Copilot draft sent, and was it edited first? (best effort, never blocks)
      const inserted = copilotDraftRef.current;
      if (inserted && inserted.ticketId === ticket.id) {
        aiQualityApi.outcome(inserted.usageId, "sent", draftWasEdited(inserted.text, sentText)).catch(() => undefined);
      }
      copilotDraftRef.current = null;
      setReplyText("");
      setFiles([]);
      setReplyStatus("waiting_user");
    }
  };

  const addNote = async () => {
    if (!ticket || !noteText.trim()) return;
    const ok = await run("note", () => supportApi.adminAddNote(ticket.id, noteText.trim()), "Internal note added");
    if (ok) setNoteText("");
  };

  const submit = () => (mode === "reply" ? sendReply() : addNote());

  const onComposerKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      if (!busy) submit();
    }
  };

  const insertTemplate = (template: ReplyTemplate) => {
    if (!ticket) return;
    const text = fillTemplate(template.body, {
      customer_name: ticket.user_name || undefined,
      ticket_subject: ticket.subject,
      admin_name: me?.name || undefined,
    });
    const setter = mode === "reply" ? setReplyText : setNoteText;
    setter((prev) => (prev.trim() ? `${prev.replace(/\s+$/, "")}\n\n${text}` : text));
    setTemplatesOpen(false);
  };

  const saveTemplate = () => {
    const body = replyText.trim();
    const title = newTemplateTitle.trim();
    if (!title || !body) {
      toast.error("Add a title and write the reply text first");
      return;
    }
    custom.add(title, body);
    setNewTemplateTitle("");
    toast.success("Template saved in this browser");
  };

  const copySummary = async () => {
    if (!ticket) return;
    // Customer-visible conversation only: internal notes are never included.
    const lines = [
      `Ticket: ${ticket.subject}`,
      `ID: ${ticket.id}`,
      `Customer: ${ticket.user_name ? `${ticket.user_name} <${ticket.user_email || ""}>` : ticket.user_email || ticket.user_id}`,
      `Status: ${labelize(ticket.status)} · Priority: ${labelize(ticket.priority)} · Category: ${categoryLabel(ticket.category)}`,
      `Assigned: ${ticket.assigned_admin_id ? assigneeName(ticket.assigned_admin_id) : "Unassigned"}`,
      `Created: ${formatDate(ticket.created_at)}`,
      "",
      "Conversation:",
      ...messages.map((m) => {
        const who = m.sender_role === "admin" ? `Support${m.sender_name ? ` (${m.sender_name})` : ""}` : m.sender_role === "system" ? "System" : "Customer";
        const files = m.attachments?.length ? ` [${m.attachments.length} attachment(s)]` : "";
        const body = m.message.length > 600 ? `${m.message.slice(0, 600)}…` : m.message;
        return `- ${formatDate(m.created_at)} · ${who}: ${body}${files}`;
      }),
    ];
    try {
      await navigator.clipboard.writeText(lines.join("\n"));
      toast.success("Summary copied (internal notes excluded)");
    } catch {
      toast.error("Clipboard is not available in this browser");
    }
  };

  // ---- AI Copilot hand-off: AI output only ever lands in the composers or a confirm dialog ----

  const focusComposer = () => window.setTimeout(() => composerRef.current?.focus(), 50);

  /** Last Copilot draft placed in the composer (for the sent/edited quality metric only). */
  const copilotDraftRef = useRef<{ usageId: string; ticketId: string; text: string } | null>(null);

  const insertReplyFromCopilot = (text: string, insertMode: "replace" | "append", usageId?: string) => {
    if (usageId && ticket) copilotDraftRef.current = { usageId, ticketId: ticket.id, text };
    setMode("reply");
    setReplyText((prev) => mergeIntoComposer(prev, text, insertMode));
    setCopilotOpen(false);
    toast.success("Draft placed in the reply composer. Review it, then click Send reply.");
    focusComposer();
  };

  const insertNoteFromCopilot = (text: string) => {
    setMode("note");
    setNoteText((prev) => mergeIntoComposer(prev, text, "append").slice(0, NOTE_MAX_CHARS));
    setCopilotOpen(false);
    toast.success("Placed in the internal-note composer. Click Add note to save it.");
    focusComposer();
  };

  const applyClassificationFromCopilot = (changes: { category?: string; priority?: string }) => {
    if (!Object.keys(changes).length) return;
    setCopilotOpen(false);
    setConfirm({ kind: "classify", changes });
  };

  const onConfirm = async () => {
    if (!confirm || !ticket) return;
    if (confirm.kind === "classify") {
      await update(confirm.changes as { category?: SupportCategory; priority?: SupportPriority });
      setConfirm(null);
      return;
    }
    if (confirm.kind === "unassign") {
      await run("assign", () => supportApi.adminAssign(ticket.id, null, { unassign: true }), "Ticket unassigned");
    } else if (confirm.kind === "status") {
      await update({ status: confirm.status });
    } else if (confirm.kind === "send-close") {
      setConfirm(null);
      await sendReply(true);
      return;
    } else if (confirm.kind === "delete-template") {
      custom.remove(confirm.template.id);
      toast.success("Template deleted");
    }
    setConfirm(null);
  };

  // ---- render --------------------------------------------------------------

  if (loading && !ticket) {
    return (
      <div className="flex h-full min-h-[480px] items-center justify-center text-purple-100/75">
        <Loader2 className="mr-3 h-6 w-6 animate-spin" /> Loading ticket…
      </div>
    );
  }

  if (error || !ticket) {
    return (
      <div className="flex h-full min-h-[480px] flex-col items-center justify-center p-6 text-center text-rose-100">
        <AlertCircle className="mb-3 h-10 w-10" />
        <p>{error || "Ticket not found"}</p>
        <div className="mt-4 flex gap-2">
          {onBack && (
            <Button onClick={onBack} className="rounded-xl border border-white/10 bg-white/10 text-white hover:bg-white/15">
              Back
            </Button>
          )}
          <Button onClick={() => load(false)} className="rounded-xl bg-white/10 text-white hover:bg-white/15">
            Retry
          </Button>
        </div>
      </div>
    );
  }

  const isDone = ticket.status === "resolved" || ticket.status === "closed";
  const isMine = Boolean(me && ticket.assigned_admin_id === me.id);
  const firstResponseMs = ticket.first_admin_reply_at ? ts(ticket.first_admin_reply_at) - ts(ticket.created_at) : null;
  const waitingSince = ticket.waiting_on === "admin" ? ticket.last_reply_at || ticket.created_at : null;
  const waitingMs = !isDone && waitingSince ? sinceMs(waitingSince, now) : null;
  const assigneeKnown = !ticket.assigned_admin_id || assignees.some((a) => a.id === ticket.assigned_admin_id);
  const customerName = ticket.user_name || ticket.user_email || "Customer";
  const composerText = mode === "reply" ? replyText : noteText;
  const canSubmit = mode === "reply" ? Boolean(replyText.trim() || files.length) : Boolean(noteText.trim());

  const filterCounts: Record<TimelineFilter, number> = {
    all: messages.length + notes.length,
    messages: messages.length,
    notes: notes.length,
    activity: events.length,
  };

  const templatesList = (
    <PopoverContent align="start" className="w-[min(92vw,360px)] border-white/10 bg-navy-900 p-0 text-white">
      <div className="max-h-[360px] overflow-y-auto p-2">
        <p className="px-2 pb-1 pt-1 text-[10px] font-semibold uppercase tracking-wide text-purple-100/50">Standard replies</p>
        {BUILT_IN_TEMPLATES.map((template) => (
          <button key={template.id} type="button" onClick={() => insertTemplate(template)} className="block w-full rounded-lg px-2 py-1.5 text-left text-sm text-purple-50 hover:bg-white/10">
            {template.title}
          </button>
        ))}
        <p className="px-2 pb-1 pt-3 text-[10px] font-semibold uppercase tracking-wide text-purple-100/50">My templates (this browser)</p>
        {custom.templates.length === 0 ? (
          <p className="px-2 py-1 text-xs text-purple-100/50">None yet. Write a reply below and save it.</p>
        ) : (
          custom.templates.map((template) => (
            <div key={template.id} className="group flex items-center gap-1 rounded-lg hover:bg-white/10">
              <button type="button" onClick={() => insertTemplate(template)} className="min-w-0 flex-1 truncate px-2 py-1.5 text-left text-sm text-purple-50">
                {template.title}
              </button>
              <button
                type="button"
                aria-label={`Delete template ${template.title}`}
                onClick={() => {
                  setTemplatesOpen(false);
                  setConfirm({ kind: "delete-template", template });
                }}
                className="mr-1 rounded p-1 text-purple-100/40 hover:bg-rose-500/20 hover:text-rose-200"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
          ))
        )}
      </div>
      {mode === "reply" && (
        <div className="flex gap-2 border-t border-white/10 p-2">
          <input
            value={newTemplateTitle}
            onChange={(e) => setNewTemplateTitle(e.target.value)}
            maxLength={80}
            placeholder="Save current reply as…"
            className="h-8 min-w-0 flex-1 rounded-lg border border-white/10 bg-white/5 px-2 text-xs text-white outline-none placeholder:text-purple-100/40 focus:border-purple-300/40"
          />
          <button type="button" onClick={saveTemplate} className="inline-flex h-8 items-center gap-1 rounded-lg bg-white/10 px-2 text-xs font-medium text-white hover:bg-white/15">
            <BookmarkPlus className="h-3.5 w-3.5" /> Save
          </button>
        </div>
      )}
    </PopoverContent>
  );

  return (
    <div className="flex h-full min-h-0 gap-4">
      <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-3">
        {/* Header */}
        <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
          <div className="flex items-start gap-3">
            {onBack && (
              <button type="button" onClick={onBack} aria-label="Back to inbox" className="mt-0.5 rounded-lg border border-white/10 bg-white/5 p-1.5 text-white hover:bg-white/10 xl:hidden">
                <ArrowLeft className="h-4 w-4" />
              </button>
            )}
            <div className="min-w-0 flex-1">
              <div className="mb-2 flex flex-wrap items-center gap-1.5">
                <StatusPill status={ticket.status} />
                <PriorityPill priority={ticket.priority} />
                <Pill className="border-white/10 bg-white/10 text-purple-100">{categoryLabel(ticket.category)}</Pill>
                {refreshing && <Loader2 className="h-3.5 w-3.5 animate-spin text-purple-100/50" />}
              </div>
              <h2 className="break-words text-lg font-bold text-white sm:text-xl">{ticket.subject}</h2>
              <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-purple-100/65">
                <span className="inline-flex min-w-0 items-center gap-1"><UserRound className="h-3.5 w-3.5 shrink-0" /><span className="truncate">{customerName}{ticket.user_name && ticket.user_email ? ` · ${ticket.user_email}` : ""}</span></span>
                <span className="inline-flex items-center gap-1" title={ticket.id}><Hash className="h-3.5 w-3.5" />{ticket.id.slice(0, 8)}</span>
                <span>Opened {formatDate(ticket.created_at)}</span>
              </div>
              <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
                <span className="inline-flex items-center gap-1 text-purple-100/65">
                  <Clock3 className="h-3.5 w-3.5" /> First response:{" "}
                  {firstResponseMs !== null ? <span className="text-purple-50">{formatDuration(firstResponseMs)}</span> : <span className="text-amber-300">none yet</span>}
                </span>
                {waitingMs !== null ? (
                  <span className={cx("font-medium", waitTone(waitingMs))}>Customer waiting {formatDuration(waitingMs)}</span>
                ) : ticket.waiting_on === "user" && !isDone ? (
                  <span className="text-purple-100/55">Waiting on customer since {relativeTime(ticket.last_reply_at, now)}</span>
                ) : null}
              </div>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <button type="button" onClick={copySummary} title="Copy summary (no internal notes)" className="rounded-lg border border-white/10 bg-white/5 p-2 text-purple-100 hover:bg-white/10">
                <Clipboard className="h-4 w-4" />
              </button>
              <button type="button" onClick={() => load(true)} title="Refresh" className="rounded-lg border border-white/10 bg-white/5 p-2 text-purple-100 hover:bg-white/10">
                <RefreshCcw className={cx("h-4 w-4", refreshing && "animate-spin")} />
              </button>
              <button type="button" onClick={() => setCopilotOpen(true)} title="AI Copilot" aria-label="Open AI Copilot" className="inline-flex items-center gap-1.5 rounded-lg border border-purple-300/30 bg-purple-500/15 px-2 py-2 text-xs font-semibold text-purple-50 hover:bg-purple-500/25 2xl:hidden">
                <Sparkles className="h-4 w-4" /> <span className="hidden sm:inline">Copilot</span>
              </button>
              <button type="button" onClick={() => setCustomerOpen(true)} title="Customer details" className="rounded-lg border border-white/10 bg-white/5 p-2 text-purple-100 hover:bg-white/10 2xl:hidden">
                <UserRound className="h-4 w-4" />
              </button>
              <button
                type="button"
                onClick={() => setCustomerDocked((v) => !v)}
                title={customerDocked ? "Hide side panel" : "Show AI Copilot and customer panel"}
                className="hidden rounded-lg border border-white/10 bg-white/5 p-2 text-purple-100 hover:bg-white/10 2xl:inline-flex"
              >
                {customerDocked ? <PanelRightClose className="h-4 w-4" /> : <PanelRightOpen className="h-4 w-4" />}
              </button>
            </div>
          </div>

          {/* Quick actions */}
          <div className="mt-3 grid gap-2 border-t border-white/10 pt-3 sm:grid-cols-2 lg:grid-cols-4">
            <div className="flex gap-1.5 sm:col-span-2 lg:col-span-1">
              <FieldSelect label="Assignee" value={ticket.assigned_admin_id || ""} disabled={Boolean(busy)} onChange={changeAssignee} className="h-9 min-w-0 flex-1 text-xs">
                <option value="">Unassigned</option>
                {!assigneeKnown && ticket.assigned_admin_id && <option value={ticket.assigned_admin_id}>{assigneeName(ticket.assigned_admin_id)}</option>}
                {assignees.map((a) => (
                  <option key={a.id} value={a.id}>
                    {(a.name || a.email) + (a.is_me ? " (you)" : "")}
                  </option>
                ))}
              </FieldSelect>
              {!isMine && (
                <button type="button" onClick={assignToMe} disabled={Boolean(busy)} title="Assign to me" className="inline-flex h-9 shrink-0 items-center gap-1 rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet px-2.5 text-xs font-semibold text-white disabled:opacity-60">
                  {busy === "assign" ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="h-3.5 w-3.5" />} Me
                </button>
              )}
            </div>
            <FieldSelect label="Status" value={ticket.status} disabled={Boolean(busy)} onChange={(v) => changeStatus(v as SupportStatus)} className="h-9 text-xs">
              {STATUS_OPTIONS.map((o) => <option key={o.value} value={o.value}>Status: {o.label}</option>)}
            </FieldSelect>
            <FieldSelect label="Priority" value={ticket.priority} disabled={Boolean(busy)} onChange={(v) => update({ priority: v as SupportPriority })} className="h-9 text-xs">
              {PRIORITY_OPTIONS.map((o) => <option key={o.value} value={o.value}>Priority: {o.label}</option>)}
            </FieldSelect>
            <FieldSelect label="Category" value={ticket.category} disabled={Boolean(busy)} onChange={(v) => update({ category: v as SupportCategory })} className="h-9 text-xs">
              {CATEGORY_OPTIONS.map((o) => <option key={o.value} value={o.value}>Category: {o.label}</option>)}
            </FieldSelect>
          </div>
        </div>

        {/* Timeline */}
        <div className="flex min-h-[320px] flex-1 flex-col rounded-2xl border border-white/10 bg-white/[0.04]">
          <div className="flex flex-wrap items-center gap-1.5 border-b border-white/10 px-3 py-2">
            {(
              [
                ["all", "All", MessageCircle],
                ["messages", "Conversation", MessageSquareText],
                ["notes", "Internal notes", StickyNote],
                ["activity", "Activity", Activity],
              ] as const
            ).map(([value, label, Icon]) => (
              <button
                key={value}
                type="button"
                onClick={() => setFilter(value)}
                className={cx(
                  "inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-medium transition",
                  filter === value ? "bg-white/15 text-white" : "text-purple-100/60 hover:bg-white/5 hover:text-white",
                )}
              >
                <Icon className="h-3.5 w-3.5" /> {label}
                <span className="rounded bg-black/20 px-1 text-[10px] text-purple-100/70">{filterCounts[value]}</span>
              </button>
            ))}
            {(sideErrors.notes || sideErrors.activity) && (
              <span className="ml-auto text-[11px] text-amber-300">{sideErrors.notes ? "Notes" : "Activity"} unavailable</span>
            )}
          </div>

          <div className="max-h-[60dvh] min-h-0 flex-1 space-y-3 overflow-y-auto p-3 xl:max-h-none">
            {timeline.length === 0 ? (
              <p className="py-10 text-center text-sm text-purple-100/55">
                {filter === "notes" ? "No internal notes yet." : filter === "activity" ? "No activity recorded yet." : "No messages yet."}
              </p>
            ) : (
              timeline.map((item) => {
                if (item.kind === "event") {
                  return (
                    <div key={item.id} className="flex items-center gap-2 px-1 text-[11px] text-purple-100/50">
                      <span className="h-px flex-1 bg-white/10" />
                      <Activity className="h-3 w-3 shrink-0" />
                      <span className="text-center">{describeEvent(item.event)}</span>
                      <span className="shrink-0" title={formatDate(item.event.created_at)}>· {relativeTime(item.event.created_at, now)}</span>
                      <span className="h-px flex-1 bg-white/10" />
                    </div>
                  );
                }
                if (item.kind === "note") {
                  return (
                    <div key={item.id} className="flex justify-center">
                      <div className="w-full max-w-[92%] rounded-2xl border border-dashed border-amber-300/35 bg-amber-500/10 px-4 py-3">
                        <div className="mb-1 flex flex-wrap items-center gap-2 text-[11px] text-amber-100/70">
                          <Lock className="h-3 w-3" />
                          <span className="font-semibold uppercase tracking-wide text-amber-100">Internal note – admins only</span>
                          <span>{item.note.author_name}</span>
                          <span title={formatDate(item.note.created_at)}>{formatDate(item.note.created_at)}</span>
                        </div>
                        <p className="whitespace-pre-wrap break-words text-sm text-amber-50">{item.note.body}</p>
                      </div>
                    </div>
                  );
                }
                const message = item.message;
                const isAdmin = message.sender_role === "admin";
                const isSystem = message.sender_role === "system";
                return (
                  <div key={item.id} className={cx("flex", isAdmin ? "justify-end" : "justify-start")}>
                    <div
                      className={cx(
                        "max-w-[88%] rounded-2xl border px-4 py-3 sm:max-w-[80%]",
                        isAdmin ? "rounded-br-md border-purple-300/25 bg-purple-500/15" : isSystem ? "border-sky-300/20 bg-sky-500/10" : "rounded-bl-md border-white/10 bg-white/[0.07]",
                      )}
                    >
                      <div className="mb-1 flex flex-wrap items-center gap-2 text-[11px] text-purple-100/55">
                        <span className="font-semibold uppercase tracking-wide text-purple-100/85">
                          {isAdmin ? `Support${message.sender_name ? ` · ${message.sender_name}` : ""}` : isSystem ? "System" : customerName}
                        </span>
                        <span>{formatDate(message.created_at)}</span>
                      </div>
                      <p className="whitespace-pre-wrap break-words text-sm text-white">{message.message}</p>
                      <AttachmentChips attachments={message.attachments} tone={isAdmin ? "admin" : "default"} />
                    </div>
                  </div>
                );
              })
            )}
            <div ref={timelineEndRef} />
          </div>

          {/* Composer */}
          <div className={cx("border-t p-3", mode === "note" ? "border-amber-300/25 bg-amber-500/[0.06]" : "border-white/10")}>
            <div className="mb-2 flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                onClick={() => setMode("reply")}
                className={cx("inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-semibold", mode === "reply" ? "bg-purple-500/25 text-white" : "text-purple-100/60 hover:bg-white/5")}
              >
                <Send className="h-3.5 w-3.5" /> Reply to customer
              </button>
              <button
                type="button"
                onClick={() => setMode("note")}
                className={cx("inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-semibold", mode === "note" ? "bg-amber-500/25 text-amber-50" : "text-purple-100/60 hover:bg-white/5")}
              >
                <Lock className="h-3.5 w-3.5" /> Internal note
              </button>
              <Popover open={templatesOpen} onOpenChange={setTemplatesOpen}>
                <PopoverTrigger asChild>
                  <button type="button" className="ml-auto inline-flex items-center gap-1.5 rounded-lg border border-white/10 bg-white/5 px-2.5 py-1 text-xs font-medium text-purple-100 hover:bg-white/10">
                    <FileText className="h-3.5 w-3.5" /> Templates
                  </button>
                </PopoverTrigger>
                {templatesList}
              </Popover>
            </div>

            <Textarea
              ref={composerRef}
              value={composerText}
              onChange={(e) => (mode === "reply" ? setReplyText(e.target.value) : setNoteText(e.target.value.slice(0, NOTE_MAX_CHARS)))}
              onKeyDown={onComposerKeyDown}
              placeholder={mode === "reply" ? `Reply to ${customerName}… (Ctrl+Enter to send)` : "Private note for the support team. Never shown to the customer. (Ctrl+Enter to save)"}
              className={cx(
                "min-h-[96px] rounded-xl text-sm text-white placeholder:text-purple-100/40",
                mode === "note" ? "border-amber-300/25 bg-amber-950/20" : "border-white/10 bg-white/[0.07]",
              )}
            />

            {mode === "reply" && files.length > 0 && (
              <div className="mt-2 flex flex-wrap gap-1.5">
                {files.map((file, index) => (
                  <span key={`${file.name}-${index}`} className="inline-flex max-w-full items-center gap-1.5 rounded-lg border border-white/10 bg-white/5 px-2 py-1 text-xs text-purple-100/85">
                    <FileText className="h-3.5 w-3.5 shrink-0" />
                    <span className="truncate">{file.name}</span>
                    <button type="button" aria-label={`Remove ${file.name}`} onClick={() => setFiles((prev) => prev.filter((_, i) => i !== index))} className="rounded p-0.5 hover:bg-white/10">
                      <X className="h-3 w-3" />
                    </button>
                  </span>
                ))}
              </div>
            )}

            <div className="mt-2 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
              {mode === "reply" ? (
                <div className="flex flex-wrap items-center gap-2">
                  <input ref={fileInputRef} type="file" multiple accept={ALLOWED_ACCEPT} className="hidden" onChange={onFilesSelected} />
                  <button type="button" onClick={() => fileInputRef.current?.click()} className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-white/10 bg-white/5 px-3 text-xs font-medium text-white hover:bg-white/10">
                    <Paperclip className="h-3.5 w-3.5" /> Attach
                  </button>
                  <FieldSelect label="Status after sending" value={replyStatus} disabled={Boolean(busy)} onChange={(v) => setReplyStatus(v as SupportStatus)} className="h-9 text-xs">
                    <option value="waiting_user">Then: Waiting user</option>
                    <option value="in_progress">Then: In progress</option>
                    <option value="resolved">Then: Resolved</option>
                    <option value="closed">Then: Closed</option>
                  </FieldSelect>
                </div>
              ) : (
                <p className="inline-flex items-center gap-1.5 text-xs text-amber-200/80">
                  <Lock className="h-3.5 w-3.5" /> Visible to admins only · {noteText.length}/{NOTE_MAX_CHARS}
                </p>
              )}
              <Button
                onClick={submit}
                disabled={Boolean(busy) || !canSubmit}
                className={cx(
                  "h-9 rounded-xl text-white disabled:opacity-60",
                  mode === "reply" ? "bg-gradient-to-r from-brand-purple to-brand-violet hover:opacity-95" : "bg-amber-600 hover:bg-amber-500",
                )}
              >
                {busy === "reply" || busy === "note" ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : mode === "reply" ? <Send className="mr-2 h-4 w-4" /> : <StickyNote className="mr-2 h-4 w-4" />}
                {mode === "reply" ? "Send reply" : "Add note"}
              </Button>
            </div>
          </div>
        </div>
      </div>

      {/* Side panel (AI Copilot / Customer): docked on very wide screens, sheets otherwise */}
      {customerDocked && (
        <aside className="hidden w-[340px] shrink-0 flex-col gap-2 2xl:flex">
          <div className="flex rounded-xl border border-white/10 bg-white/[0.04] p-1" role="tablist" aria-label="Side panel">
            {(
              [
                ["copilot", "AI Copilot", Sparkles],
                ["customer", "Customer", UserRound],
              ] as const
            ).map(([value, label, Icon]) => (
              <button
                key={value}
                type="button"
                role="tab"
                aria-selected={sidePanel === value}
                onClick={() => setSidePanel(value)}
                className={cx(
                  "flex flex-1 items-center justify-center gap-1.5 rounded-lg py-1.5 text-xs font-semibold transition",
                  sidePanel === value ? "bg-white/15 text-white" : "text-purple-100/60 hover:text-white",
                )}
              >
                <Icon className="h-3.5 w-3.5" /> {label}
              </button>
            ))}
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto">
            {/* Copilot stays mounted while switching tabs so generated results are kept. */}
            <div className={cx("h-full", sidePanel !== "copilot" && "hidden")}>
              <CopilotPanel
                ticket={ticket}
                status={copilotStatus}
                replyDraft={replyText}
                onInsertReply={insertReplyFromCopilot}
                onInsertNote={insertNoteFromCopilot}
                onApplyClassification={applyClassificationFromCopilot}
                onUsed={onCopilotUsed}
              />
            </div>
            {sidePanel === "customer" && <CustomerPanel ticketId={ticket.id} onOpenTicket={onOpenTicket} />}
          </div>
        </aside>
      )}
      <Sheet open={copilotOpen} onOpenChange={setCopilotOpen}>
        <SheetContent side="right" className="flex w-[94vw] flex-col border-white/10 sm:max-w-md">
          <SheetHeader>
            <SheetTitle className="text-white">AI Copilot</SheetTitle>
            <SheetDescription className="text-purple-100/60">Advisory suggestions for this ticket. You review and send.</SheetDescription>
          </SheetHeader>
          <div className="min-h-0 flex-1">
            <CopilotPanel
              ticket={ticket}
              status={copilotStatus}
              replyDraft={replyText}
              onInsertReply={insertReplyFromCopilot}
              onInsertNote={insertNoteFromCopilot}
              onApplyClassification={applyClassificationFromCopilot}
              onUsed={onCopilotUsed}
            />
          </div>
        </SheetContent>
      </Sheet>
      <Sheet open={customerOpen} onOpenChange={setCustomerOpen}>
        <SheetContent side="right" className="w-[92vw] overflow-y-auto border-white/10 sm:max-w-sm">
          <SheetHeader className="mb-4">
            <SheetTitle className="text-white">Customer</SheetTitle>
            <SheetDescription className="text-purple-100/60">Support-relevant details only.</SheetDescription>
          </SheetHeader>
          {customerOpen && (
            <CustomerPanel
              ticketId={ticket.id}
              onOpenTicket={(id) => {
                setCustomerOpen(false);
                onOpenTicket(id);
              }}
            />
          )}
        </SheetContent>
      </Sheet>

      <ConfirmDialog
        open={Boolean(confirm)}
        busy={Boolean(busy)}
        title={
          confirm?.kind === "classify"
            ? "Apply AI-suggested classification?"
            : confirm?.kind === "unassign"
            ? "Unassign this ticket?"
            : confirm?.kind === "status"
              ? "Close this ticket?"
              : confirm?.kind === "send-close"
                ? "Send reply and close?"
                : "Delete template?"
        }
        description={
          confirm?.kind === "classify"
            ? [
                confirm.changes.category ? `Category: ${categoryLabel(ticket.category)} → ${categoryLabel(confirm.changes.category)}` : "",
                confirm.changes.priority ? `Priority: ${labelize(ticket.priority)} → ${labelize(confirm.changes.priority)}` : "",
              ]
                .filter(Boolean)
                .join(" · ") + ". Recorded in the ticket activity under your name."
            : confirm?.kind === "unassign"
            ? "It will return to the Unassigned queue."
            : confirm?.kind === "status" || confirm?.kind === "send-close"
              ? "The customer is notified that the ticket is closed. They can still reopen it by replying."
              : confirm?.kind === "delete-template"
                ? `"${confirm.template.title}" will be removed from this browser.`
                : ""
        }
        tone={confirm?.kind === "classify" ? "default" : "danger"}
        confirmLabel={confirm?.kind === "classify" ? "Apply changes" : confirm?.kind === "unassign" ? "Unassign" : confirm?.kind === "delete-template" ? "Delete" : confirm?.kind === "send-close" ? "Send & close" : "Close ticket"}
        onConfirm={onConfirm}
        onCancel={() => setConfirm(null)}
      />
    </div>
  );
}

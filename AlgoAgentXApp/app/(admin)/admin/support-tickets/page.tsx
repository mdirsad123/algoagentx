"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { AlertCircle, Inbox, Loader2, MessageCircle, Paperclip, RefreshCcw, Search, UserRound, X } from "lucide-react";

import { PageHeader } from "@/components/ui/PageHeader";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  AdminSupportAssignee,
  AdminSupportQueue,
  AdminSupportSort,
  AdminSupportStats,
  supportApi,
  SupportCategory,
  SupportPriority,
  SupportStatus,
  SupportTicket,
} from "@/lib/api/support";
import { TicketWorkspace } from "@/components/admin/support/TicketWorkspace";
import { adminCopilotApi, CopilotStatus } from "@/lib/api/admin-copilot";
import {
  CATEGORY_OPTIONS,
  categoryLabel,
  cx,
  errorMessage,
  FieldSelect,
  formatDate,
  formatDuration,
  PRIORITY_OPTIONS,
  PriorityPill,
  relativeTime,
  sinceMs,
  STATUS_OPTIONS,
  StatusPill,
  waitTone,
} from "@/components/admin/support/shared";

const LIMIT = 20;
const AUTO_REFRESH_MS = 60_000;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const QUEUES: Array<{ value: AdminSupportQueue; label: string; tone?: string }> = [
  { value: "all", label: "All" },
  { value: "mine", label: "My tickets" },
  { value: "unassigned", label: "Unassigned" },
  { value: "urgent", label: "Urgent", tone: "text-rose-200" },
  { value: "waiting_admin", label: "Waiting admin", tone: "text-amber-200" },
  { value: "waiting_user", label: "Waiting user" },
  { value: "resolved", label: "Resolved" },
];

const SORTS: Array<{ value: AdminSupportSort; label: string }> = [
  { value: "updated", label: "Recently updated" },
  { value: "oldest_waiting", label: "Oldest waiting" },
  { value: "priority", label: "Priority" },
  { value: "created", label: "Newest" },
];

const DONE = new Set(["resolved", "closed"]);

export default function AdminSupportTicketsPage() {
  const [tickets, setTickets] = useState<SupportTicket[]>([]);
  const [total, setTotal] = useState(0);
  const [skip, setSkip] = useState(0);
  const [stats, setStats] = useState<AdminSupportStats | null>(null);
  const [assignees, setAssignees] = useState<AdminSupportAssignee[]>([]);
  const [copilotStatus, setCopilotStatus] = useState<CopilotStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [listError, setListError] = useState<string | null>(null);

  const [queue, setQueue] = useState<AdminSupportQueue>("all");
  const [sort, setSort] = useState<AdminSupportSort>("updated");
  const [statusFilter, setStatusFilter] = useState<"" | SupportStatus>("");
  const [priorityFilter, setPriorityFilter] = useState<"" | SupportPriority>("");
  const [categoryFilter, setCategoryFilter] = useState<"" | SupportCategory>("");
  const [search, setSearch] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [workspaceRefreshKey, setWorkspaceRefreshKey] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  const requestRef = useRef(0);

  // Copilot availability only (permissions, limits, provider configured). Never runs AI.
  const loadCopilotStatus = useCallback(async () => {
    try {
      setCopilotStatus(await adminCopilotApi.status());
    } catch {
      setCopilotStatus(null);
    }
  }, []);

  const loadStats = useCallback(async () => {
    try {
      setStats(await supportApi.adminStats());
    } catch {
      /* counts are optional: the list still works */
    }
  }, []);

  const loadTickets = useCallback(
    async (nextSkip: number, silent = false) => {
      const requestId = ++requestRef.current;
      if (silent) setRefreshing(true);
      else {
        setLoading(true);
        setListError(null);
      }
      try {
        const response = await supportApi.adminList({
          skip: nextSkip,
          limit: LIMIT,
          queue,
          sort,
          status: statusFilter,
          priority: priorityFilter,
          category: categoryFilter,
          search: debouncedSearch.trim() || undefined,
        });
        if (requestId !== requestRef.current) return;
        setTickets(response.items);
        setTotal(response.total);
        setSkip(nextSkip);
        setListError(null);
        setNow(Date.now());
      } catch (err) {
        if (requestId !== requestRef.current) return;
        if (!silent) setListError(errorMessage(err, "Failed to load support tickets"));
      } finally {
        if (requestId === requestRef.current) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [categoryFilter, debouncedSearch, priorityFilter, queue, sort, statusFilter],
  );

  // Debounce search.
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedSearch(search), 350);
    return () => window.clearTimeout(timer);
  }, [search]);

  // Any filter change: back to page 1.
  useEffect(() => {
    loadTickets(0);
  }, [loadTickets]);

  useEffect(() => {
    loadStats();
    loadCopilotStatus();
    supportApi
      .adminAssignees()
      .then(setAssignees)
      .catch(() => setAssignees([]));
  }, [loadStats, loadCopilotStatus]);

  // Deep link from notifications/emails: /admin/support-tickets?ticket=<id>
  useEffect(() => {
    const ticketId = new URLSearchParams(window.location.search).get("ticket");
    if (ticketId && UUID_RE.test(ticketId)) setSelectedId(ticketId);
  }, []);

  // Keep the URL in sync so a ticket can be shared/reloaded (no navigation, no history spam).
  useEffect(() => {
    const url = new URL(window.location.href);
    if (selectedId) url.searchParams.set("ticket", selectedId);
    else url.searchParams.delete("ticket");
    window.history.replaceState(window.history.state, "", url.toString());
  }, [selectedId]);

  const refreshAll = useCallback(
    (silent: boolean) => {
      loadTickets(skip, silent);
      loadStats();
      if (selectedId) setWorkspaceRefreshKey((k) => k + 1);
    },
    [loadStats, loadTickets, selectedId, skip],
  );

  // Silent auto-refresh while the tab is visible; refresh on return to the tab.
  const refreshRef = useRef(refreshAll);
  refreshRef.current = refreshAll;
  useEffect(() => {
    const tick = () => {
      if (document.visibilityState === "visible") refreshRef.current(true);
    };
    const timer = window.setInterval(tick, AUTO_REFRESH_MS);
    const onVisible = () => {
      if (document.visibilityState === "visible") refreshRef.current(true);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, []);

  const onWorkspaceChanged = useCallback(() => {
    loadTickets(skip, true);
    loadStats();
  }, [loadStats, loadTickets, skip]);

  const hasFilters = Boolean(statusFilter || priorityFilter || categoryFilter || search);
  const clearFilters = () => {
    setStatusFilter("");
    setPriorityFilter("");
    setCategoryFilter("");
    setSearch("");
    setDebouncedSearch("");
  };

  const assigneeLabel = (ticket: SupportTicket) => {
    if (!ticket.assigned_admin_id) return null;
    const me = assignees.find((a) => a.is_me);
    if (me && me.id === ticket.assigned_admin_id) return "You";
    return ticket.assigned_admin_name || ticket.assigned_admin_email || "Admin";
  };

  return (
    <div className="space-y-4">
      <PageHeader title="Support Workspace" subtitle="Triage queues, reply to customers, keep internal notes and track every ticket change." />

      {/* Queues */}
      <div className="-mx-1 flex gap-1.5 overflow-x-auto px-1 pb-1">
        {QUEUES.map((q) => {
          const count = stats?.[q.value];
          const active = queue === q.value;
          return (
            <button
              key={q.value}
              type="button"
              onClick={() => setQueue(q.value)}
              className={cx(
                "inline-flex shrink-0 items-center gap-2 rounded-xl border px-3 py-2 text-sm font-medium transition",
                active ? "border-purple-300/40 bg-purple-500/20 text-white" : "border-white/10 bg-white/[0.04] text-purple-100/75 hover:bg-white/10",
              )}
            >
              <span className={cx(!active && q.tone)}>{q.label}</span>
              <span className={cx("min-w-[1.5rem] rounded-md px-1.5 py-0.5 text-center text-xs", active ? "bg-white/20" : "bg-black/25 text-purple-100/70")}>
                {count === undefined ? "–" : count}
              </span>
            </button>
          );
        })}
      </div>

      <div className="grid gap-4 xl:h-[calc(100dvh-13rem)] xl:min-h-[680px] xl:grid-cols-[minmax(320px,400px)_1fr]">
        {/* Inbox */}
        <section className={cx("flex min-h-0 flex-col rounded-3xl border border-white/10 bg-white/[0.03] p-3", selectedId && "hidden xl:flex")}>
          <div className="space-y-2">
            <div className="flex gap-2">
              <div className="relative flex-1">
                <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-purple-100/45" />
                <Input
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder="Search subject, email, ticket ID…"
                  className="h-10 rounded-xl border-white/10 bg-white/[0.07] pl-9 text-sm text-white placeholder:text-purple-100/45"
                />
              </div>
              <Button
                onClick={() => refreshAll(false)}
                disabled={loading}
                aria-label="Refresh"
                className="h-10 rounded-xl border border-white/10 bg-white/[0.07] px-3 text-white hover:bg-white/15"
              >
                <RefreshCcw className={cx("h-4 w-4", (loading || refreshing) && "animate-spin")} />
              </Button>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <FieldSelect label="Status filter" value={statusFilter} onChange={(v) => setStatusFilter(v as "" | SupportStatus)} className="h-9 text-xs">
                <option value="">All statuses</option>
                {STATUS_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
              </FieldSelect>
              <FieldSelect label="Priority filter" value={priorityFilter} onChange={(v) => setPriorityFilter(v as "" | SupportPriority)} className="h-9 text-xs">
                <option value="">All priorities</option>
                {PRIORITY_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
              </FieldSelect>
              <FieldSelect label="Category filter" value={categoryFilter} onChange={(v) => setCategoryFilter(v as "" | SupportCategory)} className="h-9 text-xs">
                <option value="">All categories</option>
                {CATEGORY_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
              </FieldSelect>
              <FieldSelect label="Sort" value={sort} onChange={(v) => setSort(v as AdminSupportSort)} className="h-9 text-xs">
                {SORTS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
              </FieldSelect>
            </div>
            <div className="flex items-center justify-between px-1 text-xs text-purple-100/55">
              <span>{loading ? "Loading…" : `${total} ticket${total === 1 ? "" : "s"}`}</span>
              {hasFilters && (
                <button type="button" onClick={clearFilters} className="inline-flex items-center gap-1 text-purple-200 hover:text-white">
                  <X className="h-3 w-3" /> Clear filters
                </button>
              )}
            </div>
          </div>

          <div className="mt-2 min-h-0 flex-1 space-y-2 overflow-y-auto pr-0.5">
            {loading && tickets.length === 0 ? (
              Array.from({ length: 6 }).map((_, i) => <div key={i} className="h-24 animate-pulse rounded-2xl border border-white/10 bg-white/5" />)
            ) : listError ? (
              <div className="rounded-2xl border border-rose-300/20 bg-rose-500/10 p-6 text-center text-sm text-rose-100">
                <AlertCircle className="mx-auto mb-3 h-8 w-8" />
                <p>{listError}</p>
                <Button onClick={() => loadTickets(skip)} className="mt-4 rounded-xl bg-white/10 text-white hover:bg-white/15">Retry</Button>
              </div>
            ) : tickets.length === 0 ? (
              <div className="rounded-2xl border border-white/10 bg-white/5 p-8 text-center text-purple-100/70">
                <Inbox className="mx-auto mb-3 h-10 w-10 text-purple-100/45" />
                <p className="font-semibold text-white">Nothing here</p>
                <p className="mt-1 text-sm">{hasFilters ? "No tickets match these filters." : "This queue is empty."}</p>
              </div>
            ) : (
              tickets.map((ticket) => {
                const waitingMs = ticket.waiting_on === "admin" && !DONE.has(ticket.status) ? sinceMs(ticket.last_reply_at || ticket.created_at, now) : null;
                const assignee = assigneeLabel(ticket);
                const attachmentCount = ticket.attachments?.length || 0;
                return (
                  <button
                    key={ticket.id}
                    type="button"
                    onClick={() => setSelectedId(ticket.id)}
                    className={cx(
                      "w-full rounded-2xl border p-3 text-left transition hover:bg-white/10",
                      selectedId === ticket.id ? "border-purple-300/40 bg-purple-500/15" : "border-white/10 bg-white/[0.04]",
                    )}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <h3 className="line-clamp-2 text-sm font-semibold text-white">{ticket.subject}</h3>
                      <span className="shrink-0 text-[11px] text-purple-100/50" title={formatDate(ticket.last_activity_at || ticket.updated_at)}>
                        {relativeTime(ticket.last_activity_at || ticket.updated_at, now)}
                      </span>
                    </div>
                    <div className="mt-1 flex items-center gap-1.5 text-xs text-purple-100/60">
                      <UserRound className="h-3 w-3 shrink-0" />
                      <span className="truncate">{ticket.user_name || ticket.user_email || "Customer"}</span>
                      {attachmentCount > 0 && <Paperclip className="h-3 w-3 shrink-0" />}
                    </div>
                    <div className="mt-2 flex flex-wrap items-center gap-1.5">
                      <StatusPill status={ticket.status} />
                      <PriorityPill priority={ticket.priority} />
                      <span className="text-[11px] text-purple-100/55">{categoryLabel(ticket.category)}</span>
                    </div>
                    <div className="mt-2 flex items-center justify-between gap-2 text-[11px]">
                      <span className={cx("truncate", assignee ? "text-purple-100/65" : "text-purple-100/40 italic")}>{assignee ? `→ ${assignee}` : "Unassigned"}</span>
                      {waitingMs !== null ? (
                        <span className={cx("shrink-0 font-medium", waitTone(waitingMs))}>Waiting {formatDuration(waitingMs)}</span>
                      ) : ticket.waiting_on === "user" && !DONE.has(ticket.status) ? (
                        <span className="shrink-0 text-purple-100/45">Awaiting customer</span>
                      ) : null}
                    </div>
                  </button>
                );
              })
            )}
          </div>

          {total > LIMIT && (
            <div className="mt-2 flex items-center justify-between border-t border-white/10 pt-2 text-xs text-purple-100/60">
              <span>
                {skip + 1}–{Math.min(skip + LIMIT, total)} of {total}
              </span>
              <div className="flex gap-1.5">
                <Button disabled={skip === 0 || loading} onClick={() => loadTickets(Math.max(0, skip - LIMIT))} className="h-8 rounded-lg border border-white/10 bg-white/10 px-3 text-xs text-white hover:bg-white/15">
                  Previous
                </Button>
                <Button disabled={skip + LIMIT >= total || loading} onClick={() => loadTickets(skip + LIMIT)} className="h-8 rounded-lg border border-white/10 bg-white/10 px-3 text-xs text-white hover:bg-white/15">
                  Next
                </Button>
              </div>
            </div>
          )}
        </section>

        {/* Workspace */}
        <section className={cx("min-h-[640px] min-w-0 rounded-3xl border border-white/10 bg-white/[0.03] p-3 xl:min-h-0", !selectedId && "hidden xl:block")}>
          {selectedId ? (
            <TicketWorkspace
              key={selectedId}
              ticketId={selectedId}
              assignees={assignees}
              refreshKey={workspaceRefreshKey}
              onChanged={onWorkspaceChanged}
              onBack={() => setSelectedId(null)}
              onOpenTicket={setSelectedId}
              copilotStatus={copilotStatus}
              onCopilotUsed={loadCopilotStatus}
            />
          ) : (
            <div className="flex h-full min-h-[480px] flex-col items-center justify-center text-center text-purple-100/70">
              {loading ? <Loader2 className="mb-4 h-10 w-10 animate-spin text-purple-100/45" /> : <MessageCircle className="mb-4 h-14 w-14 text-purple-100/45" />}
              <h2 className="text-xl font-semibold text-white">Select a ticket</h2>
              <p className="mt-2 max-w-md text-sm">Pick a ticket from the queue to see the conversation, internal notes, activity and customer details.</p>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}

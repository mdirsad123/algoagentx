"use client";

import { Bell, CheckCheck, CircleAlert, CircleCheck, Info, Loader2, Trash2, TriangleAlert } from "lucide-react";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { notificationApi } from "@/lib/api/notifications";
import type { NotificationResponse } from "@/types/notifications";
import { parseApiDateTime } from "@/lib/timezone";

function timeAgo(value: string) {
  const diff = Date.now() - (parseApiDateTime(value)?.getTime() || Date.now());
  if (Number.isNaN(diff)) return "Just now";
  const min = Math.max(1, Math.floor(diff / 60000));
  if (min < 60) return `${min}m ago`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr}h ago`;
  return `${Math.floor(hr / 24)}d ago`;
}

function iconFor(severity?: string) {
  const cls = "h-3.5 w-3.5";
  if (severity === "success") return <CircleCheck className={`${cls} text-emerald-300`} />;
  if (severity === "warning") return <TriangleAlert className={`${cls} text-amber-300`} />;
  if (severity === "error") return <CircleAlert className={`${cls} text-rose-300`} />;
  return <Info className={`${cls} text-sky-300`} />;
}

export default function NotificationBell() {
  const router = useRouter();
  const pathname = usePathname();
  const rootRef = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [unreadCount, setUnreadCount] = useState(0);
  const [items, setItems] = useState<NotificationResponse[]>([]);

  const isAdmin = pathname.startsWith("/admin");
  const pageHref = isAdmin ? "/admin/notifications" : "/notifications";

  const fetchUnread = async () => {
    try {
      const data = await notificationApi.getUnreadCount();
      setUnreadCount(data.unread_count || 0);
    } catch {}
  };

  const fetchItems = async () => {
    setLoading(true);
    try {
      const data = await notificationApi.getNotifications(0, 4, false);
      setItems(data || []);
      await fetchUnread();
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchUnread();
    const id = window.setInterval(fetchUnread, 45000);
    return () => window.clearInterval(id);
  }, []);

  useEffect(() => { if (open) fetchItems(); }, [open]);
  useEffect(() => {
    const close = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, []);

  const markOne = async (notification: NotificationResponse) => {
    if (!notification.is_read) {
      setItems((prev) => prev.map((item) => item.id === notification.id ? { ...item, is_read: true } : item));
      setUnreadCount((prev) => Math.max(0, prev - 1));
      try { await notificationApi.markOneRead(notification.id); } catch { await fetchItems(); }
    }
  };

  const markAll = async () => {
    setItems((prev) => prev.map((item) => ({ ...item, is_read: true })));
    setUnreadCount(0);
    try { await notificationApi.markAllRead(); } catch { await fetchItems(); }
  };

  const remove = async (notificationId: string) => {
    const item = items.find((x) => x.id === notificationId);
    setItems((prev) => prev.filter((x) => x.id !== notificationId));
    if (item && !item.is_read) setUnreadCount((prev) => Math.max(0, prev - 1));
    try { await notificationApi.deleteNotification(notificationId); } catch { await fetchItems(); }
  };

  return (
    <div className="relative" ref={rootRef}>
      <Button
        variant="ghost"
        size="sm"
        aria-label="Open notifications"
        onClick={() => setOpen((v) => !v)}
        className="relative h-10 w-10 rounded-xl border border-white/10 bg-white/[0.04] p-0 text-white hover:bg-white/[0.08] hover:text-white sm:h-11 sm:w-11"
      >
        <Bell className="h-[18px] w-[18px]" />
        {unreadCount > 0 && (
          <span
            className="absolute -right-1.5 -top-1.5 z-10 flex h-5 min-w-5 items-center justify-center rounded-full border-2 border-navy-850 bg-rose-500 px-1 text-[10px] font-bold leading-none text-white"
          >
            {unreadCount > 99 ? "99+" : unreadCount}
          </span>
        )}
      </Button>

      {open && (
        <div
          className="fixed right-2 top-[72px] z-[2147483647] w-[min(calc(100vw-16px),340px)] max-h-[min(440px,calc(100dvh-88px))] overflow-hidden rounded-2xl border border-white/10 bg-navy-700 shadow-elevated sm:absolute sm:right-0 sm:top-[calc(100%+8px)] sm:w-[340px] sm:max-w-[340px]"
          style={{ isolation: "isolate" }}
        >
          <div className="flex items-center justify-between gap-2 border-b border-white/[0.08] px-3.5 py-3">
            <div className="min-w-0">
              <div className="truncate text-sm font-semibold text-white">Notifications</div>
              <div className="line-clamp-1 text-[11px] leading-4 text-ink-muted">Latest account and trading updates</div>
            </div>
            <button onClick={markAll} className="flex shrink-0 items-center gap-1 rounded-lg border border-white/10 bg-white/[0.04] px-2 py-1 text-[11px] font-semibold text-violet-200 hover:bg-white/[0.08]">
              <CheckCheck className="h-3.5 w-3.5" /> Mark all
            </button>
          </div>

          <div className="max-h-[min(280px,44dvh)] space-y-1.5 overflow-y-auto overflow-x-hidden p-2">
            {loading ? (
              <div className="flex items-center justify-center gap-2 py-9 text-sm text-ink-secondary"><Loader2 className="h-4 w-4 animate-spin" /> Loading</div>
            ) : items.length === 0 ? (
              <div className="py-9 text-center text-sm text-ink-secondary">No notifications yet.</div>
            ) : items.map((item) => (
              <div
                key={item.id}
                className={`group w-full overflow-hidden rounded-xl border px-2.5 py-2 transition ${item.is_read ? "border-white/[0.06] bg-navy-800" : "border-brand-lavender/30 bg-brand-violet/10"}`}
              >
                <button onClick={() => markOne(item)} className="flex w-full gap-2.5 text-left">
                  <div className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-lg bg-white/[0.06]">{iconFor(item.severity)}</div>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-start justify-between gap-2">
                      <p className="line-clamp-1 text-[12px] font-bold leading-4 text-white">{item.title}</p>
                      <span className="shrink-0 text-[10px] text-ink-muted">{timeAgo(item.created_at)}</span>
                    </div>
                    <p className="mt-0.5 line-clamp-2 text-[11px] leading-4 text-ink-secondary">{item.message}</p>
                    {!item.is_read && <span className="mt-1 inline-flex rounded-full bg-brand-violet/20 px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wide text-violet-100">Unread</span>}
                  </div>
                </button>
                <div className="mt-0.5 flex justify-end gap-1 opacity-100 transition md:opacity-0 md:group-hover:opacity-100">
                  {!item.is_read && <button onClick={() => markOne(item)} className="rounded-lg px-2 py-1 text-[11px] text-violet-200 hover:bg-white/10">Mark read</button>}
                  <button onClick={() => remove(item.id)} className="rounded-lg p-1 text-rose-200 hover:bg-rose-500/10" title="Delete"><Trash2 className="h-3.5 w-3.5" /></button>
                </div>
              </div>
            ))}
          </div>

          <button onClick={() => { setOpen(false); router.push(pageHref); }} className="w-full border-t border-white/[0.08] px-4 py-2.5 text-xs font-semibold text-violet-200 hover:bg-white/[0.04] hover:text-white">
            View all notifications
          </button>
        </div>
      )}
    </div>
  );
}

"use client";

import { ReactNode } from "react";
import { Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import type { SupportCategory, SupportPriority, SupportStatus } from "@/lib/api/support";
import { parseApiError } from "@/lib/api/error";
import { formatDateTimeIST, parseApiDateTime } from "@/lib/timezone";

export const cx = (...classes: Array<string | false | null | undefined>) => classes.filter(Boolean).join(" ");
export const labelize = (value?: string | null) => String(value || "-").replace(/_/g, " ");
export const formatDate = (value?: string | null) => formatDateTimeIST(value);
export const errorMessage = (err: unknown, fallback: string) => parseApiError(err)?.message || fallback;

export const STATUS_OPTIONS: Array<{ value: SupportStatus; label: string }> = [
  { value: "open", label: "Open" },
  { value: "in_progress", label: "In progress" },
  { value: "waiting_user", label: "Waiting user" },
  { value: "resolved", label: "Resolved" },
  { value: "closed", label: "Closed" },
];

export const PRIORITY_OPTIONS: Array<{ value: SupportPriority; label: string }> = [
  { value: "low", label: "Low" },
  { value: "medium", label: "Medium" },
  { value: "high", label: "High" },
  { value: "urgent", label: "Urgent" },
];

export const CATEGORY_OPTIONS: Array<{ value: SupportCategory; label: string }> = [
  { value: "ask_ai", label: "AI Assistant" },
  { value: "technical", label: "Technical" },
  { value: "billing", label: "Billing" },
  { value: "broker", label: "Broker" },
  { value: "live_trading", label: "Live trading" },
  { value: "backtest", label: "Backtest" },
  { value: "strategy", label: "Strategy" },
  { value: "other", label: "Other" },
];

export const categoryLabel = (value?: string | null) => CATEGORY_OPTIONS.find((c) => c.value === value)?.label || labelize(value);

export const STATUS_CLASSES: Record<string, string> = {
  open: "bg-emerald-500/15 text-emerald-100 border-emerald-400/25",
  in_progress: "bg-blue-500/15 text-blue-100 border-blue-400/25",
  waiting_user: "bg-amber-500/15 text-amber-100 border-amber-400/25",
  resolved: "bg-purple-500/15 text-purple-100 border-purple-400/25",
  closed: "bg-slate-500/15 text-slate-200 border-slate-400/25",
};

export const PRIORITY_CLASSES: Record<string, string> = {
  low: "bg-white/10 text-purple-100 border-white/10",
  medium: "bg-cyan-500/15 text-cyan-100 border-cyan-400/25",
  high: "bg-orange-500/15 text-orange-100 border-orange-400/25",
  urgent: "bg-rose-500/15 text-rose-100 border-rose-400/25",
};

export function Pill({ children, className, title }: { children: ReactNode; className?: string; title?: string }) {
  return (
    <span title={title} className={cx("inline-flex items-center gap-1 whitespace-nowrap rounded-full border px-2.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide", className)}>
      {children}
    </span>
  );
}

export function StatusPill({ status }: { status: string }) {
  return <Pill className={STATUS_CLASSES[status] || STATUS_CLASSES.open}>{labelize(status)}</Pill>;
}

export function PriorityPill({ priority }: { priority: string }) {
  return <Pill className={PRIORITY_CLASSES[priority] || PRIORITY_CLASSES.medium}>{labelize(priority)}</Pill>;
}

export function FieldSelect({
  value,
  onChange,
  children,
  className,
  disabled,
  label,
}: {
  value: string;
  onChange: (value: string) => void;
  children: ReactNode;
  className?: string;
  disabled?: boolean;
  label: string;
}) {
  return (
    <select
      aria-label={label}
      value={value}
      disabled={disabled}
      onChange={(event) => onChange(event.target.value)}
      className={cx(
        "h-10 rounded-xl border border-white/10 bg-white/[0.07] px-3 text-sm text-white outline-none transition focus:border-purple-300/50 disabled:cursor-not-allowed disabled:opacity-60 [&_option]:bg-slate-950",
        className,
      )}
    >
      {children}
    </select>
  );
}

const MINUTE = 60_000;

/** "5m", "3h 20m", "2d 4h" */
export function formatDuration(ms: number): string {
  const minutes = Math.max(0, Math.round(ms / MINUTE));
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return minutes % 60 ? `${hours}h ${minutes % 60}m` : `${hours}h`;
  const days = Math.floor(hours / 24);
  return hours % 24 ? `${days}d ${hours % 24}h` : `${days}d`;
}

export function sinceMs(value?: string | null, now = Date.now()): number | null {
  const parsed = parseApiDateTime(value);
  return parsed ? now - parsed.getTime() : null;
}

export const relativeTime = (value?: string | null, now = Date.now()) => {
  const ms = sinceMs(value, now);
  if (ms === null) return "-";
  if (ms < MINUTE) return "just now";
  return `${formatDuration(ms)} ago`;
};

/** Response-time tone: no targets are promised to customers, these are internal cues only. */
export const waitTone = (ms: number | null) =>
  ms === null ? "text-purple-100/55" : ms >= 24 * 60 * MINUTE ? "text-rose-300" : ms >= 4 * 60 * MINUTE ? "text-amber-300" : "text-emerald-300";

export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel,
  tone = "danger",
  busy,
  onConfirm,
  onCancel,
}: {
  open: boolean;
  title: string;
  description: ReactNode;
  confirmLabel: string;
  tone?: "danger" | "default";
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Dialog open={open} onOpenChange={(next) => !next && !busy && onCancel()}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle className="text-white">{title}</DialogTitle>
          <DialogDescription className="text-purple-100/70">{description}</DialogDescription>
        </DialogHeader>
        <DialogFooter className="gap-2 sm:gap-2">
          <Button variant="outline" onClick={onCancel} disabled={busy} className="border-white/15 bg-white/5 text-white hover:bg-white/10 hover:text-white">
            Cancel
          </Button>
          <Button
            onClick={onConfirm}
            disabled={busy}
            className={cx("rounded-xl text-white", tone === "danger" ? "bg-rose-600 hover:bg-rose-500" : "bg-gradient-to-r from-brand-purple to-brand-violet hover:opacity-95")}
          >
            {busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
            {confirmLabel}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

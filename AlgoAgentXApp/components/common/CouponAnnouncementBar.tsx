"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { Check, Sparkles, Tag, X } from "lucide-react";
import { couponBarApi, CouponBarConfig } from "@/lib/api/coupon-bar";

function copyTextFallback(text: string) {
  if (typeof document === "undefined") return false;
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.left = "-9999px";
  textarea.style.top = "0";
  document.body.appendChild(textarea);
  textarea.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch {
    copied = false;
  } finally {
    document.body.removeChild(textarea);
  }
  return copied;
}

const DISMISS_KEY = "algoagentx_coupon_bar_dismissed";

interface CouponAnnouncementBarProps {
  /** Slim, dismissible variant for authenticated workspaces. */
  compact?: boolean;
}

export default function CouponAnnouncementBar({ compact = false }: CouponAnnouncementBarProps = {}) {
  const [config, setConfig] = useState<CouponBarConfig | null>(null);
  const [copied, setCopied] = useState(false);
  const [dismissedFor, setDismissedFor] = useState<string | null>(null);

  useEffect(() => {
    if (!compact || typeof window === "undefined") return;
    try {
      setDismissedFor(window.sessionStorage.getItem(DISMISS_KEY));
    } catch {}
  }, [compact]);

  useEffect(() => {
    let alive = true;
    couponBarApi
      .getPublic()
      .then((data) => {
        if (alive) setConfig(data);
      })
      .catch(() => {
        if (alive) setConfig(null);
      });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 1400);
    return () => window.clearTimeout(timer);
  }, [copied]);

  const message = useMemo(() => config?.message?.trim() || "", [config?.message]);
  const code = useMemo(() => config?.code?.trim() || "", [config?.code]);
  const dismissSignature = `${message}::${code}`;
  const shouldShow = Boolean(config?.enabled && message) && !(compact && dismissedFor === dismissSignature);

  const dismiss = useCallback(() => {
    setDismissedFor(dismissSignature);
    try {
      window.sessionStorage.setItem(DISMISS_KEY, dismissSignature);
    } catch {}
  }, [dismissSignature]);

  const handleCopyCode = useCallback(async () => {
    if (!code) return;
    let ok = false;
    try {
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(code);
        ok = true;
      }
    } catch {
      ok = false;
    }
    if (!ok) ok = copyTextFallback(code);
    if (ok) setCopied(true);
  }, [code]);

  const renderItem = useCallback(
    (index: number) => (
      <span
        key={`coupon-marquee-item-${index}`}
        className="mx-8 inline-flex items-center gap-3 whitespace-nowrap text-[13px] font-medium text-white md:text-sm"
      >
        <Sparkles className="h-4 w-4 shrink-0 text-violet-200" />
        <span>{message}</span>
        {code ? (
          <button
            type="button"
            title="Copy coupon code"
            aria-label={`Copy coupon code ${code}`}
            onClick={handleCopyCode}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-white/25 bg-white/15 px-2.5 py-0.5 text-[11px] font-bold uppercase tracking-[0.16em] text-white transition hover:bg-white/25 focus:outline-none focus-visible:ring-2 focus-visible:ring-white/70"
          >
            {copied ? <Check className="h-3.5 w-3.5" /> : <Tag className="h-3.5 w-3.5" />}
            {copied ? "Copied" : code}
          </button>
        ) : null}
      </span>
    ),
    [code, copied, handleCopyCode, message],
  );

  if (!shouldShow) return null;

  if (compact) {
    return (
      <div role="region" aria-label="Announcement" className="relative flex h-9 w-full shrink-0 items-center gap-2 border-b border-white/[0.06] bg-gradient-to-r from-brand-purple/30 via-brand-violet/15 to-transparent pl-3 pr-1 sm:pl-6">
        <div className="flex min-w-0 flex-1 items-center gap-2 overflow-hidden text-xs text-white sm:text-[13px]">
          <Sparkles className="h-3.5 w-3.5 shrink-0 text-violet-200" />
          <span className="truncate">{message}</span>
          {code ? (
            <button
              type="button"
              title="Copy coupon code"
              aria-label={`Copy coupon code ${code}`}
              onClick={handleCopyCode}
              className="inline-flex shrink-0 items-center gap-1 rounded-full border border-white/20 bg-white/10 px-2 py-0.5 text-[10px] font-bold uppercase tracking-[0.14em] text-white hover:bg-white/20"
            >
              {copied ? <Check className="h-3 w-3" /> : <Tag className="h-3 w-3" />}
              {copied ? "Copied" : code}
            </button>
          ) : null}
        </div>
        <button type="button" onClick={dismiss} aria-label="Dismiss announcement" className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-ink-secondary hover:bg-white/10 hover:text-white">
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
    );
  }

  return (
    <div role="region" aria-label="Announcement" className="relative z-30 h-9 w-full overflow-hidden border-b border-white/[0.08] bg-gradient-to-r from-brand-purple via-brand-violet to-[#6D28D9]">
      <div className="coupon-marquee flex h-full min-w-max items-center hover:[animation-play-state:paused]">
        {[0, 1, 2, 3].map(renderItem)}
      </div>
    </div>
  );
}

import { ReactNode } from "react";
import { Lock } from "lucide-react";

import { cx } from "@/components/admin/support/shared";

export const selectClass =
  "h-10 w-full rounded-xl border border-white/10 bg-white/[0.07] px-3 text-sm text-white outline-none focus:border-purple-300/50 [&_option]:bg-slate-950";
export const inputClass =
  "h-10 w-full rounded-xl border border-white/10 bg-white/[0.07] px-3 text-sm text-white outline-none placeholder:text-purple-100/35 focus:border-purple-300/50";
export const textareaClass =
  "w-full rounded-xl border border-white/10 bg-white/[0.07] p-3 text-sm text-white outline-none placeholder:text-purple-100/35 focus:border-purple-300/50";

export function Panel({ title, icon, actions, children, description, className }: { title?: string; icon?: ReactNode; actions?: ReactNode; children: ReactNode; description?: string; className?: string }) {
  return (
    <section className={cx("rounded-3xl border border-white/10 bg-white/[0.03] p-5", className)}>
      {(title || actions) && (
        <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
          <div>
            {title && (
              <h2 className="flex items-center gap-2 text-base font-semibold text-white">
                {icon}
                {title}
              </h2>
            )}
            {description && <p className="mt-1 text-xs text-purple-100/60">{description}</p>}
          </div>
          {actions}
        </div>
      )}
      {children}
    </section>
  );
}

export function Badge({ children, className }: { children: ReactNode; className?: string }) {
  return <span className={cx("inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium capitalize", className || "border-white/10 bg-white/5 text-purple-100/70")}>{children}</span>;
}

export function Stat({ label, value, hint, tone }: { label: string; value: ReactNode; hint?: string; tone?: "warn" | "bad" | "good" }) {
  const toneClass = tone === "bad" ? "text-rose-200" : tone === "warn" ? "text-amber-200" : tone === "good" ? "text-emerald-200" : "text-white";
  return (
    <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-4">
      <p className="text-xs font-medium text-purple-100/60">{label}</p>
      <p className={cx("mt-1 text-2xl font-semibold tabular-nums", toneClass)}>{value}</p>
      {hint && <p className="mt-1 text-[11px] text-purple-100/45">{hint}</p>}
    </div>
  );
}

export function Denied({ title, message }: { title: string; message?: string }) {
  return (
    <div className="rounded-3xl border border-white/10 bg-white/[0.03] p-8 text-center text-purple-100/70">
      <Lock className="mx-auto mb-3 h-10 w-10 text-purple-100/45" />
      <p className="font-semibold text-white">{title}</p>
      <p className="mt-1 text-sm">{message || "Ask an AI settings manager to grant you access in AI Settings → Permissions."}</p>
    </div>
  );
}

export function Tabs<T extends string>({ value, onChange, items }: { value: T; onChange: (v: T) => void; items: Array<{ value: T; label: string; count?: number }> }) {
  return (
    <div role="tablist" className="flex flex-wrap gap-1 rounded-2xl border border-white/10 bg-white/[0.03] p-1">
      {items.map((item) => (
        <button
          key={item.value}
          role="tab"
          type="button"
          aria-selected={value === item.value}
          onClick={() => onChange(item.value)}
          className={cx(
            "rounded-xl px-3 py-1.5 text-sm transition",
            value === item.value ? "bg-brand-violet/80 text-white" : "text-purple-100/70 hover:bg-white/[0.06] hover:text-white",
          )}
        >
          {item.label}
          {item.count !== undefined && <span className="ml-1.5 rounded-full bg-white/10 px-1.5 text-[11px]">{item.count}</span>}
        </button>
      ))}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="rounded-2xl border border-dashed border-white/10 p-6 text-center text-sm text-purple-100/55">{children}</p>;
}

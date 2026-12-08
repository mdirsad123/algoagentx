"use client";

import { Trash2 } from "lucide-react";

import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

export const fieldInputClass =
  "w-full rounded-lg border border-border/60 bg-card/25 px-3 py-2 text-sm text-foreground outline-none transition-colors placeholder:text-muted-foreground focus:border-primary/50 focus:ring-2 focus:ring-primary/30 disabled:opacity-50";

interface NumberFieldProps {
  label: string;
  value: number | null;
  onChange: (value: number) => void;
  min?: number;
  max?: number;
  step?: number;
  suffix?: string;
  hint?: string;
  className?: string;
  /** Empty input reports NaN unless allowEmpty (then reported as NaN for caller to map). */
  placeholder?: string;
}

export function NumberField({ label, value, onChange, min, max, step, suffix, hint, className, placeholder }: NumberFieldProps) {
  return (
    <label className={cn("block space-y-1.5", className)}>
      <span className="text-xs text-muted-foreground">{label}</span>
      <div className="relative">
        <input
          type="number"
          inputMode="decimal"
          value={value === null || Number.isNaN(value) ? "" : value}
          min={min}
          max={max}
          step={step}
          placeholder={placeholder}
          onChange={(event) => onChange(event.target.value === "" ? Number.NaN : Number(event.target.value))}
          className={cn(fieldInputClass, suffix && "pr-10")}
        />
        {suffix ? <span className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-xs text-muted-foreground">{suffix}</span> : null}
      </div>
      {hint ? <span className="block text-[11px] text-muted-foreground">{hint}</span> : null}
    </label>
  );
}

interface SelectFieldProps<T extends string> {
  label?: string;
  value: T;
  options: { value: T; label: string }[];
  onChange: (value: T) => void;
  className?: string;
  ariaLabel?: string;
}

export function SelectField<T extends string>({ label, value, options, onChange, className, ariaLabel }: SelectFieldProps<T>) {
  const select = (
    <select
      value={value}
      aria-label={ariaLabel ?? label}
      onChange={(event) => onChange(event.target.value as T)}
      className={cn(fieldInputClass, "bg-[#111827]")}
    >
      {options.map((option) => (
        <option key={option.value} value={option.value}>
          {option.label}
        </option>
      ))}
    </select>
  );
  if (!label) return <div className={className}>{select}</div>;
  return (
    <label className={cn("block space-y-1.5", className)}>
      <span className="text-xs text-muted-foreground">{label}</span>
      {select}
    </label>
  );
}

export function Toggle({ checked, onChange, label, description }: { checked: boolean; onChange: (value: boolean) => void; label: string; description?: string }) {
  return (
    <label className="flex cursor-pointer items-start gap-3">
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        onClick={() => onChange(!checked)}
        className={cn(
          "relative mt-0.5 inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition-colors",
          checked ? "border-primary/60 bg-primary/70" : "border-border/60 bg-card/40",
        )}
      >
        <span className={cn("inline-block h-3.5 w-3.5 rounded-full bg-white transition-transform", checked ? "translate-x-[18px]" : "translate-x-[3px]")} />
      </button>
      <span>
        <span className="block text-sm text-foreground">{label}</span>
        {description ? <span className="block text-[11px] leading-5 text-muted-foreground">{description}</span> : null}
      </span>
    </label>
  );
}

export function SectionCard({ title, description, actions, children }: { title: string; description?: string; actions?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section className="rounded-xl border border-border/50 bg-card/20 p-5 backdrop-blur-xl">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">{title}</h3>
          {description ? <p className="mt-1 text-xs leading-5 text-muted-foreground">{description}</p> : null}
        </div>
        {actions}
      </div>
      <div className="mt-4">{children}</div>
    </section>
  );
}

/**
 * Shared destructive control for builder rows/cards: a 40px (36px on wide screens)
 * bordered trash button with a hover/focus tooltip and an accessible label.
 */
export function RemoveButton({ label, tooltip, onClick, className }: { label: string; tooltip: string; onClick: () => void; className?: string }) {
  return (
    <TooltipProvider delayDuration={150}>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label={label}
            onClick={onClick}
            className={cn(
              "inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-rose-500/30 bg-rose-500/10 text-rose-300 transition-colors",
              "hover:border-rose-500/60 hover:bg-rose-500/20 hover:text-rose-200",
              "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-rose-400/60 focus-visible:ring-offset-0",
              "md:h-9 md:w-9",
              className,
            )}
          >
            <Trash2 className="h-4 w-4" aria-hidden="true" />
          </button>
        </TooltipTrigger>
        <TooltipContent side="top" className="text-xs">
          {tooltip}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

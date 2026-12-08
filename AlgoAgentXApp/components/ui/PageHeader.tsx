import React from "react";
import { cn } from "@/lib/utils";

interface PageHeaderProps {
  title: string;
  subtitle?: string;
  description?: string;
  actions?: React.ReactNode;
  className?: string;
  floating?: boolean;
}

export const PageHeader: React.FC<PageHeaderProps> = ({
  title,
  subtitle,
  description,
  actions,
  className = "",
  floating = false,
}) => {
  const helperText = subtitle || description;

  return (
    <div
      className={cn(
        "rounded-2xl border border-white/[0.08] bg-gradient-to-br from-navy-800/90 to-navy-900/80 px-4 py-4 shadow-card sm:px-6 sm:py-5",
        floating && "float-glass",
        className
      )}
    >
      <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
        <div className="min-w-0 space-y-1.5">
          <h1 className="truncate text-2xl font-bold tracking-tight text-white sm:text-[1.75rem]">
            {title}
          </h1>
          {helperText && (
            <p className="max-w-3xl text-sm leading-6 text-ink-secondary">
              {helperText}
            </p>
          )}
        </div>
        {actions && (
          <div className="flex shrink-0 flex-wrap items-center gap-2 sm:gap-3">
            {actions}
          </div>
        )}
      </div>
    </div>
  );
};

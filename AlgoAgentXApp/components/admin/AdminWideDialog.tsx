"use client";

import type { ReactNode } from "react";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";

/**
 * Large responsive admin dialog: ~1000px on desktop (never wider than the viewport), nearly
 * full-screen on mobile, max 90vh, sticky header with the close button and a scrolling body.
 *
 * The shared DialogContent ships base classes (grid, max-w-lg, gap-4, p-4/sm:p-6, overflow-y-auto)
 * and ``cn`` does not merge Tailwind classes, so the layout overrides below use ``!`` to win
 * regardless of stylesheet order.
 */
export const WIDE_DIALOG_CLASS = [
  "!flex !flex-col !gap-0 !p-0 !overflow-hidden",
  "!w-[calc(100vw-1rem)] sm:!w-[calc(100vw-2rem)] !max-w-[1000px]",
  "!max-h-[90vh]",
  "border-white/10 bg-navy-800 text-white",
].join(" ");

export function AdminWideDialog({ open, onOpenChange, title, description, icon, children, footer, preventOutsideClose = false }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  description?: ReactNode;
  icon?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
  /** Block closing by outside click (e.g. while there are unsaved edits). */
  preventOutsideClose?: boolean;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className={WIDE_DIALOG_CLASS}
        onInteractOutside={(event) => { if (preventOutsideClose) event.preventDefault(); }}
      >
        <DialogHeader className="sticky top-0 z-10 shrink-0 border-b border-white/10 bg-navy-800/95 px-4 py-4 pr-14 text-left backdrop-blur sm:px-6">
          <DialogTitle className="flex items-center gap-2 text-lg text-white sm:text-xl">{icon}{title}</DialogTitle>
          {description ? <DialogDescription className="text-purple-200">{description}</DialogDescription> : null}
        </DialogHeader>
        <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden px-4 py-5 sm:px-6">{children}</div>
        {footer ? <div className="shrink-0 border-t border-white/10 px-4 py-3 sm:px-6">{footer}</div> : null}
      </DialogContent>
    </Dialog>
  );
}

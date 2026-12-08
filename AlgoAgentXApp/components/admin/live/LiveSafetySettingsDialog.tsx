"use client";

import { useCallback, useState } from "react";
import { ShieldAlert } from "lucide-react";
import { AdminWideDialog } from "@/components/admin/AdminWideDialog";
import { LiveSafetySettingsPanel } from "@/components/admin/live/LiveSafetySettingsPanel";

/**
 * Large scrollable dialog with the complete live safety settings. The panel mounts on open, so
 * every open reads fresh settings; closing with unsaved edits asks for confirmation.
 */
export function LiveSafetySettingsDialog({ open, onOpenChange, onChanged }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onChanged?: () => void;
}) {
  const [dirty, setDirty] = useState(false);

  const requestOpenChange = useCallback((next: boolean) => {
    if (!next && dirty && !window.confirm("You have unsaved safety setting changes. Close without saving?")) return;
    if (!next) setDirty(false);
    onOpenChange(next);
  }, [dirty, onOpenChange]);

  return (
    <AdminWideDialog
      open={open}
      onOpenChange={requestOpenChange}
      preventOutsideClose={dirty}
      icon={<ShieldAlert className="h-5 w-5 shrink-0 text-red-300" />}
      title="Live Trading Safety Settings"
      description="Global access, execution switches, broker sync, demo limits and emergency controls. Every change is authorised and audited on the server."
    >
      {open ? <LiveSafetySettingsPanel onDirtyChange={setDirty} onChanged={onChanged} /> : null}
    </AdminWideDialog>
  );
}

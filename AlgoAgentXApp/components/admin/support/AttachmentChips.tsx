"use client";

import { useEffect, useState } from "react";
import { Download, Eye, Loader2, Paperclip } from "lucide-react";
import { toast } from "sonner";

import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { supportApi, SupportAttachment } from "@/lib/api/support";

const formatBytes = (bytes?: number | null) => {
  const size = Number(bytes || 0);
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
};

// Only raster images and plain text are previewed in-app. The uploaded content type is
// customer-controlled, so the preview type is forced from this allow-list (never HTML/SVG/PDF,
// which could run script or embed content from a same-origin blob URL).
const IMAGE_TYPES: Record<string, string> = { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", webp: "image/webp" };
const TEXT_EXTENSIONS = new Set(["txt", "csv"]);
const MAX_TEXT_PREVIEW = 200_000;

const extensionOf = (name: string) => name.split(".").pop()?.toLowerCase() || "";
const previewKind = (a: SupportAttachment): "image" | "text" | null => {
  const ext = extensionOf(a.original_filename);
  if (IMAGE_TYPES[ext]) return "image";
  if (TEXT_EXTENSIONS.has(ext)) return "text";
  return null;
};

type Preview = { attachment: SupportAttachment; kind: "image" | "text"; url?: string; text?: string; loading: boolean; error?: string };

export function AttachmentChips({ attachments, tone = "default" }: { attachments?: SupportAttachment[]; tone?: "default" | "admin" }) {
  const [busyId, setBusyId] = useState<string | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);

  useEffect(() => () => {
    if (preview?.url) URL.revokeObjectURL(preview.url);
  }, [preview?.url]);

  if (!attachments?.length) return null;

  const download = async (attachment: SupportAttachment) => {
    try {
      setBusyId(attachment.id);
      await supportApi.downloadAttachment(attachment);
    } catch (error: any) {
      toast.error(error?.message || "Unable to download attachment");
    } finally {
      setBusyId(null);
    }
  };

  const openPreview = async (attachment: SupportAttachment) => {
    const kind = previewKind(attachment);
    if (!kind) return download(attachment);
    setPreview({ attachment, kind, loading: true });
    try {
      const blob = await supportApi.fetchAttachmentBlob(attachment);
      if (kind === "image") {
        const safe = new Blob([blob], { type: IMAGE_TYPES[extensionOf(attachment.original_filename)] });
        setPreview({ attachment, kind, url: URL.createObjectURL(safe), loading: false });
      } else {
        const text = await blob.text();
        setPreview({ attachment, kind, text: text.length > MAX_TEXT_PREVIEW ? `${text.slice(0, MAX_TEXT_PREVIEW)}\n… (truncated)` : text, loading: false });
      }
    } catch (error: any) {
      setPreview({ attachment, kind, loading: false, error: error?.message || "Unable to load preview" });
    }
  };

  return (
    <>
      <div className="mt-2.5 flex flex-wrap gap-1.5">
        {attachments.map((attachment) => {
          const canPreview = Boolean(previewKind(attachment));
          return (
            <div
              key={attachment.id}
              className={
                "inline-flex max-w-full items-center gap-1 rounded-lg border text-xs " +
                (tone === "admin" ? "border-purple-300/20 bg-black/20" : "border-white/10 bg-white/5")
              }
            >
              <button
                type="button"
                onClick={() => (canPreview ? openPreview(attachment) : download(attachment))}
                className="inline-flex min-w-0 items-center gap-1.5 rounded-l-lg px-2.5 py-1.5 text-left text-purple-100/85 transition hover:bg-white/10"
                title={canPreview ? "Preview" : "Download"}
              >
                {busyId === attachment.id ? <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" /> : canPreview ? <Eye className="h-3.5 w-3.5 shrink-0 text-purple-200" /> : <Paperclip className="h-3.5 w-3.5 shrink-0 text-purple-200" />}
                <span className="truncate">{attachment.original_filename}</span>
                <span className="shrink-0 text-purple-100/45">{formatBytes(attachment.size_bytes)}</span>
              </button>
              <button
                type="button"
                onClick={() => download(attachment)}
                disabled={busyId === attachment.id}
                aria-label={`Download ${attachment.original_filename}`}
                className="rounded-r-lg border-l border-white/10 px-2 py-1.5 text-purple-100/60 transition hover:bg-white/10 hover:text-white disabled:opacity-50"
              >
                <Download className="h-3.5 w-3.5" />
              </button>
            </div>
          );
        })}
      </div>

      <Dialog open={Boolean(preview)} onOpenChange={(open) => !open && setPreview(null)}>
        <DialogContent className="max-w-3xl">
          <DialogHeader>
            <DialogTitle className="truncate pr-8 text-white">{preview?.attachment.original_filename}</DialogTitle>
            <DialogDescription className="text-purple-100/60">Secure preview · {formatBytes(preview?.attachment.size_bytes)}</DialogDescription>
          </DialogHeader>
          {preview?.loading ? (
            <div className="flex items-center justify-center py-16 text-purple-100/70"><Loader2 className="mr-2 h-5 w-5 animate-spin" /> Loading preview…</div>
          ) : preview?.error ? (
            <p className="text-sm text-rose-200">{preview.error}</p>
          ) : preview?.kind === "image" && preview.url ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={preview.url} alt={preview.attachment.original_filename} className="mx-auto max-h-[65dvh] w-auto rounded-xl border border-white/10 object-contain" />
          ) : (
            <pre className="max-h-[65dvh] overflow-auto whitespace-pre-wrap break-words rounded-xl border border-white/10 bg-black/30 p-4 font-mono text-xs text-purple-50/90">{preview?.text}</pre>
          )}
          {preview && !preview.loading && (
            <button type="button" onClick={() => download(preview.attachment)} className="inline-flex items-center gap-1.5 self-end text-sm font-medium text-purple-200 hover:text-white">
              <Download className="h-4 w-4" /> Download
            </button>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}

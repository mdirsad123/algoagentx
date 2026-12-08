"use client";

import { useRef, useState } from "react";
import { AlertCircle, FileCode2, PencilLine, RefreshCcw, Trash2, UploadCloud } from "lucide-react";

import { Button } from "@/components/ui/button";
import { MAX_PYTHON_UPLOAD_BYTES, formatBytes } from "@/lib/strategy-authoring/python-source";
import type { PythonSource } from "@/types/strategy-authoring";
import { PythonCodeEditor } from "./PythonCodeEditor";
import { SourcePreChecks } from "./SourcePreChecks";

interface PythonUploadPanelProps {
  source: PythonSource | null;
  onChange: (source: PythonSource | null) => void;
  /** Copy the uploaded source into the Python editor for modification. */
  onOpenInEditor: (code: string) => void;
}

/**
 * Reads a .py file's text in the browser. The file is never executed and its
 * filesystem path is never used: only the decoded UTF-8 source is kept.
 */
async function readPythonFile(file: File): Promise<PythonSource> {
  if (!/\.py$/i.test(file.name)) throw new Error("Only .py files are supported.");
  if (file.size === 0) throw new Error("The file is empty.");
  if (file.size > MAX_PYTHON_UPLOAD_BYTES) {
    throw new Error(`File is ${formatBytes(file.size)}. The maximum is ${formatBytes(MAX_PYTHON_UPLOAD_BYTES)}.`);
  }
  const buffer = await file.arrayBuffer();
  let code: string;
  try {
    code = new TextDecoder("utf-8", { fatal: true }).decode(buffer);
  } catch {
    throw new Error("The file is not valid UTF-8 text.");
  }
  if (code.includes("\u0000")) throw new Error("The file looks binary, not Python source.");
  return { code: code.replace(/^﻿/, ""), origin: "UPLOAD", fileName: file.name, sizeBytes: file.size };
}

export function PythonUploadPanel({ source, onChange, onOpenInEditor }: PythonUploadPanelProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [reading, setReading] = useState(false);

  const accept = async (files: FileList | null) => {
    const file = files?.[0];
    if (!file) return;
    setError(null);
    setReading(true);
    try {
      onChange(await readPythonFile(file));
    } catch (err: any) {
      setError(err?.message || "Unable to read the file.");
    } finally {
      setReading(false);
      if (inputRef.current) inputRef.current.value = "";
    }
  };

  const pick = () => inputRef.current?.click();

  const remove = () => {
    if (!window.confirm("Remove the uploaded file from this draft?")) return;
    onChange(null);
    setError(null);
  };

  const lines = source ? source.code.split("\n").length : 0;

  return (
    <div className="space-y-4">
      <input ref={inputRef} type="file" accept=".py,text/x-python" className="hidden" onChange={(event) => void accept(event.target.files)} />

      {!source ? (
        <button
          type="button"
          onClick={pick}
          onDragOver={(event) => {
            event.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(event) => {
            event.preventDefault();
            setDragging(false);
            void accept(event.dataTransfer.files);
          }}
          className={`flex w-full flex-col items-center justify-center gap-3 rounded-xl border border-dashed px-6 py-14 text-center transition-colors ${
            dragging ? "border-primary/60 bg-primary/10" : "border-border/60 bg-card/20 hover:border-primary/40 hover:bg-card/30"
          }`}
        >
          <UploadCloud className="h-9 w-9 text-violet-300" />
          <div>
            <p className="text-sm font-medium text-foreground">{reading ? "Reading file…" : "Drop a .py strategy file here or click to browse"}</p>
            <p className="mt-1 text-xs text-muted-foreground">UTF-8 Python source, up to {formatBytes(MAX_PYTHON_UPLOAD_BYTES)}. The file is read as text and never executed in your browser.</p>
          </div>
        </button>
      ) : (
        <div className="flex flex-col gap-3 rounded-xl border border-border/50 bg-card/20 p-4 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex min-w-0 items-center gap-3">
            <div className="rounded-lg border border-primary/30 bg-primary/10 p-2">
              <FileCode2 className="h-5 w-5 text-violet-300" />
            </div>
            <div className="min-w-0">
              <p className="truncate text-sm font-medium text-foreground" title={source.fileName}>{source.fileName}</p>
              <p className="text-xs text-muted-foreground">
                {formatBytes(source.sizeBytes ?? source.code.length)} · {lines} line{lines === 1 ? "" : "s"}
              </p>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button type="button" variant="outline" onClick={() => onOpenInEditor(source.code)} className="h-9 rounded-lg border-border/60 bg-card/30 px-3 text-xs text-foreground hover:bg-card/50">
              <PencilLine className="mr-1.5 h-3.5 w-3.5" /> Edit in code editor
            </Button>
            <Button type="button" variant="outline" onClick={pick} className="h-9 rounded-lg border-border/60 bg-card/30 px-3 text-xs text-foreground hover:bg-card/50">
              <RefreshCcw className="mr-1.5 h-3.5 w-3.5" /> Replace
            </Button>
            <Button type="button" variant="outline" onClick={remove} className="h-9 rounded-lg border-rose-500/30 bg-rose-500/10 px-3 text-xs text-rose-200 hover:bg-rose-500/20">
              <Trash2 className="mr-1.5 h-3.5 w-3.5" /> Remove
            </Button>
          </div>
        </div>
      )}

      {error ? (
        <div className="flex items-center gap-2 rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
          <AlertCircle className="h-4 w-4 shrink-0" /> {error}
        </div>
      ) : null}

      {source ? (
        <>
          <div>
            <p className="mb-2 text-xs font-medium uppercase tracking-wide text-muted-foreground">Source preview (read-only)</p>
            <PythonCodeEditor value={source.code} readOnly ariaLabel={`Preview of ${source.fileName}`} height="26rem" />
          </div>
          <SourcePreChecks source={source.code} />
        </>
      ) : null}
    </div>
  );
}

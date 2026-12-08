"use client";

import { useState } from "react";
import { Check, ClipboardPaste, Copy, Eraser, FileCode2, WandSparkles } from "lucide-react";

import { Button } from "@/components/ui/button";
import { EXAMPLE_STRATEGY_SOURCE, tidyPythonWhitespace } from "@/lib/strategy-authoring/python-source";
import { PythonCodeEditor } from "./PythonCodeEditor";
import { SourcePreChecks } from "./SourcePreChecks";

interface PythonEditorPanelProps {
  code: string;
  onChange: (code: string) => void;
}

const toolButton = "h-9 rounded-lg border-border/60 bg-card/30 px-3 text-xs text-foreground hover:bg-card/50";

export function PythonEditorPanel({ code, onChange }: PythonEditorPanelProps) {
  const [notice, setNotice] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const flash = (message: string) => {
    setNotice(message);
    window.setTimeout(() => setNotice(null), 3000);
  };

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      flash("Clipboard access was blocked. Select the code and press Ctrl+C instead.");
    }
  };

  const paste = async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (!text) return flash("Clipboard is empty.");
      if (code.trim() && !window.confirm("Replace the current source with the clipboard contents?")) return;
      onChange(text);
    } catch {
      flash("Clipboard read was blocked by the browser. Click in the editor and press Ctrl+V instead.");
    }
  };

  const clear = () => {
    if (code.trim() && !window.confirm("Clear all source code from the editor?")) return;
    onChange("");
  };

  const loadExample = () => {
    if (code.trim() && code !== EXAMPLE_STRATEGY_SOURCE && !window.confirm("Replace the current source with the example strategy?")) return;
    onChange(EXAMPLE_STRATEGY_SOURCE);
  };

  const tidy = () => {
    const next = tidyPythonWhitespace(code);
    if (next === code) return flash("Whitespace is already tidy.");
    onChange(next);
    flash("Normalised tabs, line endings and trailing whitespace.");
  };

  const lines = code ? code.split("\n").length : 0;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" onClick={loadExample} className={toolButton}>
            <FileCode2 className="mr-1.5 h-3.5 w-3.5" /> Load example
          </Button>
          <Button type="button" variant="outline" onClick={copy} className={toolButton}>
            {copied ? <Check className="mr-1.5 h-3.5 w-3.5 text-emerald-300" /> : <Copy className="mr-1.5 h-3.5 w-3.5" />}
            {copied ? "Copied" : "Copy"}
          </Button>
          <Button type="button" variant="outline" onClick={paste} className={toolButton}>
            <ClipboardPaste className="mr-1.5 h-3.5 w-3.5" /> Paste
          </Button>
          <Button type="button" variant="outline" onClick={tidy} className={toolButton} title="Tabs → 4 spaces, trim trailing whitespace, normalise line endings">
            <WandSparkles className="mr-1.5 h-3.5 w-3.5" /> Tidy whitespace
          </Button>
          <Button type="button" variant="outline" onClick={clear} className={`${toolButton} text-rose-200 hover:text-rose-100`}>
            <Eraser className="mr-1.5 h-3.5 w-3.5" /> Clear
          </Button>
        </div>
        <span className="text-xs text-muted-foreground">
          {lines} line{lines === 1 ? "" : "s"} · {code.length.toLocaleString()} chars
        </span>
      </div>

      {notice ? <p className="rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-2 text-xs text-sky-100">{notice}</p> : null}

      <PythonCodeEditor value={code} onChange={onChange} ariaLabel="Python strategy source" height="32rem" />
      <p className="text-[11px] text-muted-foreground">
        Tab / Shift+Tab indent selected lines · Enter keeps indentation · press Esc then Tab to leave the editor.
      </p>

      <SourcePreChecks source={code} />
    </div>
  );
}

"use client";

import { useCallback, useMemo, useRef } from "react";

import { cn } from "@/lib/utils";
import { TOKEN_CLASS, tokenizePython } from "./python-highlight";

/** Above this size highlighting is skipped to keep typing responsive. */
const HIGHLIGHT_LIMIT_CHARS = 250_000;
const INDENT = "    ";

interface PythonCodeEditorProps {
  value: string;
  onChange?: (value: string) => void;
  readOnly?: boolean;
  /** CSS height of the scroll area, e.g. "28rem". */
  height?: string;
  ariaLabel: string;
  className?: string;
}

/**
 * Lightweight Python editor: a transparent <textarea> layered over a
 * tokenised <pre>. Supports Tab / Shift+Tab indentation, auto-indent on
 * Enter and native copy / paste / undo. Press Esc then Tab to move focus out.
 */
export function PythonCodeEditor({ value, onChange, readOnly = false, height = "28rem", ariaLabel, className }: PythonCodeEditorProps) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const preRef = useRef<HTMLPreElement>(null);
  const gutterRef = useRef<HTMLDivElement>(null);
  const releaseTabRef = useRef(false);

  const highlight = value.length <= HIGHLIGHT_LIMIT_CHARS;
  const tokens = useMemo(() => (highlight ? tokenizePython(value) : []), [value, highlight]);
  const lineCount = useMemo(() => value.split("\n").length, [value]);

  const syncScroll = useCallback(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;
    if (preRef.current) {
      preRef.current.scrollTop = textarea.scrollTop;
      preRef.current.scrollLeft = textarea.scrollLeft;
    }
    if (gutterRef.current) gutterRef.current.scrollTop = textarea.scrollTop;
  }, []);

  /** Replace [start, end) with text, preserving native undo where supported. */
  const replaceRange = (textarea: HTMLTextAreaElement, start: number, end: number, text: string, caretStart: number, caretEnd: number) => {
    textarea.focus();
    textarea.setSelectionRange(start, end);
    const inserted = typeof document !== "undefined" && document.execCommand && document.execCommand("insertText", false, text);
    if (!inserted) {
      const next = textarea.value.slice(0, start) + text + textarea.value.slice(end);
      onChange?.(next);
      requestAnimationFrame(() => textarea.setSelectionRange(caretStart, caretEnd));
      return;
    }
    textarea.setSelectionRange(caretStart, caretEnd);
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (readOnly) return;
    const textarea = event.currentTarget;
    const { selectionStart: start, selectionEnd: end, value: text } = textarea;

    if (event.key === "Escape") {
      releaseTabRef.current = true;
      return;
    }
    if (event.key === "Tab") {
      if (releaseTabRef.current) {
        releaseTabRef.current = false;
        return; // let focus move on
      }
      event.preventDefault();
      const lineStart = text.lastIndexOf("\n", start - 1) + 1;
      const multiLine = text.slice(start, end).includes("\n");
      if (!event.shiftKey && !multiLine) {
        replaceRange(textarea, start, end, INDENT, start + INDENT.length, start + INDENT.length);
        return;
      }
      const block = text.slice(lineStart, end);
      const lines = block.split("\n");
      const changed = event.shiftKey
        ? lines.map((line) => line.replace(/^( {1,4}|\t)/, ""))
        : lines.map((line) => INDENT + line);
      const replacement = changed.join("\n");
      const firstDelta = changed[0].length - lines[0].length;
      replaceRange(textarea, lineStart, end, replacement, Math.max(lineStart, start + firstDelta), lineStart + replacement.length);
      return;
    }
    releaseTabRef.current = false;

    if (event.key === "Enter" && !event.shiftKey && !event.ctrlKey && !event.metaKey && !event.altKey) {
      const lineStart = text.lastIndexOf("\n", start - 1) + 1;
      const currentLine = text.slice(lineStart, start);
      let indent = (currentLine.match(/^[ \t]*/) || [""])[0];
      if (/:\s*(#.*)?$/.test(currentLine)) indent += INDENT;
      event.preventDefault();
      const insert = `\n${indent}`;
      replaceRange(textarea, start, end, insert, start + insert.length, start + insert.length);
    }
  };

  const shared = "m-0 whitespace-pre px-4 py-3 font-mono text-[13px] leading-6 [tab-size:4]";

  return (
    <div
      className={cn("relative flex overflow-hidden rounded-xl border border-border/60 bg-[#0b1020]", className)}
      style={{ height }}
    >
      <div
        ref={gutterRef}
        aria-hidden
        className="select-none overflow-hidden border-r border-border/40 bg-black/20 py-3 pl-3 pr-2 text-right font-mono text-[13px] leading-6 text-slate-600"
      >
        {Array.from({ length: lineCount }, (_, index) => (
          <div key={index}>{index + 1}</div>
        ))}
        <div className="h-6" />
      </div>
      <div className="relative min-w-0 flex-1">
        <pre ref={preRef} aria-hidden className={cn(shared, "pointer-events-none absolute inset-0 overflow-hidden text-slate-200")}>
          {highlight
            ? tokens.map((token, index) => (
                <span key={index} className={TOKEN_CLASS[token.kind]}>
                  {token.text}
                </span>
              ))
            : value}
          {/* keeps the last empty line measurable */}
          {"\n "}
        </pre>
        <textarea
          ref={textareaRef}
          value={value}
          readOnly={readOnly}
          aria-label={ariaLabel}
          spellCheck={false}
          autoCapitalize="off"
          autoComplete="off"
          autoCorrect="off"
          wrap="off"
          onChange={(event) => onChange?.(event.target.value)}
          onKeyDown={handleKeyDown}
          onScroll={syncScroll}
          className={cn(
            shared,
            "absolute inset-0 h-full w-full resize-none overflow-auto bg-transparent text-transparent caret-sky-300 outline-none selection:bg-sky-500/30",
            readOnly && "cursor-default",
          )}
        />
      </div>
    </div>
  );
}

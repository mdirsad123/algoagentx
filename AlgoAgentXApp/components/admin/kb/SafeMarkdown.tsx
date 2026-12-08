import { Fragment } from "react";

import { Block, Inline, parseMarkdown } from "./markdown";

/** Renders knowledge-base markdown as React elements only (never raw HTML). */
function InlineText({ parts }: { parts: Inline[] }) {
  return (
    <>
      {parts.map((part, i) => {
        if (part.type === "bold") return <strong key={i} className="font-semibold text-white">{part.text}</strong>;
        if (part.type === "italic") return <em key={i}>{part.text}</em>;
        if (part.type === "code") return <code key={i} className="rounded bg-white/10 px-1 py-0.5 font-mono text-[0.85em]">{part.text}</code>;
        if (part.type === "link")
          return (
            <a key={i} href={part.href} rel="noopener noreferrer" className="text-purple-300 underline underline-offset-2">
              {part.text}
            </a>
          );
        return <Fragment key={i}>{part.text}</Fragment>;
      })}
    </>
  );
}

function BlockView({ block }: { block: Block }) {
  if (block.type === "heading") {
    const cls = block.level === 2 ? "mt-5 text-lg font-semibold text-white" : block.level === 3 ? "mt-4 text-base font-semibold text-white" : "mt-3 text-sm font-semibold text-white";
    const Tag = (`h${block.level}` as unknown) as "h2";
    return <Tag className={cls}><InlineText parts={block.inline} /></Tag>;
  }
  if (block.type === "list") {
    const Tag = block.ordered ? "ol" : "ul";
    return (
      <Tag className={block.ordered ? "ml-5 list-decimal space-y-1" : "ml-5 list-disc space-y-1"}>
        {block.items.map((item, i) => <li key={i}><InlineText parts={item} /></li>)}
      </Tag>
    );
  }
  if (block.type === "code") return <pre className="overflow-x-auto rounded-xl bg-black/30 p-3 font-mono text-xs text-purple-50">{block.text}</pre>;
  return <p><InlineText parts={block.inline} /></p>;
}

export function SafeMarkdown({ source, className }: { source: string; className?: string }) {
  const blocks = parseMarkdown(source);
  if (!blocks.length) return <p className="text-sm italic text-purple-100/50">Nothing to preview yet.</p>;
  return (
    <div data-testid="kb-preview" className={className || "space-y-3 text-sm leading-relaxed text-purple-50/90"}>
      {blocks.map((block, i) => <BlockView key={i} block={block} />)}
    </div>
  );
}

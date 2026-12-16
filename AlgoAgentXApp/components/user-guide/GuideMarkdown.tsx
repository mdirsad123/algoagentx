import Link from "next/link";
import { Fragment } from "react";

import { type Block, type Inline, parseMarkdown } from "@/components/admin/kb/markdown";
import { guideSectionAnchor } from "@/lib/user-guide/guide";

/**
 * Renders a User Guide article. Uses the same safe parser as the knowledge-base preview (React
 * elements only, no raw HTML, same-site links only) and gives every "##" heading the anchor the
 * Support AI Assistant links to.
 */
const plainText = (parts: Inline[]) => parts.map((part) => part.text).join("");

function InlineText({ parts }: { parts: Inline[] }) {
  return (
    <>
      {parts.map((part, i) => {
        if (part.type === "bold") return <strong key={i} className="font-semibold text-white">{part.text}</strong>;
        if (part.type === "italic") return <em key={i}>{part.text}</em>;
        if (part.type === "code") return <code key={i} className="rounded bg-white/10 px-1 py-0.5 font-mono text-[0.85em]">{part.text}</code>;
        if (part.type === "link") {
          const className = "text-purple-300 underline underline-offset-2 hover:text-purple-200";
          // Static documents (e.g. /guides/*.md) open in a new tab; app pages use client navigation.
          if (part.href.startsWith("/guides/"))
            return <a key={i} href={part.href} target="_blank" rel="noopener noreferrer" className={className}>{part.text}</a>;
          return <Link key={i} href={part.href} className={className}>{part.text}</Link>;
        }
        return <Fragment key={i}>{part.text}</Fragment>;
      })}
    </>
  );
}

function BlockView({ block }: { block: Block }) {
  if (block.type === "heading") {
    if (block.level === 2) {
      const id = guideSectionAnchor(plainText(block.inline));
      return (
        <h2 id={id} className="scroll-mt-24 border-t border-white/[0.06] pt-6 text-lg font-semibold text-white first:border-t-0 first:pt-0">
          <a href={`#${id}`} className="hover:underline">
            <InlineText parts={block.inline} />
          </a>
        </h2>
      );
    }
    const Tag = (`h${block.level}` as unknown) as "h3";
    return <Tag className="mt-4 text-base font-semibold text-white"><InlineText parts={block.inline} /></Tag>;
  }
  if (block.type === "list") {
    const Tag = block.ordered ? "ol" : "ul";
    return (
      <Tag className={block.ordered ? "ml-5 list-decimal space-y-1.5" : "ml-5 list-disc space-y-1.5"}>
        {block.items.map((item, i) => <li key={i}><InlineText parts={item} /></li>)}
      </Tag>
    );
  }
  if (block.type === "code") return <pre className="overflow-x-auto rounded-xl bg-black/30 p-3 font-mono text-xs text-purple-50">{block.text}</pre>;
  return <p><InlineText parts={block.inline} /></p>;
}

export function GuideMarkdown({ source }: { source: string }) {
  const blocks = parseMarkdown(source);
  return (
    <div data-testid="guide-article" className="space-y-4 text-sm leading-relaxed text-purple-50/90 sm:text-[15px]">
      {blocks.map((block, i) => <BlockView key={i} block={block} />)}
    </div>
  );
}

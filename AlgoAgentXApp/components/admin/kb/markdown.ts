/**
 * Minimal, safe markdown parser for knowledge-base previews. Produces a small AST that is rendered
 * as React elements (text is always escaped by React; no HTML is ever injected). Supported:
 * ## / ### / #### headings, paragraphs, "- " and "1. " lists, ``` code blocks, **bold**,
 * _italic_, `code`, and [links](/relative-path). Links are kept only for same-site relative paths;
 * any other URL (javascript:, data:, http...) is shown as plain text.
 */

export type Inline =
  | { type: "text"; text: string }
  | { type: "bold"; text: string }
  | { type: "italic"; text: string }
  | { type: "code"; text: string }
  | { type: "link"; text: string; href: string };

export type Block =
  | { type: "heading"; level: 2 | 3 | 4; inline: Inline[] }
  | { type: "paragraph"; inline: Inline[] }
  | { type: "list"; ordered: boolean; items: Inline[][] }
  | { type: "code"; text: string };

export function isSafeHref(href: string): boolean {
  const value = href.trim();
  return /^\/(?!\/)[A-Za-z0-9\-._~/?#=&%+]*$/.test(value) || /^#[A-Za-z0-9\-_]+$/.test(value);
}

// Italic needs a leading start/space (consumed, then given back) so snake_case words stay plain.
const INLINE_RE = /(\*\*[^*\n]+\*\*|`[^`\n]+`|\[[^\]\n]+\]\([^)\s]+\)|(?:^|\s)_[^_\n]+_(?=\s|$|[.,;:!?)]))/g;

export function parseInline(text: string): Inline[] {
  const out: Inline[] = [];
  let last = 0;
  const re = new RegExp(INLINE_RE.source, "g");
  let match: RegExpExecArray | null;
  while ((match = re.exec(text)) !== null) {
    let index = match.index;
    let token = match[0];
    if (/^\s/.test(token)) {
      index += 1;
      token = token.slice(1);
    }
    if (index > last) out.push({ type: "text", text: text.slice(last, index) });
    if (token.startsWith("**")) out.push({ type: "bold", text: token.slice(2, -2) });
    else if (token.startsWith("`")) out.push({ type: "code", text: token.slice(1, -1) });
    else if (token.startsWith("[")) {
      const m = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(token);
      if (m && isSafeHref(m[2])) out.push({ type: "link", text: m[1], href: m[2].trim() });
      else out.push({ type: "text", text: m ? `${m[1]} (${m[2]})` : token });
    } else out.push({ type: "italic", text: token.slice(1, -1) });
    last = index + token.length;
  }
  if (last < text.length) out.push({ type: "text", text: text.slice(last) });
  return out;
}

export function parseMarkdown(source: string): Block[] {
  const lines = (source || "").replace(/\r\n?/g, "\n").split("\n");
  const blocks: Block[] = [];
  let paragraph: string[] = [];
  let list: { ordered: boolean; items: Inline[][] } | null = null;

  const flushParagraph = () => {
    if (paragraph.length) blocks.push({ type: "paragraph", inline: parseInline(paragraph.join(" ")) });
    paragraph = [];
  };
  const flushList = () => {
    if (list) blocks.push({ type: "list", ...list });
    list = null;
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (/^```/.test(line.trim())) {
      flushParagraph();
      flushList();
      const code: string[] = [];
      i++;
      while (i < lines.length && !/^```/.test(lines[i].trim())) code.push(lines[i++]);
      blocks.push({ type: "code", text: code.join("\n") });
      continue;
    }
    const heading = /^(#{1,4})\s+(.+)$/.exec(line);
    if (heading) {
      flushParagraph();
      flushList();
      const level = Math.min(4, Math.max(2, heading[1].length + (heading[1].length === 1 ? 1 : 0))) as 2 | 3 | 4;
      blocks.push({ type: "heading", level, inline: parseInline(heading[2].trim()) });
      continue;
    }
    const bullet = /^\s*[-*]\s+(.*)$/.exec(line);
    const numbered = /^\s*\d+[.)]\s+(.*)$/.exec(line);
    if (bullet || numbered) {
      flushParagraph();
      const ordered = Boolean(numbered);
      if (list && list.ordered !== ordered) flushList();
      if (!list) list = { ordered, items: [] };
      list.items.push(parseInline((bullet || numbered)![1]));
      continue;
    }
    if (!line.trim()) {
      flushParagraph();
      flushList();
      continue;
    }
    flushList();
    paragraph.push(line.trim());
  }
  flushParagraph();
  flushList();
  return blocks;
}

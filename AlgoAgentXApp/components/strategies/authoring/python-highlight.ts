/** Minimal Python tokenizer for display-only syntax highlighting. */

export type TokenKind = "comment" | "string" | "keyword" | "builtin" | "number" | "decorator" | "defname" | "self" | "plain";

export interface Token {
  kind: TokenKind;
  text: string;
}

const KEYWORDS = new Set([
  "False", "None", "True", "and", "as", "assert", "async", "await", "break", "class", "continue", "def", "del",
  "elif", "else", "except", "finally", "for", "from", "global", "if", "import", "in", "is", "lambda", "nonlocal",
  "not", "or", "pass", "raise", "return", "try", "while", "with", "yield", "match", "case",
]);

const BUILTINS = new Set([
  "abs", "all", "any", "bool", "dict", "enumerate", "float", "int", "len", "list", "map", "max", "min", "pow",
  "range", "reversed", "round", "set", "slice", "sorted", "str", "sum", "tuple", "zip", "object", "super",
  "staticmethod", "classmethod", "property", "isinstance", "print", "Exception", "ValueError", "TypeError",
  "pd", "np", "math",
]);

// Order matters: comments and strings first so their contents are not re-tokenised.
const TOKEN_RE =
  /(#[^\n]*)|([rRbBuUfF]{0,2}(?:"""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?))|(@[A-Za-z_][\w.]*)|(\b(?:0[xX][\da-fA-F_]+|\d[\d_]*\.?[\d_]*(?:[eE][+-]?\d+)?|\.\d[\d_]*(?:[eE][+-]?\d+)?)j?\b)|([A-Za-z_]\w*)/g;

export function tokenizePython(source: string): Token[] {
  const tokens: Token[] = [];
  let last = 0;
  let expectName = false;
  TOKEN_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = TOKEN_RE.exec(source))) {
    if (match.index > last) tokens.push({ kind: "plain", text: source.slice(last, match.index) });
    const [text, comment, string, decorator, number, word] = match;
    let kind: TokenKind = "plain";
    if (comment) kind = "comment";
    else if (string) kind = "string";
    else if (decorator) kind = "decorator";
    else if (number) kind = "number";
    else if (word) {
      if (expectName) kind = "defname";
      else if (KEYWORDS.has(word)) kind = "keyword";
      else if (word === "self" || word === "cls") kind = "self";
      else if (BUILTINS.has(word)) kind = "builtin";
    }
    expectName = Boolean(word && (word === "def" || word === "class"));
    tokens.push({ kind, text });
    last = match.index + text.length;
    if (text.length === 0) TOKEN_RE.lastIndex += 1;
  }
  if (last < source.length) tokens.push({ kind: "plain", text: source.slice(last) });
  return tokens;
}

export const TOKEN_CLASS: Record<TokenKind, string> = {
  comment: "text-slate-500 italic",
  string: "text-emerald-300",
  keyword: "text-violet-300 font-medium",
  builtin: "text-sky-300",
  number: "text-amber-300",
  decorator: "text-pink-300",
  defname: "text-yellow-200 font-medium",
  self: "text-rose-300",
  plain: "text-slate-200",
};

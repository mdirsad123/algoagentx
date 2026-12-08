/**
 * Client-side helpers for Python strategy source.
 *
 * The pre-checks here are a fast, best-effort mirror of the rules enforced by
 * AlgoAgentXAPI/app/services/dynamic_strategy_loader.py. They are NOT
 * verification: the server-side AST sandbox (Phase C) is authoritative.
 */

export const ALLOWED_IMPORT_ROOTS = ["pandas", "numpy", "math", "datetime", "statistics", "__future__", "dataclasses", "typing"] as const;

const BANNED_CALL_NAMES = [
  "open", "eval", "exec", "compile", "input", "help", "dir", "globals", "locals", "vars",
  "__import__", "getattr", "setattr", "delattr", "breakpoint", "memoryview",
];

/** Common built-ins absent from the loader's ALLOWED_BUILTINS. */
const UNAVAILABLE_BUILTINS = ["print", "isinstance", "issubclass", "hasattr", "type", "iter", "next", "format", "repr", "callable", "id", "hash", "divmod", "filter", "chr", "ord", "NotImplementedError", "KeyError", "IndexError", "ZeroDivisionError", "RuntimeError"];

export const MAX_PYTHON_UPLOAD_BYTES = 1024 * 1024; // 1 MB

export type CheckLevel = "pass" | "warn" | "fail";

export interface SourceCheck {
  id: string;
  level: CheckLevel;
  label: string;
  detail?: string;
}

/** Remove comments and string literals so pattern checks don't hit text inside them. */
function stripStringsAndComments(source: string): string {
  return source
    .replace(/("""|''')[\s\S]*?\1/g, (m) => m.replace(/[^\n]/g, " "))
    .replace(/(["'])(?:\\.|(?!\1)[^\\\n])*\1/g, (m) => {
      // keep the quotes so `df["Position"]` remains recognisable as a subscript
      return m[0] + m.slice(1, -1).replace(/./g, " ") + m[m.length - 1];
    })
    .replace(/#[^\n]*/g, "");
}

export function runSourcePreChecks(source: string): SourceCheck[] {
  const checks: SourceCheck[] = [];
  const text = source.replace(/\r\n?/g, "\n");
  const code = stripStringsAndComments(text);

  if (!text.trim()) {
    return [{ id: "empty", level: "fail", label: "Source is empty", detail: "Paste, write or upload a strategy class." }];
  }

  // Top-level classes with their own generate(self ...)
  const classMatches = Array.from(code.matchAll(/^class\s+([A-Za-z_]\w*)\s*(\([^)]*\))?\s*:/gm));
  const classNames = classMatches.map((m) => m[1]);
  if (!classNames.length) {
    checks.push({ id: "class", level: "fail", label: "No top-level strategy class", detail: "Define `class Strategy:` (or one class) at the top level." });
  } else {
    const withGenerate: string[] = [];
    classMatches.forEach((match, index) => {
      const start = match.index ?? 0;
      const end = index + 1 < classMatches.length ? classMatches[index + 1].index ?? code.length : code.length;
      if (/^\s+def\s+generate\s*\(\s*self\s*[,)]/m.test(code.slice(start, end))) withGenerate.push(match[1]);
    });
    if (!withGenerate.length) {
      checks.push({ id: "generate", level: "fail", label: "No class defines generate(self)", detail: `Found: ${classNames.join(", ")}` });
    } else if (withGenerate.length > 1 && !withGenerate.includes("Strategy")) {
      checks.push({
        id: "generate",
        level: "fail",
        label: "Multiple strategy classes",
        detail: `${withGenerate.join(", ")} all define generate(). Rename the intended class to \`Strategy\`.`,
      });
    } else {
      const chosen = withGenerate.includes("Strategy") ? "Strategy" : withGenerate[0];
      checks.push({ id: "generate", level: "pass", label: `Strategy class: ${chosen}`, detail: "Defines its own generate(self)." });
    }
    if (!/def\s+__init__\s*\(\s*self\s*,\s*df\b/.test(code)) {
      checks.push({
        id: "init",
        level: "warn",
        label: "Constructor signature",
        detail: "The engine calls YourClass(df, **params). Use `def __init__(self, df, ...)` (or inherit BaseStrategy).",
      });
    }
  }

  // Imports
  const disallowed = new Set<string>();
  for (const match of Array.from(code.matchAll(/^\s*import\s+([^\n]+)/gm))) {
    for (const part of match[1].split(",")) {
      const root = part.trim().split(/\s+/)[0].split(".")[0];
      if (root && !(ALLOWED_IMPORT_ROOTS as readonly string[]).includes(root)) disallowed.add(root);
    }
  }
  for (const match of Array.from(code.matchAll(/^\s*from\s+(\.*)([\w.]*)\s+import\s+([^\n]+)/gm))) {
    const [, dots, module, names] = match;
    if (dots === "." && module === "base_strategy") {
      if (names.replace(/[()\s]/g, "") !== "BaseStrategy") disallowed.add(".base_strategy (only BaseStrategy)");
      continue;
    }
    if (dots === "" && module === "strategies.base_strategy") {
      disallowed.add("strategies.base_strategy → use `from .base_strategy import BaseStrategy`");
      continue;
    }
    if (dots === "" && module === "strategies.v96_native_runtime") continue;
    const root = module.split(".")[0];
    if (dots || !(ALLOWED_IMPORT_ROOTS as readonly string[]).includes(root)) disallowed.add(`${dots}${module}`);
  }
  checks.push(
    disallowed.size
      ? { id: "imports", level: "fail", label: "Disallowed imports", detail: `${Array.from(disallowed).join(", ")}. Allowed: ${ALLOWED_IMPORT_ROOTS.join(", ")}.` }
      : { id: "imports", level: "pass", label: "Imports allowed by the sandbox" },
  );

  // Banned calls / dunder access
  // Backend rule: any bare Name in the list is rejected, and so is an
  // attribute *call* such as `x.open(...)`. Plain attribute reads are allowed.
  const banned = BANNED_CALL_NAMES.filter(
    (name) => new RegExp(`(^|[^\\w.])${name}\\b`, "m").test(code) || new RegExp(`\\.${name}\\s*\\(`).test(code),
  );
  const dunder = Array.from(code.matchAll(/\.(__\w+__)/g))
    .map((m) => m[1])
    .filter((name) => name !== "__init__");
  const blocked = Array.from(new Set([...banned, ...dunder]));
  checks.push(
    blocked.length
      ? { id: "calls", level: "fail", label: "Blocked names or attributes", detail: blocked.join(", ") }
      : { id: "calls", level: "pass", label: "No blocked calls or dunder attributes" },
  );

  // Built-ins the sandbox does not provide: they pass the AST check but raise NameError at run time.
  const missing = UNAVAILABLE_BUILTINS.filter((name) => new RegExp(`(^|[^\\w.])${name}\\s*\\(`, "m").test(code));
  if (missing.length) {
    checks.push({
      id: "builtins",
      level: "warn",
      label: "Built-ins not available in the sandbox",
      detail: `${missing.join(", ")} will raise NameError when the strategy runs.`,
    });
  }

  // Position output. String contents are blanked in `code`, so search the
  // source with only docstrings and comment lines removed.
  const withStrings = text.replace(/("""|''')[\s\S]*?\1/g, "").replace(/^\s*#[^\n]*/gm, "");
  checks.push(
    /["']Position["']/.test(withStrings)
      ? { id: "position", level: "pass", label: "Writes a Position column" }
      : { id: "position", level: "fail", label: "No Position column", detail: "generate() must return a DataFrame with a `Position` column (1 / -1 / 0)." },
  );

  // Look-ahead heuristics
  if (/\.shift\(\s*-\s*\d+/.test(code)) {
    checks.push({ id: "lookahead", level: "warn", label: "Possible look-ahead", detail: "shift(-n) reads future candles. Signals must use only current and past bars." });
  }
  if (/center\s*=\s*True/.test(code)) {
    checks.push({ id: "lookahead-center", level: "warn", label: "Centered rolling window", detail: "rolling(..., center=True) uses future candles." });
  }
  if (/\b(talib|pandas_ta|ta)\b\s*\./.test(code)) {
    checks.push({ id: "ta", level: "fail", label: "External TA library used", detail: "talib / pandas_ta are not available. Compute indicators with pandas/numpy." });
  }

  return checks;
}

export function summarizeChecks(checks: SourceCheck[]): CheckLevel {
  if (checks.some((check) => check.level === "fail")) return "fail";
  if (checks.some((check) => check.level === "warn")) return "warn";
  return "pass";
}

/**
 * Whitespace-only tidy: normalises line endings, converts tabs to 4 spaces,
 * strips trailing spaces, collapses 3+ blank lines and ensures a final newline.
 * It does not reformat code (no black/autopep8 in the browser).
 */
export function tidyPythonWhitespace(source: string): string {
  const lines = source
    .replace(/\r\n?/g, "\n")
    .split("\n")
    .map((line) => line.replace(/\t/g, "    ").replace(/[  ]+$/g, ""));
  const out: string[] = [];
  let blank = 0;
  for (const line of lines) {
    blank = line === "" ? blank + 1 : 0;
    if (blank <= 2) out.push(line);
  }
  while (out.length && out[out.length - 1] === "") out.pop();
  while (out.length && out[0] === "") out.shift();
  return out.length ? `${out.join("\n")}\n` : "";
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export const EXAMPLE_STRATEGY_SOURCE = `"""
EMA trend + RSI filter — AlgoAgentX example strategy.

Contract (see STRATEGY_AUTHORING_GUIDE.md):
  * The engine calls Strategy(df, **params) then strategy.generate().
  * df has columns Date, Open, High, Low, Close, Volume (oldest row first).
  * generate() returns the DataFrame with a Position column:
        1 = LONG entry signal, -1 = SHORT entry signal, 0 = no new entry.
    The engine enters on the NEXT candle's open; SL/TP come from runtime config.
"""
import numpy as np
import pandas as pd


class Strategy:
    def __init__(self, df, fast_period=9, slow_period=21, rsi_period=14, rsi_level=50, **kwargs):
        self.df = df.copy()
        self.fast_period = int(fast_period)
        self.slow_period = int(slow_period)
        self.rsi_period = int(rsi_period)
        self.rsi_level = float(rsi_level)

    def generate(self):
        df = self.df.copy()
        close = df["Close"]

        # Indicators (causal: only current and past candles)
        df["ema_fast"] = close.ewm(span=self.fast_period, adjust=False, min_periods=self.fast_period).mean()
        df["ema_slow"] = close.ewm(span=self.slow_period, adjust=False, min_periods=self.slow_period).mean()

        delta = close.diff()
        gain = delta.clip(lower=0).ewm(alpha=1.0 / self.rsi_period, adjust=False, min_periods=self.rsi_period).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1.0 / self.rsi_period, adjust=False, min_periods=self.rsi_period).mean()
        df["rsi"] = 100 - 100 / (1 + gain / loss.replace(0, np.nan))

        cross_up = (df["ema_fast"] > df["ema_slow"]) & (df["ema_fast"].shift(1) <= df["ema_slow"].shift(1))
        cross_down = (df["ema_fast"] < df["ema_slow"]) & (df["ema_fast"].shift(1) >= df["ema_slow"].shift(1))

        long_signal = (cross_up & (df["rsi"] > self.rsi_level)).fillna(False)
        short_signal = (cross_down & (df["rsi"] < self.rsi_level)).fillna(False)

        # Warm-up: ignore signals until the slowest indicator has settled.
        warmup = max(self.slow_period, self.rsi_period) * 3
        ready = pd.Series(np.arange(len(df)) >= warmup, index=df.index)

        df["Position"] = 0
        df.loc[ready & long_signal, "Position"] = 1
        df.loc[ready & short_signal, "Position"] = -1
        df["Position"] = df["Position"].astype(int)

        df["signal_reason"] = None
        df.loc[df["Position"] == 1, "signal_reason"] = "EMA cross up + RSI above level"
        df.loc[df["Position"] == -1, "signal_reason"] = "EMA cross down + RSI below level"
        return df
`;

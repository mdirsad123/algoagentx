"use client";

import { ReactNode, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  ClipboardCopy,
  FileText,
  Gauge,
  Info,
  Languages,
  ListChecks,
  Loader2,
  Lock,
  RefreshCcw,
  Search,
  Sparkles,
  Tags,
  Wand2,
} from "lucide-react";
import { toast } from "sonner";

import { aiQualityApi, FEEDBACK_OPTIONS, FeedbackRating } from "@/lib/api/admin-kb";

import { Textarea } from "@/components/ui/textarea";
import {
  ACTION_OPERATION,
  adminCopilotApi,
  AnalysisResult,
  ClassificationResult,
  CopilotAction,
  CopilotOperation,
  CopilotResponse,
  CopilotRunOptions,
  CopilotStatus,
  NextStepsResult,
  ReplyResult,
  SentimentResult,
  SummaryResult,
  TranslationResult,
} from "@/lib/api/admin-copilot";
import type { SupportTicket } from "@/lib/api/support";
import {
  analysisToText,
  asInternalNote,
  blockedReason,
  classificationChanges,
  CopilotErrorView,
  describeCopilotError,
  newIdempotencyKey,
  nextStepsToText,
  summaryToText,
  usageLine,
} from "./copilot-logic";
import { categoryLabel, cx, formatDate, labelize } from "./shared";

const ACTIONS: Array<{ action: CopilotAction; label: string; short: string; icon: typeof Sparkles }> = [
  { action: "summary", label: "AI Summary", short: "Summary", icon: FileText },
  { action: "analyze", label: "Analyze issue", short: "Analyze", icon: Search },
  { action: "reply-draft", label: "Generate reply", short: "Reply", icon: Wand2 },
  { action: "next-steps", label: "Next steps", short: "Next steps", icon: ListChecks },
  { action: "classify", label: "Classify ticket", short: "Classify", icon: Tags },
  { action: "sentiment", label: "Sentiment & urgency", short: "Sentiment", icon: Gauge },
  { action: "translate", label: "Translate", short: "Translate", icon: Languages },
];

const CONFIDENCE_CLASSES: Record<string, string> = {
  high: "border-emerald-400/30 bg-emerald-500/15 text-emerald-100",
  medium: "border-amber-400/30 bg-amber-500/15 text-amber-100",
  low: "border-white/15 bg-white/10 text-purple-100",
};
const PRIORITY_TONE: Record<string, string> = {
  high: "text-rose-200",
  medium: "text-amber-200",
  low: "text-purple-100/70",
  critical: "text-rose-200",
  urgent: "text-rose-200",
};

const selectClass =
  "h-8 rounded-lg border border-white/10 bg-white/[0.07] px-2 text-xs text-white outline-none focus:border-purple-300/50 disabled:opacity-60 [&_option]:bg-slate-950";

export interface CopilotPanelProps {
  ticket: SupportTicket;
  status: CopilotStatus | null;
  /** Current reply composer text (translation source). */
  replyDraft: string;
  /** Put text into the existing reply composer. The admin still clicks the existing Send reply. */
  onInsertReply: (text: string, mode: "replace" | "append", usageId?: string) => void;
  /** Put text into the internal-note composer (the admin saves it). */
  onInsertNote: (text: string) => void;
  /** Ask the admin to confirm, then apply through the existing ticket update API. */
  onApplyClassification: (changes: { category?: string; priority?: string }) => void;
  /** Called after every request so the remaining allowance can refresh. */
  onUsed?: () => void;
  /** Initial UI state for previews and tests (never triggers a request). */
  initialState?: {
    action?: CopilotAction;
    results?: Partial<Record<CopilotAction, CopilotResponse>>;
    errors?: Partial<Record<CopilotAction, CopilotErrorView>>;
    running?: Partial<Record<CopilotAction, boolean>>;
  };
}

function Section({ title, tone, icon, children }: { title: string; tone?: "fact" | "hypothesis" | "warn" | "private"; icon?: ReactNode; children: ReactNode }) {
  const toneClass =
    tone === "fact"
      ? "border-emerald-400/20 bg-emerald-500/[0.06]"
      : tone === "hypothesis"
        ? "border-amber-400/20 bg-amber-500/[0.06]"
        : tone === "warn"
          ? "border-rose-400/20 bg-rose-500/[0.06]"
          : tone === "private"
            ? "border-dashed border-amber-300/35 bg-amber-500/10"
            : "border-white/10 bg-white/[0.03]";
  return (
    <section className={cx("rounded-xl border p-3", toneClass)}>
      <h5 className="mb-1.5 flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-purple-100/65">
        {icon}
        {title}
      </h5>
      <div className="space-y-1 text-[13px] leading-relaxed text-purple-50/90">{children}</div>
    </section>
  );
}

function List({ items, empty }: { items?: string[]; empty?: string }) {
  if (!items?.length) return empty ? <p className="text-xs text-purple-100/45">{empty}</p> : null;
  return (
    <ul className="list-disc space-y-0.5 pl-4">
      {items.map((item, i) => (
        <li key={i}>{item}</li>
      ))}
    </ul>
  );
}

function SmallButton({ onClick, children, disabled, tone = "default", title }: { onClick: () => void; children: ReactNode; disabled?: boolean; tone?: "default" | "primary" | "note"; title?: string }) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      title={title}
      className={cx(
        "inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-50",
        tone === "primary"
          ? "bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:opacity-95"
          : tone === "note"
            ? "border border-amber-300/30 bg-amber-500/15 text-amber-50 hover:bg-amber-500/25"
            : "border border-white/10 bg-white/5 text-purple-50 hover:bg-white/10",
      )}
    >
      {children}
    </button>
  );
}

async function copyText(text: string, label = "Copied") {
  try {
    await navigator.clipboard.writeText(text);
    toast.success(label);
  } catch {
    toast.error("Clipboard is not available in this browser");
  }
}

export function CopilotPanel({ ticket, status, replyDraft, onInsertReply, onInsertNote, onApplyClassification, onUsed, initialState }: CopilotPanelProps) {
  const [active, setActive] = useState<CopilotAction>(initialState?.action || "summary");
  const [results, setResults] = useState<Partial<Record<CopilotAction, CopilotResponse>>>(initialState?.results || {});
  const [errors, setErrors] = useState<Partial<Record<CopilotAction, CopilotErrorView>>>(initialState?.errors || {});
  const [running, setRunning] = useState<Partial<Record<CopilotAction, boolean>>>(initialState?.running || {});
  const inFlight = useRef<Set<CopilotAction>>(new Set());

  // Reply options
  const [language, setLanguage] = useState("English");
  const [tone, setTone] = useState<"professional" | "friendly">("professional");
  const [length, setLength] = useState<"short" | "detailed">("short");
  const [audience, setAudience] = useState<"technical" | "non_technical">("non_technical");
  const [instructions, setInstructions] = useState("");
  const [draft, setDraft] = useState(() => (initialState?.results?.["reply-draft"]?.result as ReplyResult | undefined)?.reply || "");

  // Translation options
  const customerMessages = useMemo(() => (ticket.messages || []).filter((m) => m.sender_role === "user" && !m.id.endsWith("-root")), [ticket.messages]);
  const [translateSource, setTranslateSource] = useState<string>("draft");
  const [targetLanguage, setTargetLanguage] = useState("English");
  const [customText, setCustomText] = useState("");

  useEffect(() => {
    if (translateSource === "draft" && !replyDraft.trim() && customerMessages.length) setTranslateSource(`msg:${customerMessages[customerMessages.length - 1].id}`);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [customerMessages.length]);

  const languages = status?.languages?.length ? status.languages : ["English"];

  /** Hand text to the composer and record the draft outcome (AS-4 quality metrics; best effort). */
  const insertReply = (text: string, mode: "replace" | "append", usageId?: string) => {
    onInsertReply(text, mode, usageId);
    if (usageId) aiQualityApi.outcome(usageId, "inserted").catch(() => undefined);
  };
  const discardDraft = (usageId?: string) => {
    setDraft("");
    if (usageId) aiQualityApi.outcome(usageId, "discarded").catch(() => undefined);
  };

  const run = async (action: CopilotAction) => {
    const operation = ACTION_OPERATION[action];
    if (inFlight.current.has(action)) return; // a second click while running is ignored
    const blocked = blockedReason(status, operation);
    if (blocked) {
      toast.error(blocked);
      return;
    }
    let options: CopilotRunOptions = {};
    if (action === "reply-draft") options = { language, tone, length, audience, instructions: instructions.trim() };
    if (action === "translate") {
      if (translateSource.startsWith("msg:")) options = { text_source: "customer_message", message_id: translateSource.slice(4), target_language: targetLanguage };
      else {
        const text = translateSource === "draft" ? replyDraft : customText;
        if (!text.trim()) {
          toast.error(translateSource === "draft" ? "The reply composer is empty." : "Enter text to translate.");
          return;
        }
        options = { text_source: translateSource === "draft" ? "draft" : "custom", text: text.slice(0, 6000), target_language: targetLanguage };
      }
    }
    inFlight.current.add(action);
    setRunning((prev) => ({ ...prev, [action]: true }));
    setErrors((prev) => ({ ...prev, [action]: undefined }));
    try {
      const response = await adminCopilotApi.run(ticket.id, action, options, newIdempotencyKey());
      setResults((prev) => ({ ...prev, [action]: response }));
      if (action === "reply-draft") setDraft((response.result as ReplyResult).reply);
    } catch (err) {
      setErrors((prev) => ({ ...prev, [action]: describeCopilotError(err) }));
    } finally {
      inFlight.current.delete(action);
      setRunning((prev) => ({ ...prev, [action]: false }));
      onUsed?.();
    }
  };

  const operation = ACTION_OPERATION[active];
  const blocked = blockedReason(status, operation);
  const response = results[active];
  const error = errors[active];
  const busy = Boolean(running[active]);
  const meta = ACTIONS.find((a) => a.action === active)!;

  const generateLabel = response ? "Generate again" : active === "reply-draft" ? "Generate reply" : active === "translate" ? "Translate" : `Run ${meta.short.toLowerCase()}`;

  return (
    <div className="flex h-full min-h-0 flex-col gap-3" data-testid="copilot-panel">
      {/* Header */}
      <div className="rounded-2xl border border-purple-300/20 bg-gradient-to-br from-purple-500/15 to-violet-500/5 p-3">
        <div className="flex items-center justify-between gap-2">
          <h4 className="flex items-center gap-2 text-sm font-semibold text-white">
            <Sparkles className="h-4 w-4 text-purple-200" /> AI Copilot
          </h4>
          {status?.primary_provider && (
            <span className="truncate text-[10px] text-purple-100/60" title={status.primary_model || ""}>
              {status.primary_label}
              {status.fallback_provider ? " + fallback" : ""}
            </span>
          )}
        </div>
        {status && status.permissions.use_copilot && status.enabled && status.configured && (
          <p className="mt-1 text-[11px] text-purple-100/55">
            {status.limits.remaining_today_for_me} of {status.limits.daily_per_admin} requests left today
          </p>
        )}
        <p className="mt-1 flex items-start gap-1 text-[10px] leading-snug text-purple-100/45">
          <Info className="mt-px h-3 w-3 shrink-0" /> Suggestions only. Nothing is sent to the customer or changed on the ticket without you.
        </p>
      </div>

      {/* Actions */}
      <div className="grid grid-cols-4 gap-1.5 sm:grid-cols-7 2xl:grid-cols-4" role="tablist" aria-label="Copilot actions">
        {ACTIONS.map(({ action, short, label, icon: Icon }) => {
          const opDisabled = status ? !status.operations[ACTION_OPERATION[action]]?.enabled : false;
          return (
            <button
              key={action}
              type="button"
              role="tab"
              aria-selected={active === action}
              title={opDisabled ? `${label} is turned off` : label}
              onClick={() => setActive(action)}
              className={cx(
                "relative flex flex-col items-center gap-1 rounded-xl border px-1 py-2 text-[10px] font-medium transition",
                active === action ? "border-purple-300/40 bg-purple-500/20 text-white" : "border-white/10 bg-white/[0.03] text-purple-100/70 hover:bg-white/10",
                opDisabled && "opacity-40",
              )}
            >
              {running[action] ? <Loader2 className="h-4 w-4 animate-spin" /> : <Icon className="h-4 w-4" />}
              <span className="leading-tight">{short}</span>
              {results[action] && !running[action] && <span className="absolute right-1 top-1 h-1.5 w-1.5 rounded-full bg-emerald-400" />}
            </button>
          );
        })}
      </div>

      {/* Body */}
      <div className="min-h-0 flex-1 space-y-2.5 overflow-y-auto pr-0.5">
        {/* Options */}
        {active === "reply-draft" && (
          <div className="grid grid-cols-2 gap-1.5 rounded-xl border border-white/10 bg-white/[0.03] p-2.5">
            <select aria-label="Reply language" value={language} onChange={(e) => setLanguage(e.target.value)} className={selectClass}>
              {languages.map((l) => <option key={l} value={l}>{l}</option>)}
            </select>
            <select aria-label="Tone" value={tone} onChange={(e) => setTone(e.target.value as typeof tone)} className={selectClass}>
              <option value="professional">Professional</option>
              <option value="friendly">Friendly</option>
            </select>
            <select aria-label="Length" value={length} onChange={(e) => setLength(e.target.value as typeof length)} className={selectClass}>
              <option value="short">Short</option>
              <option value="detailed">Detailed</option>
            </select>
            <select aria-label="Audience" value={audience} onChange={(e) => setAudience(e.target.value as typeof audience)} className={selectClass}>
              <option value="non_technical">Non-technical</option>
              <option value="technical">Technical</option>
            </select>
            <input
              value={instructions}
              onChange={(e) => setInstructions(e.target.value.slice(0, 500))}
              placeholder="Optional guidance (e.g. mention reset link expiry)"
              className="col-span-2 h-8 rounded-lg border border-white/10 bg-white/[0.07] px-2 text-xs text-white outline-none placeholder:text-purple-100/40 focus:border-purple-300/50"
            />
          </div>
        )}
        {active === "translate" && (
          <div className="space-y-1.5 rounded-xl border border-white/10 bg-white/[0.03] p-2.5">
            <div className="grid grid-cols-2 gap-1.5">
              <select aria-label="Text to translate" value={translateSource} onChange={(e) => setTranslateSource(e.target.value)} className={selectClass}>
                <option value="draft">My reply draft</option>
                {customerMessages.map((m, i) => (
                  <option key={m.id} value={`msg:${m.id}`}>
                    Customer #{i + 1}: {m.message.slice(0, 40)}
                  </option>
                ))}
                <option value="custom">Custom text</option>
              </select>
              <select aria-label="Target language" value={targetLanguage} onChange={(e) => setTargetLanguage(e.target.value)} className={selectClass}>
                {languages.map((l) => <option key={l} value={l}>To {l}</option>)}
              </select>
            </div>
            {translateSource === "custom" && (
              <Textarea value={customText} onChange={(e) => setCustomText(e.target.value.slice(0, 6000))} placeholder="Text to translate" className="min-h-[70px] rounded-lg border-white/10 bg-white/[0.07] text-xs text-white" />
            )}
          </div>
        )}

        {blocked ? (
          <div className="flex items-start gap-2 rounded-xl border border-white/10 bg-white/[0.04] p-3 text-xs text-purple-100/75" data-testid="copilot-blocked">
            <Lock className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>{blocked}</span>
          </div>
        ) : (
          <button
            type="button"
            onClick={() => run(active)}
            disabled={busy}
            className="flex h-9 w-full items-center justify-center gap-2 rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet text-sm font-semibold text-white transition hover:opacity-95 disabled:cursor-wait disabled:opacity-60"
          >
            {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : response ? <RefreshCcw className="h-4 w-4" /> : <Sparkles className="h-4 w-4" />}
            {busy ? "Working…" : generateLabel}
          </button>
        )}

        {busy && !response && (
          <div className="space-y-2" aria-live="polite">
            <p className="text-center text-[11px] text-purple-100/55">Reading the ticket and approved documentation…</p>
            {Array.from({ length: 3 }).map((_, i) => <div key={i} className="h-14 animate-pulse rounded-xl border border-white/10 bg-white/5" />)}
          </div>
        )}

        {error && !busy && (
          <div className={cx("rounded-xl border p-3 text-xs", error.kind === "quota" || error.kind === "disabled" || error.kind === "not_configured" ? "border-amber-300/25 bg-amber-500/10 text-amber-50" : "border-rose-300/25 bg-rose-500/10 text-rose-50")} role="alert" data-testid="copilot-error">
            <p className="flex items-center gap-1.5 font-semibold"><AlertTriangle className="h-3.5 w-3.5" /> {error.title}</p>
            <p className="mt-1 opacity-90">{error.message}</p>
            {error.retryable && (
              <button type="button" onClick={() => run(active)} className="mt-2 inline-flex items-center gap-1 rounded-lg bg-white/10 px-2.5 py-1 font-medium hover:bg-white/15">
                <RefreshCcw className="h-3 w-3" /> Retry
              </button>
            )}
          </div>
        )}

        {response && (
          <div className={cx("space-y-2.5", busy && "opacity-60")}>
            {active === "summary" && <SummaryView data={response.result as SummaryResult} onInsertNote={onInsertNote} />}
            {active === "analyze" && <AnalysisView data={response.result as AnalysisResult} onInsertNote={onInsertNote} />}
            {active === "reply-draft" && (
              <ReplyView data={response.result as ReplyResult} draft={draft} setDraft={setDraft} usageId={response.usage_id} onInsertReply={insertReply} onDiscard={discardDraft} />
            )}
            {active === "next-steps" && <NextStepsView data={response.result as NextStepsResult} onInsertNote={onInsertNote} />}
            {active === "classify" && (
              <ClassificationView data={response.result as ClassificationResult} ticket={ticket} onApply={onApplyClassification} />
            )}
            {active === "sentiment" && <SentimentView data={response.result as SentimentResult} />}
            {active === "translate" && (
              <TranslationView data={response.result as TranslationResult} fromDraft={translateSource === "draft"} usageId={response.usage_id} onInsertReply={insertReply} />
            )}
            <ResultFooter response={response} />
          </div>
        )}

        {!response && !busy && !error && !blocked && (
          <p className="px-1 text-center text-[11px] text-purple-100/45">Nothing generated yet for this ticket. AI runs only when you click.</p>
        )}
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ result views

function SummaryView({ data, onInsertNote }: { data: SummaryResult; onInsertNote: (text: string) => void }) {
  const text = summaryToText(data);
  return (
    <>
      <Section title="Summary" icon={<FileText className="h-3 w-3" />}>
        <p>{data.summary}</p>
      </Section>
      <Section title="Original problem"><p>{data.original_problem}</p></Section>
      {data.key_history?.length > 0 && <Section title="History"><List items={data.key_history} /></Section>}
      <Section title="Already tried"><List items={data.attempted_steps} empty="Nothing recorded yet." /></Section>
      {data.unresolved_issue && <Section title="Unresolved" tone="warn"><p>{data.unresolved_issue}</p></Section>}
      {data.missing_information?.length > 0 && <Section title="Still needed from customer" tone="hypothesis"><List items={data.missing_information} /></Section>}
      {data.status_note && <p className="px-1 text-xs text-purple-100/65">{data.status_note}</p>}
      <div className="flex flex-wrap gap-1.5">
        <SmallButton onClick={() => copyText(text, "Summary copied")}><ClipboardCopy className="h-3.5 w-3.5" /> Copy</SmallButton>
        <SmallButton tone="note" onClick={() => onInsertNote(asInternalNote("ticket summary", text))}><Lock className="h-3.5 w-3.5" /> Insert into internal note</SmallButton>
      </div>
    </>
  );
}

function AnalysisView({ data, onInsertNote }: { data: AnalysisResult; onInsertNote: (text: string) => void }) {
  const text = analysisToText(data);
  return (
    <>
      <Section title="Problem"><p>{data.problem}</p></Section>
      <Section title="Confirmed facts" tone="fact" icon={<CheckCircle2 className="h-3 w-3 text-emerald-300" />}>
        {data.facts?.length ? (
          <ul className="space-y-1">
            {data.facts.map((f, i) => (
              <li key={i} className="flex gap-1.5">
                <span className="mt-0.5 shrink-0 rounded bg-black/20 px-1 text-[9px] uppercase text-emerald-200">{labelize(f.source)}</span>
                <span>{f.statement}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-xs text-purple-100/50">No confirmed facts identified.</p>
        )}
      </Section>
      <Section title="Possible causes (hypotheses)" tone="hypothesis" icon={<AlertTriangle className="h-3 w-3 text-amber-300" />}>
        {data.hypotheses?.length ? (
          <ol className="space-y-2">
            {data.hypotheses.map((h, i) => (
              <li key={i}>
                <div className="flex items-start justify-between gap-2">
                  <span className="font-medium text-white">{h.cause}</span>
                  <span className={cx("shrink-0 rounded-full border px-1.5 py-px text-[9px] font-semibold uppercase", CONFIDENCE_CLASSES[h.confidence])}>{h.confidence}</span>
                </div>
                {h.evidence?.length > 0 && <p className="mt-0.5 text-xs text-purple-100/65">Evidence: {h.evidence.join("; ")}</p>}
                {h.how_to_verify && <p className="text-xs text-purple-100/65">Verify: {h.how_to_verify}</p>}
              </li>
            ))}
          </ol>
        ) : (
          <p className="text-xs text-purple-100/60">Not enough evidence to suggest a cause.</p>
        )}
      </Section>
      {data.missing_information?.length > 0 && <Section title="Missing information" tone="warn"><List items={data.missing_information} /></Section>}
      {data.admin_checks?.length > 0 && <Section title="Verify (authorised systems only)"><List items={data.admin_checks} /></Section>}
      {data.troubleshooting_steps?.length > 0 && (
        <Section title="Troubleshooting steps">
          <ol className="list-decimal space-y-0.5 pl-4">{data.troubleshooting_steps.map((s, i) => <li key={i}>{s}</li>)}</ol>
        </Section>
      )}
      {data.recommended_solution && <Section title="Recommended solution"><p>{data.recommended_solution}</p></Section>}
      {data.next_action && <Section title="Next"><p>{data.next_action}</p></Section>}
      <div className="flex flex-wrap gap-1.5">
        <SmallButton onClick={() => copyText(text, "Analysis copied")}><ClipboardCopy className="h-3.5 w-3.5" /> Copy</SmallButton>
        <SmallButton tone="note" onClick={() => onInsertNote(asInternalNote("issue analysis", text))}><Lock className="h-3.5 w-3.5" /> Insert into internal note</SmallButton>
      </div>
    </>
  );
}

function ReplyView({ data, draft, setDraft, usageId, onInsertReply, onDiscard }: { data: ReplyResult; draft: string; setDraft: (v: string) => void; usageId?: string; onInsertReply: (text: string, mode: "replace" | "append", usageId?: string) => void; onDiscard: (usageId?: string) => void }) {
  return (
    <>
      <div>
        <label htmlFor="copilot-draft" className="mb-1 flex items-center justify-between text-[11px] font-semibold uppercase tracking-wide text-purple-100/60">
          <span>Editable draft{data.language ? ` · ${data.language}` : ""}</span>
          {draft !== data.reply && <span className="normal-case text-purple-200">edited</span>}
        </label>
        <Textarea
          id="copilot-draft"
          data-testid="copilot-draft"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          className="min-h-[180px] rounded-xl border-purple-300/20 bg-white/[0.06] text-[13px] leading-relaxed text-white"
        />
      </div>
      {data.asks_for_information && <p className="text-[11px] text-amber-200">This draft asks the customer for more information.</p>}
      {data.notes_for_agent && (
        <Section title="Note for you (not part of the reply)" tone="private" icon={<Lock className="h-3 w-3" />}>
          <p>{data.notes_for_agent}</p>
        </Section>
      )}
      <div className="flex flex-wrap gap-1.5">
        <SmallButton tone="primary" disabled={!draft.trim()} onClick={() => onInsertReply(draft, "replace", usageId)}>
          <Wand2 className="h-3.5 w-3.5" /> Insert into reply
        </SmallButton>
        <SmallButton disabled={!draft.trim()} onClick={() => onInsertReply(draft, "append", usageId)}>Append</SmallButton>
        <SmallButton disabled={!draft.trim()} onClick={() => copyText(draft, "Draft copied")}><ClipboardCopy className="h-3.5 w-3.5" /> Copy</SmallButton>
        {draft !== data.reply && <SmallButton onClick={() => setDraft(data.reply)}>Undo edits</SmallButton>}
        {draft.trim() && <SmallButton onClick={() => onDiscard(usageId)}>Discard</SmallButton>}
      </div>
      <p className="text-[10px] text-purple-100/45">Not sent. Review it in the composer and click <b>Send reply</b> yourself.</p>
    </>
  );
}

function NextStepsView({ data, onInsertNote }: { data: NextStepsResult; onInsertNote: (text: string) => void }) {
  const [done, setDone] = useState<Record<number, boolean>>({});
  return (
    <>
      <Section title="Checklist (not executed automatically)" icon={<ListChecks className="h-3 w-3" />}>
        <ul className="space-y-1.5">
          {data.steps.map((s, i) => (
            <li key={i} className="flex items-start gap-2">
              <input type="checkbox" checked={Boolean(done[i])} onChange={(e) => setDone((p) => ({ ...p, [i]: e.target.checked }))} className="mt-1 h-3.5 w-3.5 accent-purple-500" aria-label={`Mark step ${i + 1} done`} />
              <div className={cx("min-w-0", done[i] && "line-through opacity-50")}>
                <p className="text-white">{s.action}</p>
                <p className="text-[11px] text-purple-100/55">
                  <span className={PRIORITY_TONE[s.priority]}>{s.priority}</span> · {labelize(s.type)}
                  {s.reason ? ` · ${s.reason}` : ""}
                </p>
              </div>
            </li>
          ))}
        </ul>
      </Section>
      <div className="flex flex-wrap gap-1.5">
        <SmallButton onClick={() => copyText(nextStepsToText(data), "Checklist copied")}><ClipboardCopy className="h-3.5 w-3.5" /> Copy</SmallButton>
        <SmallButton tone="note" onClick={() => onInsertNote(asInternalNote("next steps", nextStepsToText(data)))}><Lock className="h-3.5 w-3.5" /> Insert into internal note</SmallButton>
      </div>
    </>
  );
}

function ClassificationView({ data, ticket, onApply }: { data: ClassificationResult; ticket: SupportTicket; onApply: (changes: { category?: string; priority?: string }) => void }) {
  const changes = classificationChanges(ticket, data);
  const rows: Array<[string, string, string, string]> = [
    ["Category", categoryLabel(ticket.category), categoryLabel(data.category.value), data.category.reason],
    ["Priority", labelize(ticket.priority), labelize(data.priority.value), data.priority.reason],
  ];
  return (
    <>
      <Section title="Suggested changes" icon={<Tags className="h-3 w-3" />}>
        <div className="space-y-2">
          {rows.map(([label, current, suggested, reason]) => (
            <div key={label}>
              <div className="flex items-center justify-between gap-2 text-xs">
                <span className="text-purple-100/60">{label}</span>
                <span>
                  <span className="text-purple-100/55">{current}</span>
                  {current !== suggested ? <span className="font-semibold text-white"> → {suggested}</span> : <span className="text-emerald-300"> ✓</span>}
                </span>
              </div>
              {reason && <p className="text-[11px] text-purple-100/55">{reason}</p>}
            </div>
          ))}
        </div>
      </Section>
      <Section title="Advisory">
        <p><span className="text-purple-100/60">Type:</span> {labelize(data.classification.value)}{data.classification.reason ? ` – ${data.classification.reason}` : ""}</p>
        <p>
          <span className="text-purple-100/60">Escalation:</span>{" "}
          <span className={data.escalation.required ? "text-rose-200" : ""}>{data.escalation.required ? "recommended" : "not needed"}</span>
          {data.escalation.reason ? ` – ${data.escalation.reason}` : ""}
        </p>
        {data.recommended_team && (
          <p><span className="text-purple-100/60">Team:</span> {labelize(data.recommended_team.value)}{data.recommended_team.reason ? ` – ${data.recommended_team.reason}` : ""}</p>
        )}
      </Section>
      {Object.keys(changes).length ? (
        <SmallButton tone="primary" onClick={() => onApply(changes)}><CheckCircle2 className="h-3.5 w-3.5" /> Review & apply…</SmallButton>
      ) : (
        <p className="text-[11px] text-emerald-200">Ticket already matches the suggested category and priority.</p>
      )}
    </>
  );
}

const SENTIMENT_TONE: Record<string, string> = {
  positive: "text-emerald-200",
  neutral: "text-purple-100",
  concerned: "text-amber-200",
  frustrated: "text-orange-200",
  angry: "text-rose-200",
};

function SentimentView({ data }: { data: SentimentResult }) {
  return (
    <>
      <div className="grid grid-cols-2 gap-2">
        <div className="rounded-xl border border-white/10 bg-white/[0.03] p-2.5 text-center">
          <p className="text-[10px] uppercase tracking-wide text-purple-100/50">Sentiment</p>
          <p className={cx("text-sm font-semibold capitalize", SENTIMENT_TONE[data.sentiment])}>{data.sentiment}</p>
        </div>
        <div className="rounded-xl border border-white/10 bg-white/[0.03] p-2.5 text-center">
          <p className="text-[10px] uppercase tracking-wide text-purple-100/50">Urgency</p>
          <p className={cx("text-sm font-semibold capitalize", PRIORITY_TONE[data.urgency])}>{data.urgency}</p>
        </div>
      </div>
      {data.summary && <p className="px-1 text-xs text-purple-100/75">{data.summary}</p>}
      <Section title="Signals" icon={<Activity className="h-3 w-3" />}>
        {data.signals?.length ? (
          <ul className="space-y-1.5">
            {data.signals.map((s, i) => (
              <li key={i}>
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium text-white">{labelize(s.type)}</span>
                  <span className={cx("rounded-full border px-1.5 py-px text-[9px] font-semibold uppercase", CONFIDENCE_CLASSES[s.confidence])}>{s.confidence}</span>
                </div>
                <p className="text-[11px] italic text-purple-100/60">“{s.evidence}”</p>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-xs text-purple-100/50">No notable signals.</p>
        )}
      </Section>
      <p className="text-[10px] text-purple-100/45">Advisory signals from the text only. Not a judgement about the customer; use them to prioritise, never to penalise.</p>
    </>
  );
}

function TranslationView({ data, fromDraft, usageId, onInsertReply }: { data: TranslationResult; fromDraft: boolean; usageId?: string; onInsertReply: (text: string, mode: "replace" | "append", usageId?: string) => void }) {
  return (
    <>
      <Section title={`${data.source_language || "Detected"} → ${data.target_language}`} icon={<Languages className="h-3 w-3" />}>
        <p className="whitespace-pre-wrap">{data.translation}</p>
      </Section>
      {data.preserved_terms?.length > 0 && <p className="px-1 text-[11px] text-purple-100/55">Kept unchanged: {data.preserved_terms.join(", ")}</p>}
      <div className="flex flex-wrap gap-1.5">
        <SmallButton onClick={() => copyText(data.translation, "Translation copied")}><ClipboardCopy className="h-3.5 w-3.5" /> Copy</SmallButton>
        {fromDraft && <SmallButton tone="primary" onClick={() => onInsertReply(data.translation, "replace", usageId)}><Wand2 className="h-3.5 w-3.5" /> Replace draft</SmallButton>}
      </div>
    </>
  );
}

function ResultFooter({ response }: { response: CopilotResponse }) {
  return (
    <div className="space-y-2 border-t border-white/10 pt-2">
      {response.warnings.length > 0 && (
        <ul className="space-y-1" data-testid="copilot-warnings">
          {response.warnings.map((w, i) => (
            <li key={i} className="flex items-start gap-1.5 text-[11px] text-amber-200/90"><AlertTriangle className="mt-px h-3 w-3 shrink-0" /> {w}</li>
          ))}
        </ul>
      )}
      {response.sources.length > 0 && (
        <div>
          <p className="mb-1 flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wide text-purple-100/50"><BookOpen className="h-3 w-3" /> Documentation</p>
          <ul className="space-y-0.5">
            {response.sources.map((s) => (
              <li key={s.label} className="flex items-center gap-1.5 text-[11px]">
                <span className={cx("rounded px-1 font-mono text-[9px]", s.cited ? "bg-purple-500/30 text-white" : "bg-white/10 text-purple-100/60")}>{s.label}</span>
                {s.url.startsWith("/") ? (
                  <a href={s.url} target="_blank" rel="noopener noreferrer" className="truncate text-purple-200 hover:text-white hover:underline">{s.title}</a>
                ) : (
                  <span className="truncate text-purple-100/75">{s.title}</span>
                )}
                {!s.cited && <span className="text-[9px] text-purple-100/40">retrieved</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {response.usage_id && <CopilotFeedback key={response.usage_id} usageId={response.usage_id} sources={response.sources.map((s) => s.id)} />}
      <p className="text-[10px] text-purple-100/40" title={`Prompt ${response.prompt_version}`}>
        {usageLine(response.usage)} · {formatDate(response.generated_at)}
        {response.context.messages_included < response.context.messages_total ? ` · ${response.context.messages_included}/${response.context.messages_total} messages used` : ""}
      </p>
    </div>
  );
}

/** Admin feedback on one Copilot result (AS-4). Goes to the AI quality review; never changes docs or tickets. */
export function CopilotFeedback({ usageId, sources, initialRating }: { usageId: string; sources: string[]; initialRating?: FeedbackRating }) {
  const [rating, setRating] = useState<FeedbackRating | null>(initialRating || null);
  const [pending, setPending] = useState<FeedbackRating | null>(null);
  const [comment, setComment] = useState("");
  const [sent, setSent] = useState(Boolean(initialRating));
  const [busy, setBusy] = useState(false);

  const submit = async (value: FeedbackRating, note = "") => {
    setBusy(true);
    try {
      const res = await aiQualityApi.feedback(usageId, { rating: value, comment: note.trim(), article_refs: value === "helpful" ? [] : sources.slice(0, 10) });
      setRating(value);
      setSent(true);
      setPending(null);
      toast.success(res.queued_for_review ? "Thanks. Sent to the AI quality review queue." : "Thanks for the feedback.");
    } catch (err) {
      toast.error(describeCopilotError(err).message || "Could not save feedback.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rounded-lg border border-white/10 bg-white/[0.03] p-2" data-testid="copilot-feedback">
      <p className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-purple-100/50">
        {sent ? `Feedback: ${FEEDBACK_OPTIONS.find((o) => o.value === rating)?.label}` : "Was this useful?"}
      </p>
      <div className="flex flex-wrap gap-1">
        {FEEDBACK_OPTIONS.map((o) => (
          <button
            key={o.value}
            type="button"
            disabled={busy}
            aria-pressed={rating === o.value || pending === o.value}
            onClick={() => (o.value === "helpful" ? submit(o.value) : setPending(o.value))}
            className={cx(
              "rounded-md px-1.5 py-0.5 text-[10px]",
              rating === o.value || pending === o.value ? "bg-purple-500/40 text-white" : "bg-white/[0.06] text-purple-100/70 hover:bg-white/10",
            )}
          >
            {o.label}
          </button>
        ))}
      </div>
      {pending && (
        <div className="mt-1.5 flex gap-1">
          <input value={comment} maxLength={1000} onChange={(e) => setComment(e.target.value)} placeholder="What was wrong? (optional)" className="h-7 flex-1 rounded-md border border-white/10 bg-white/[0.06] px-2 text-[11px] text-white outline-none" />
          <button type="button" disabled={busy} onClick={() => submit(pending, comment)} className="rounded-md bg-purple-500/40 px-2 text-[11px] text-white hover:bg-purple-500/60">Send</button>
        </div>
      )}
    </div>
  );
}

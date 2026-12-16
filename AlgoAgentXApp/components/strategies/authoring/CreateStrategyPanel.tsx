"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import {
  BookOpen, CloudUpload, Code2, Download, FileUp, FilePlus2, Globe2, HardDrive, Info, Loader2, Lock, PlayCircle, RotateCcw, Save,
  ShieldCheck, SlidersHorizontal,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { builderIssues } from "@/lib/strategy-authoring/builder";
import { userStrategiesApi } from "@/lib/api/user-strategies";
import {
  clearLocalDraft,
  contentDiffers,
  createEmptyDraft,
  draftFromUserStrategy,
  draftSourceCode,
  loadLocalDraft,
  savedContentOf,
  saveLocalDraft,
  toUserStrategyContent,
  toUserStrategyCreatePayload,
  toUserStrategyMetadata,
} from "@/lib/strategy-authoring/drafts";
import { EXAMPLE_STRATEGY_SOURCE, runSourcePreChecks, summarizeChecks } from "@/lib/strategy-authoring/python-source";
import { formatDateTimeIST } from "@/lib/timezone";
import { cn } from "@/lib/utils";
import type { StrategyAuthoringDraft, StrategyCreationMethod, StrategyMetadata, UserStrategy, UserStrategyVerificationState } from "@/types/strategy-authoring";
import { IndicatorBuilder } from "./IndicatorBuilder";
import { PythonEditorPanel } from "./PythonEditorPanel";
import { PythonUploadPanel } from "./PythonUploadPanel";
import { fieldInputClass } from "./fields";
import { LifecycleBadge, VERIFICATION_IN_PROGRESS, VerificationReport, VisibilityBadge } from "./UserStrategyStatus";

export const STRATEGY_GUIDE_URL = "/guides/STRATEGY_AUTHORING_GUIDE.md";

const METHODS: { key: StrategyCreationMethod; title: string; description: string; icon: typeof Code2 }[] = [
  { key: "INDICATOR_BUILDER", title: "Indicator Builder", description: "Pick indicators and rules visually. No code required.", icon: SlidersHorizontal },
  { key: "PYTHON_EDITOR", title: "Python Code", description: "Write or paste a strategy class in the editor.", icon: Code2 },
  { key: "PYTHON_UPLOAD", title: "Upload .py File", description: "Bring an existing strategy file from your machine.", icon: FileUp },
];

const json = (value: unknown) => JSON.stringify(value);
const POLL_MS = 2000;
const errorText = (error: unknown, fallback: string) => (error instanceof Error && error.message ? error.message : fallback);

type Busy = "load" | "save" | "verify" | "publish" | null;

export interface CreateStrategyPanelProps {
  /** Open a saved strategy for editing (nonce lets the same id be re-requested). */
  editRequest?: { id: string; nonce: number } | null;
  /** Called after any server-side change, so lists can refresh. */
  onChanged?: () => void;
}

export function CreateStrategyPanel({ editRequest, onChanged }: CreateStrategyPanelProps = {}) {
  const [draft, setDraft] = useState<StrategyAuthoringDraft>(createEmptyDraft);
  /** Last state saved (to the account or this browser), or the pristine draft. */
  const [baseline, setBaseline] = useState<StrategyAuthoringDraft>(createEmptyDraft);
  const [hydrated, setHydrated] = useState(false);
  const [storageError, setStorageError] = useState<string | null>(null);
  /** Owner view of the linked saved strategy, as last returned by the server. */
  const [server, setServer] = useState<UserStrategy | null>(null);
  const [busy, setBusy] = useState<Busy>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const onChangedRef = useRef(onChanged);
  onChangedRef.current = onChanged;

  const linkedId = draft.persistence.state === "PERSISTED" ? draft.persistence.strategyId : null;

  const adopt = useCallback((strategy: UserStrategy, nextDraft?: StrategyAuthoringDraft) => {
    setServer(strategy);
    if (nextDraft) {
      setDraft(nextDraft);
      setBaseline(nextDraft);
      try {
        saveLocalDraft(nextDraft);
      } catch {
        /* the account copy is authoritative; a blocked browser copy is not an error here */
      }
    }
  }, []);

  // Restore after mount so server and client render the same initial markup.
  useEffect(() => {
    const stored = loadLocalDraft();
    if (stored) {
      setDraft(stored);
      setBaseline(stored);
      if (stored.persistence.state === "PERSISTED") {
        const id = stored.persistence.strategyId;
        userStrategiesApi
          .get(id)
          .then((strategy) => setServer(strategy))
          .catch(() => {
            const unlinked: StrategyAuthoringDraft = { ...stored, persistence: { state: "LOCAL_DRAFT", savedAt: null } };
            setDraft(unlinked);
            setBaseline(unlinked);
            setNotice("The saved strategy linked to this browser draft is no longer available. The draft was kept locally.");
          });
      }
    }
    setHydrated(true);
  }, []);

  const dirtyParts = useMemo(
    () => ({
      metadata: json(draft.metadata) !== json(baseline.metadata),
      INDICATOR_BUILDER: json(draft.builder) !== json(baseline.builder),
      PYTHON_EDITOR: draft.editorSource.code !== baseline.editorSource.code,
      PYTHON_UPLOAD: json(draft.uploadSource) !== json(baseline.uploadSource),
      method: draft.method !== baseline.method,
    }),
    [draft, baseline],
  );
  const dirty = Object.values(dirtyParts).some(Boolean);

  // Open a saved strategy when asked by the My Strategies tab.
  useEffect(() => {
    if (!editRequest || !hydrated) return;
    if (dirty && !window.confirm("Open the saved strategy? Unsaved changes in the current draft will be lost.")) return;
    setBusy("load");
    setActionError(null);
    setNotice(null);
    userStrategiesApi
      .get(editRequest.id)
      .then((strategy) => adopt(strategy, draftFromUserStrategy(strategy)))
      .catch((error) => setActionError(errorText(error, "Could not open the strategy.")))
      .finally(() => setBusy(null));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editRequest?.id, editRequest?.nonce, hydrated]);

  // Poll while a verification run is queued or running.
  const verifying = Boolean(server && VERIFICATION_IN_PROGRESS.has(server.lifecycleStatus));
  useEffect(() => {
    if (!server || !verifying) return;
    let cancelled = false;
    const id = server.id;
    const timer = window.setInterval(async () => {
      try {
        const state: UserStrategyVerificationState = await userStrategiesApi.verification(id);
        if (cancelled) return;
        if (state.inProgress) {
          setServer((prev) => (prev && prev.id === id ? { ...prev, lifecycleStatus: state.lifecycleStatus, verification: state.latest } : prev));
          return;
        }
        const fresh = await userStrategiesApi.get(id);
        if (!cancelled) {
          setServer(fresh);
          onChangedRef.current?.();
        }
      } catch {
        /* transient polling errors are retried on the next tick */
      }
    }, POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [server?.id, verifying]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  const patch = useCallback((update: Partial<StrategyAuthoringDraft>) => setDraft((prev) => ({ ...prev, ...update })), []);
  const setMetadata = (field: keyof StrategyMetadata, value: string) => setDraft((prev) => ({ ...prev, metadata: { ...prev.metadata, [field]: value } }));

  const openInEditor = (code: string) => {
    const current = draft.editorSource.code;
    if (current.trim() && current !== code && current !== EXAMPLE_STRATEGY_SOURCE) {
      if (!window.confirm("Replace the current Python editor contents with this source?")) return;
    }
    patch({ method: "PYTHON_EDITOR", editorSource: { code, origin: "EDITOR" } });
  };

  const saveDraft = () => {
    try {
      const saved = saveLocalDraft(draft);
      setDraft(saved);
      if (saved.persistence.state === "LOCAL_DRAFT") setBaseline(saved);
      setStorageError(null);
    } catch {
      setStorageError("Your browser blocked local storage (private mode or storage full). The draft was not saved.");
    }
  };

  const startNew = () => {
    if (dirty && !window.confirm("Start a new strategy? Unsaved changes in the current draft will be lost.")) return;
    clearLocalDraft();
    const fresh = createEmptyDraft();
    setDraft(fresh);
    setBaseline(fresh);
    setServer(null);
    setActionError(null);
    setNotice(null);
  };

  const discardDraft = () => {
    if (server) {
      if (!window.confirm("Discard unsaved changes and go back to the saved version?")) return;
      adopt(server, draftFromUserStrategy(server));
      return;
    }
    if (!window.confirm("Discard this draft and start over? The locally saved copy will be deleted.")) return;
    startNew();
  };

  /** Create or update the strategy in the account. Returns the saved strategy. */
  const saveToAccount = async (): Promise<UserStrategy | null> => {
    setActionError(null);
    setNotice(null);
    setBusy("save");
    try {
      let saved: UserStrategy;
      if (server && linkedId === server.id) {
        const content = toUserStrategyContent(draft);
        const changed = contentDiffers(content, savedContentOf(server));
        saved = await userStrategiesApi.update(server.id, { ...toUserStrategyMetadata(draft), ...(changed ? { content } : {}) });
        if (saved.unpublished) setNotice("Saved. The strategy logic changed, so it was unpublished and must be verified again.");
        else if (saved.verificationInvalidated) setNotice("Saved. The strategy logic changed, so it must be verified again before backtesting.");
        else setNotice("Saved to your account.");
      } else {
        saved = await userStrategiesApi.create(toUserStrategyCreatePayload(draft));
        setNotice("Saved to your account as a private draft.");
      }
      adopt(saved, { ...draft, persistence: { state: "PERSISTED", strategyId: saved.id, savedAt: saved.updatedAt ?? new Date().toISOString() } });
      onChangedRef.current?.();
      return saved;
    } catch (error) {
      setActionError(errorText(error, "Could not save the strategy."));
      return null;
    } finally {
      setBusy(null);
    }
  };

  const verify = async () => {
    const saved = dirty || !server ? await saveToAccount() : server;
    if (!saved) return;
    setBusy("verify");
    setActionError(null);
    try {
      const started = await userStrategiesApi.verify(saved.id);
      setServer(started);
      onChangedRef.current?.();
    } catch (error) {
      setActionError(errorText(error, "Could not start verification."));
    } finally {
      setBusy(null);
    }
  };

  const setPublished = async (publish: boolean) => {
    if (!server) return;
    if (publish && !window.confirm("Publish this strategy? Other users will be able to discover and backtest it. Your source code stays private.")) return;
    setBusy("publish");
    setActionError(null);
    try {
      const updated = await (publish ? userStrategiesApi.publish(server.id) : userStrategiesApi.unpublish(server.id));
      setServer(updated);
      setNotice(publish ? "Published. Other users can now discover and backtest it; the source code stays private." : "Unpublished. The strategy is private again.");
      onChangedRef.current?.();
    } catch (error) {
      setActionError(errorText(error, "Could not change visibility."));
    } finally {
      setBusy(null);
    }
  };

  // Readiness summary for the active method (local checks only).
  const readiness = useMemo(() => {
    const problems: string[] = [];
    if (draft.metadata.name.trim().length < 2) problems.push("Add a strategy name (2+ characters).");    if (draft.method === "INDICATOR_BUILDER") {
      problems.push(...builderIssues(draft.builder).slice(0, 3));
    } else if (draft.method === "PYTHON_UPLOAD" && !draft.uploadSource) {
      problems.push("Upload a .py file.");
    } else {
      const source = draftSourceCode(draft);
      const level = summarizeChecks(runSourcePreChecks(source));
      if (level === "fail") problems.push("Python source has failing contract pre-checks.");
    }
    return problems;
  }, [draft]);

  const savedAt = draft.persistence.savedAt;
  const archived = server?.lifecycleStatus === "ARCHIVED";
  const canSave = !busy && !archived && draft.metadata.name.trim().length >= 2 && (dirty || !server);
  const canVerify = !busy && !archived && !verifying && draft.metadata.name.trim().length >= 2 && readiness.length === 0;
  const run = server?.verification ?? null;

  return (
    <div className="space-y-6">
      {/* Intro + guide */}
      <div className="flex flex-col gap-4 rounded-xl border border-primary/30 bg-gradient-to-br from-primary/10 via-card/30 to-card/20 p-5 shadow-xl backdrop-blur-xl lg:flex-row lg:items-center lg:justify-between">
        <div className="max-w-2xl">
          <h2 className="text-lg font-semibold tracking-tight text-foreground">Build your own strategy</h2>
          <p className="mt-1 text-sm leading-6 text-muted-foreground">
            Design rules visually, write Python, or upload an existing file. Every method produces a strategy class that returns a
            <code className="mx-1 rounded bg-card/60 px-1 text-sky-300">Position</code>
            signal column for the AlgoAgentX backtest engine.
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap gap-2">
          <a
            href={STRATEGY_GUIDE_URL}
            download="STRATEGY_AUTHORING_GUIDE.md"
            className="inline-flex items-center rounded-xl bg-primary px-4 py-2.5 text-sm font-semibold text-primary-foreground shadow-lg transition-colors hover:bg-primary/90"
          >
            <Download className="mr-2 h-4 w-4" /> Download Strategy Guide
          </a>
          <a
            href={STRATEGY_GUIDE_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center rounded-xl border border-border/60 bg-card/30 px-4 py-2.5 text-sm text-foreground transition-colors hover:bg-card/50"
          >
            <BookOpen className="mr-2 h-4 w-4" /> Open guide
          </a>
        </div>
      </div>

      {/* Draft status */}
      <div className="flex flex-col gap-3 rounded-xl border border-border/50 bg-card/25 p-4 md:flex-row md:items-center md:justify-between">
        <div className="flex flex-wrap items-center gap-2 text-sm">
          {server ? (
            <>
              <Badge className="border-primary/30 bg-primary/10 text-violet-300">
                <CloudUpload className="mr-1 h-3 w-3" /> Saved to your account
              </Badge>
              <LifecycleBadge status={server.lifecycleStatus} />
              <VisibilityBadge visibility={server.visibility} />
            </>
          ) : linkedId ? (
            <Badge className="border-border/60 bg-card/40 text-muted-foreground">
              <Loader2 className="mr-1 h-3 w-3 animate-spin" /> Loading saved strategy…
            </Badge>
          ) : (
            <Badge className="border-amber-500/30 bg-amber-500/10 text-amber-200">
              <HardDrive className="mr-1 h-3 w-3" /> Local draft — not saved to your account
            </Badge>
          )}
          {hydrated ? (
            dirty ? (
              <Badge className="border-sky-500/30 bg-sky-500/10 text-sky-200">● Unsaved changes</Badge>
            ) : server?.updatedAt ? (
              <span className="text-xs text-muted-foreground">Last saved · {formatDateTimeIST(server.updatedAt)}</span>
            ) : savedAt && !linkedId ? (
              <span className="text-xs text-muted-foreground">Saved in this browser · {formatDateTimeIST(savedAt)}</span>
            ) : !linkedId ? (
              <span className="text-xs text-muted-foreground">New draft</span>
            ) : null
          ) : null}
        </div>
        <div className="flex flex-wrap gap-2">
          {linkedId ? (
            <Button type="button" variant="outline" onClick={startNew} disabled={Boolean(busy)} className="h-9 rounded-lg border-border/60 bg-card/30 px-3 text-xs text-foreground hover:bg-card/50">
              <FilePlus2 className="mr-1.5 h-3.5 w-3.5" /> New strategy
            </Button>
          ) : null}
          <Button type="button" variant="outline" onClick={discardDraft} disabled={Boolean(busy) || (Boolean(server) && !dirty)} className="h-9 rounded-lg border-border/60 bg-card/30 px-3 text-xs text-foreground hover:bg-card/50">
            <RotateCcw className="mr-1.5 h-3.5 w-3.5" /> {server ? "Revert changes" : "Discard"}
          </Button>
          {!linkedId ? (
            <Button type="button" onClick={saveDraft} disabled={!dirty} className="h-9 rounded-lg bg-card/60 px-3 text-xs text-foreground hover:bg-card/80">
              <Save className="mr-1.5 h-3.5 w-3.5" /> Save draft in browser
            </Button>
          ) : null}
          <Button type="button" onClick={() => void saveToAccount()} disabled={!canSave} className="h-9 rounded-lg bg-primary/80 px-3 text-xs text-primary-foreground hover:bg-primary">
            {busy === "save" ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <CloudUpload className="mr-1.5 h-3.5 w-3.5" />}
            {server ? "Save changes" : "Save to my account"}
          </Button>
        </div>
      </div>
      {storageError ? <p className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">{storageError}</p> : null}
      {actionError ? <p role="alert" className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">{actionError}</p> : null}
      {notice ? <p className="rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-2 text-xs text-sky-100">{notice}</p> : null}
      {archived ? (
        <p className="rounded-lg border border-border/60 bg-card/40 px-3 py-2 text-xs text-muted-foreground">
          This strategy is archived. Restore it from My Strategies to edit or verify it.
        </p>
      ) : null}

      {/* Metadata */}
      <section className="rounded-xl border border-border/50 bg-card/20 p-5 backdrop-blur-xl">
        <h3 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">Strategy details</h3>
        <div className="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-4">
          <label className="block space-y-1.5 md:col-span-2">
            <span className="text-xs text-muted-foreground">Strategy name *</span>
            <input value={draft.metadata.name} maxLength={255} onChange={(e) => setMetadata("name", e.target.value)} className={fieldInputClass} placeholder="Example: EMA Trend + RSI Filter" />
          </label>
          <label className="block space-y-1.5">
            <span className="text-xs text-muted-foreground">Market</span>
            <input value={draft.metadata.market} onChange={(e) => setMetadata("market", e.target.value)} className={fieldInputClass} placeholder="Forex / Crypto / Indian Equity" />
          </label>
          <label className="block space-y-1.5">
            <span className="text-xs text-muted-foreground">Timeframe</span>
            <input value={draft.metadata.timeframe} onChange={(e) => setMetadata("timeframe", e.target.value)} className={fieldInputClass} placeholder="5m / 15m / 1h" />
          </label>
          <label className="block space-y-1.5">
            <span className="text-xs text-muted-foreground">Strategy type</span>
            <input value={draft.metadata.strategyType} onChange={(e) => setMetadata("strategyType", e.target.value)} className={fieldInputClass} placeholder="Trend / Momentum / Reversal" />
          </label>
          <label className="block space-y-1.5 md:col-span-2 xl:col-span-3">
            <span className="text-xs text-muted-foreground">Description</span>
            <input value={draft.metadata.description} onChange={(e) => setMetadata("description", e.target.value)} className={fieldInputClass} placeholder="What the strategy does and when it trades." />
          </label>
        </div>
      </section>

      {/* Method picker */}
      <div className="grid grid-cols-1 gap-3 md:grid-cols-3" role="tablist" aria-label="Creation method">
        {METHODS.map((method) => {
          const Icon = method.icon;
          const active = draft.method === method.key;
          return (
            <button
              key={method.key}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => patch({ method: method.key })}
              className={cn(
                "relative flex items-start gap-3 rounded-xl border p-4 text-left transition-colors",
                active ? "border-primary/50 bg-primary/10" : "border-border/50 bg-card/20 hover:border-primary/30 hover:bg-card/30",
              )}
            >
              <div className={cn("rounded-lg border p-2", active ? "border-primary/40 bg-primary/20 text-violet-300" : "border-border/50 bg-card/30 text-muted-foreground")}>
                <Icon className="h-5 w-5" />
              </div>
              <div className="min-w-0">
                <p className={cn("text-sm font-semibold", active ? "text-violet-300" : "text-foreground")}>{method.title}</p>
                <p className="mt-0.5 text-xs leading-5 text-muted-foreground">{method.description}</p>
              </div>
              {hydrated && dirtyParts[method.key] ? (
                <span className="absolute right-3 top-3 h-2 w-2 rounded-full bg-sky-400" title="Unsaved changes" />
              ) : null}
            </button>
          );
        })}
      </div>

      {/* Method body */}
      <div role="tabpanel">
        {draft.method === "INDICATOR_BUILDER" ? (
          <IndicatorBuilder config={draft.builder} metadata={draft.metadata} onChange={(builder) => patch({ builder })} onOpenInEditor={openInEditor} />
        ) : null}
        {draft.method === "PYTHON_EDITOR" ? (
          <PythonEditorPanel code={draft.editorSource.code} onChange={(code) => patch({ editorSource: { code, origin: "EDITOR" } })} />
        ) : null}
        {draft.method === "PYTHON_UPLOAD" ? (
          <PythonUploadPanel source={draft.uploadSource} onChange={(uploadSource) => patch({ uploadSource })} onOpenInEditor={openInEditor} />
        ) : null}
      </div>

      {/* Verification & publishing */}
      <div className="space-y-4 rounded-xl border border-border/50 bg-card/25 p-5">
        <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
          <div className="space-y-2">
            <p className="flex items-center gap-2 text-sm font-semibold text-foreground">
              <Info className="h-4 w-4 text-sky-300" /> Backtest compatibility verification
            </p>
            <p className="max-w-2xl text-xs leading-5 text-muted-foreground">
              Verification runs your exact saved version in an isolated sandbox: syntax, class and constructor, signal output, warm-up
              handling on short histories, and a test run through the standard backtest engine. Any change to the logic requires
              verifying again. Passing verification enables backtesting only — not live trading, brokers or deployment.
            </p>
            {readiness.length ? (
              <ul className="space-y-0.5 text-xs text-amber-200/90">
                {readiness.map((item) => (
                  <li key={item}>• {item}</li>
                ))}
              </ul>
            ) : (
              <p className="text-xs text-emerald-300">Local checks pass for the selected method.</p>
            )}
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            <Button type="button" onClick={() => void verify()} disabled={!canVerify} className="rounded-xl bg-primary text-primary-foreground hover:bg-primary/90">
              {busy === "verify" || verifying ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <ShieldCheck className="mr-2 h-4 w-4" />}
              {verifying ? "Verifying…" : dirty || !server ? "Save & verify" : run ? "Verify again" : "Verify"}
            </Button>
            {server?.backtestReady && !dirty ? (
              <Link
                href={`/backtest?strategyId=${encodeURIComponent(server.id)}`}
                className="inline-flex items-center rounded-xl border border-emerald-500/40 bg-emerald-500/10 px-4 py-2 text-sm font-medium text-emerald-200 transition-colors hover:bg-emerald-500/20"
              >
                <PlayCircle className="mr-2 h-4 w-4" /> Backtest
              </Link>
            ) : null}
            {server && server.visibility === "PUBLIC" ? (
              <Button type="button" variant="outline" onClick={() => void setPublished(false)} disabled={Boolean(busy)} className="rounded-xl border-border/60 bg-card/30 text-foreground hover:bg-card/50">
                <Lock className="mr-2 h-4 w-4" /> Unpublish
              </Button>
            ) : server?.backtestReady && !dirty ? (
              <Button type="button" variant="outline" onClick={() => void setPublished(true)} disabled={Boolean(busy)} className="rounded-xl border-violet-500/40 bg-violet-500/10 text-violet-200 hover:bg-violet-500/20">
                <Globe2 className="mr-2 h-4 w-4" /> Publish
              </Button>
            ) : null}
          </div>
        </div>
        {server && dirty && run ? (
          <p className="text-xs text-amber-200/90">You have unsaved changes. The result below is for the saved version.</p>
        ) : null}
        {run ? <VerificationReport run={run} /> : server ? <p className="text-xs text-muted-foreground">This strategy has not been verified yet.</p> : null}
      </div>
    </div>
  );
}

import type { FundedInProgressState, InProgressField } from "@/types/live-trading";

export const IN_PROGRESS_FIELDS: [string, string][] = [
  ["today_start_balance", "Today start balance"],
  ["today_start_equity", "Today start equity"],
  ["existing_high_water_balance", "Existing high-water balance"],
  ["existing_high_water_equity", "Existing high-water equity"],
  ["completed_trading_days", "Completed trading days"],
  ["completed_qualifying_days", "Completed qualifying days"],
];

/** Brokers whose in-progress funded state the server derives automatically (values are read-only). */
export function autoDerivesInProgress(provider: string | null | undefined): boolean {
  return String(provider || "").toUpperCase() === "TRADELOCKER";
}

export function sourceLabel(source: string | null | undefined): string {
  const s = String(source || "");
  if (s.endsWith("_FLAT_AT_RESET")) return "TradeLocker history · flat at reset";
  if (s.startsWith("TRADELOCKER")) return "TradeLocker closed-trade history";
  return s || "—";
}

export function fieldTone(field: InProgressField | undefined): "ok" | "missing" | "muted" {
  if (!field) return "muted";
  if (field.status === "VERIFIED") return "ok";
  if (field.status === "UNAVAILABLE" && field.required) return "missing";
  return "muted";
}

export function formatSync(iso?: string | null): string {
  if (!iso) return "never";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : `${d.toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

const toneClass = { ok: "border-emerald-300/25 bg-emerald-400/5", missing: "border-rose-300/30 bg-rose-500/10", muted: "border-white/10 bg-white/[0.03]" };

export function FundedInProgressStatePanel({ state, loading, error, onDerive, canDerive }: {
  state: FundedInProgressState | null; loading: boolean; error: string | null; onDerive: () => void; canDerive: boolean;
}) {
  const verified = state?.status === "VERIFIED";
  const rec = state?.broker?.reconciliation;
  return (
    <div className="rounded-xl border border-amber-300/20 bg-amber-400/5 p-4" data-testid="in-progress-state">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <p className="text-sm font-medium text-amber-100">In-progress account state (from broker history)</p>
          <p className="mt-1 text-xs text-amber-100/75">Derived by the server from the connected TradeLocker account. Values are read-only and derived again when the deployment is validated or created; missing data blocks the deployment.</p>
        </div>
        <button type="button" onClick={onDerive} disabled={!canDerive || loading}
          className="rounded-md bg-white/10 px-3 py-1.5 text-xs text-white hover:bg-white/15 disabled:opacity-50">
          {loading ? "Reading broker history…" : state ? "Re-derive from broker" : "Derive from broker"}
        </button>
      </div>
      {error && <p className="mt-3 rounded-md border border-rose-300/30 bg-rose-500/10 p-2 text-xs text-rose-100">{error}</p>}
      {!state && !error && <p className="mt-3 text-xs text-amber-100/70">{canDerive ? "Sync the broker (or derive) to load the state." : "Select a TradeLocker broker account, funded profile and phase first."}</p>}
      {state && (
        <>
          <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs">
            <span className={verified ? "text-emerald-200" : "text-rose-200"} data-testid="in-progress-status">{verified ? "VERIFIED" : state.status}</span>
            <span className="text-white/60">Last sync: {formatSync(state.synced_at)}</span>
            {state.rule?.rule_date && <span className="text-white/60">Funded day {state.rule.rule_date} (reset {state.rule.daily_reset_time} {state.rule.timezone})</span>}
            {rec && <span className={rec.reconciled ? "text-white/60" : "text-rose-200"}>History: {rec.closed_trades} closes, {rec.initial_account_size} + {rec.net_realized_total} = {rec.expected_balance} vs balance {rec.broker_balance}{rec.reconciled ? " ✓" : " ✗"}</span>}
          </div>
          {state.rule?.daily_drawdown_mode && <p className="mt-1 text-xs text-white/55">Daily rule {state.rule.daily_drawdown_mode}: floor = {state.rule.daily_floor_basis}. Max rule {state.rule.max_drawdown_mode}.</p>}
          <div className="mt-3 grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {IN_PROGRESS_FIELDS.map(([key, label]) => {
              const field = state.fields?.[key];
              const tone = fieldTone(field);
              return (
                <div key={key} className={`rounded-lg border p-3 ${toneClass[tone]}`} data-field={key} data-tone={tone}>
                  <p className="text-[11px] uppercase tracking-wide text-white/50">{label}</p>
                  <p className="mt-1 text-sm font-semibold text-white">{field?.value ?? (field?.status === "NOT_REQUIRED" ? "Not required" : "—")}</p>
                  <p className="mt-1 text-[11px] text-white/55">{field ? `${field.status}${field.required ? "" : " · not required"} · ${sourceLabel(field.source)}` : "Not derived"}</p>
                  {field?.detail && <p className="mt-1 text-[11px] leading-4 text-white/45">{field.detail}</p>}
                </div>
              );
            })}
          </div>
          {state.missing?.length > 0 && (
            <div className="mt-3 rounded-md border border-rose-300/30 bg-rose-500/10 p-3 text-xs text-rose-100">
              <p className="font-medium">Deployment stays blocked — missing verified data:</p>
              <ul className="mt-1 list-disc pl-4">{state.missing.map((m) => <li key={m.field}><strong>{m.field}</strong>: {m.reason}</li>)}</ul>
            </div>
          )}
        </>
      )}
    </div>
  );
}

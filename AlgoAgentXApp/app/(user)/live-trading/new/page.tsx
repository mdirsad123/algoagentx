"use client";

import { FormEvent, ReactNode, useEffect, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import { ArrowLeft, ChevronDown, Loader2, RefreshCw, Search, ShieldAlert, ShieldCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
import { GlassCard } from "@/components/ui/GlassCard";
import { PageHeader } from "@/components/ui/PageHeader";
import { PageShell } from "@/components/ui/PageShell";
import FieldHelpTooltip from "@/components/common/FieldHelpTooltip";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import { brokerFinancialsOf, fundedCreateAllowed, isAssignmentConflict, readinessGuardStats, readinessKeyOf, readinessStateOf, type ReadinessRecord } from "@/lib/live/deployment-readiness";
import { FundedReadinessPanel } from "@/components/live/FundedReadinessPanel";
import { autoDerivesInProgress, FundedInProgressStatePanel } from "@/components/live/FundedInProgressStatePanel";
import { fundedBacktestsApi, profileRuleIssues, type FundedAccountProfile } from "@/lib/api/funded-backtests";
import { ProfileDialog } from "@/components/backtest-workspace/FundedBacktestWorkspace";
import { ProfileLineage, ProfileRuleStatus, ProfileVersionHistory } from "@/components/funded-backtest/FundedProfileExtras";
import type { AccountPolicyType, BrokerAccount, BrokerSymbol, FundedAttachMode, FundedInProgressState, FundedLiveRiskMode, LiveMode, MarketInstrument, StrategyCatalogItem } from "@/types/live-trading";

const riskOptions = [
  { label: "0.25%", value: 0.0025 },
  { label: "0.5%", value: 0.005 },
  { label: "1%", value: 0.01 },
  { label: "1.5%", value: 0.015 },
  { label: "2%", value: 0.02 },
  { label: "3%", value: 0.03 },
  { label: "5%", value: 0.05 },
];

const rrOptions = [1, 1.5, 2, 2.5, 3, 4, 5];
const maxDailyLossOptions = [25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000];
const maxTradesPerDayOptions = [1, 2, 3, 5, 10, 20, 50, 100];

const defaults = {
  name: "",
  strategy_id: "",
  instrument: "XAUUSD",
  broker_symbol: "",
  instrument_key: "",
  exchange: "",
  segment: "",
  timeframe: "M5",
  mode: "DEMO" as LiveMode,
  broker_account_id: "",
  account_policy_type: "STANDARD" as AccountPolicyType,
  funded_profile_id: "",
  funded_phase_number: null as number | null,
  funded_risk_mode: "DYNAMIC" as FundedLiveRiskMode,
  funded_fixed_risk_pct: 0.01,
  funded_safety_buffer_pct: 0.05,
  funded_configured_max_risk_pct: 0.02,
  funded_attach_mode: "NEW_OR_RESET_ACCOUNT" as FundedAttachMode,
  funded_initialization_json: {} as Record<string, number | string>,
  risk_per_trade: 0.01,
  rr_ratio: 2,
  price_risk_pct: 0.002,
  max_daily_loss: null as number | null,
  max_trades_per_day: null as number | null,
  max_open_positions: 1,
  allow_short: true,
  auto_trade_enabled: false,
};

const isDemoReady = (s: StrategyCatalogItem) => Boolean(s.isDeployableDemo ?? s.is_deployable_demo);
const isLiveReady = (s: StrategyCatalogItem) => Boolean(s.isLiveApproved ?? s.is_live_approved);

const normalizeMode = (value?: string | null): LiveMode | "" => {
  const upper = String(value || "").toUpperCase();
  if (upper === "REAL") return "LIVE";
  if (upper === "LIVE" || upper === "DEMO" || upper === "PAPER") return upper as LiveMode;
  return "";
};

const brokerMode = (broker: BrokerAccount): LiveMode | "" => {
  const direct = normalizeMode(broker.mode || (broker as any).broker_mode);
  if (direct) return direct;
  const selected = (broker as any).selected_account || (broker as any).metadata_json?.selected_account || (broker as any).metadata_json?.mt5_selected_account || {};
  return normalizeMode(selected.mode || selected.account_type || selected.trading_mode);
};

const instrumentLabel = (instrument: MarketInstrument) => {
  const symbol = instrument.symbol || "—";
  const name = instrument.name || instrument.instrument_type || "Instrument";
  const market = instrument.asset_class || instrument.market || (instrument as any).segment || instrument.instrument_type || "Market";
  const exchange = instrument.exchange || "—";
  return `${symbol} · ${name} · ${market} · ${exchange}`;
};

const instrumentKeyValue = (instrument?: MarketInstrument | null) => {
  if (!instrument) return "";
  return String((instrument as any).instrument_key || instrument.broker_symbol || instrument.symbol || "");
};

type LiveAccessStatus = {
  allowed: boolean;
  requires_subscription: boolean;
  message?: string;
  recommended_coupon?: string | null;
  subscription?: Record<string, unknown> | null;
  funded_live?: {
    allowed: boolean;
    requires_subscription: boolean;
    code?: string | null;
    message?: string;
    subscription?: Record<string, unknown> | null;
  };
};

const extractGateDetail = (error: any): LiveAccessStatus | null => {
  const detail = error?.response?.data?.detail;
  // UPGRADE_REQUIRED: the user has a plan, but it does not include Live Trading (e.g. BASIC).
  if (detail && typeof detail === "object" && ["SUBSCRIPTION_REQUIRED", "UPGRADE_REQUIRED", "FUNDED_LIVE_SUBSCRIPTION_REQUIRED", "FUNDED_LIVE_UPGRADE_REQUIRED"].includes(String(detail.code || ""))) {
    const fundedOnly = String(detail.code || "").startsWith("FUNDED_LIVE_");
    return {
      allowed: fundedOnly ? true : false,
      requires_subscription: !fundedOnly,
      message: detail.message,
      recommended_coupon: detail.recommended_coupon || null,
      funded_live: fundedOnly ? { allowed: false, requires_subscription: true, code: detail.code, message: detail.message } : undefined,
    };
  }
  return null;
};

const errorMessage = (error: any, fallback: string) => {
  const detail = error?.response?.data?.detail;
  if (typeof detail === "string") return detail;
  if (detail?.message) return detail.message;
  return error?.message || fallback;
};

function Field({ label, help, children }: { label: string; help: string; children: ReactNode }) {
  return (
    <label className="space-y-2 text-sm text-purple-100">
      <span className="flex items-center gap-2">{label}<FieldHelpTooltip label={label} content={help} /></span>
      {children}
    </label>
  );
}

const inputClass = "w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none";
const selectClass = "w-full rounded-xl border border-white/10 bg-slate-900/80 px-3 py-2 text-white outline-none";

function BadgePill({ children }: { children: ReactNode }) {
  return <span className="rounded-full border border-white/15 bg-white/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-white">{children}</span>;
}

export default function NewLiveDeploymentPage() {
  const router = useRouter();
  const { showToast } = useToast();
  const [strategies, setStrategies] = useState<StrategyCatalogItem[]>([]);
  const [brokers, setBrokers] = useState<BrokerAccount[]>([]);
  const [brokerSyncing, setBrokerSyncing] = useState(false);
  const [brokerSyncError, setBrokerSyncError] = useState<string | null>(null);
  const [readinessLoading, setReadinessLoading] = useState(false);
  const [readiness, setReadiness] = useState<ReadinessRecord | null>(null);
  const [releasingAssignment, setReleasingAssignment] = useState(false);
  const [inProgress, setInProgress] = useState<FundedInProgressState | null>(null);
  const [inProgressLoading, setInProgressLoading] = useState(false);
  const [inProgressError, setInProgressError] = useState<string | null>(null);
  const [marketInstruments, setMarketInstruments] = useState<MarketInstrument[]>([]);
  const [brokerSymbols, setBrokerSymbols] = useState<BrokerSymbol[]>([]);
  const [brokerSymbolsLoading, setBrokerSymbolsLoading] = useState(false);
  const [brokerSymbolsError, setBrokerSymbolsError] = useState<string | null>(null);
  const [fundedProfiles, setFundedProfiles] = useState<FundedAccountProfile[]>([]);
  const [profileDialog, setProfileDialog] = useState<{ open: boolean; mode: "create" | "edit"; initial: FundedAccountProfile | null }>({ open: false, mode: "create", initial: null });
  const [instrumentSearch, setInstrumentSearch] = useState("");
  const [instrumentOpen, setInstrumentOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [accessStatus, setAccessStatus] = useState<LiveAccessStatus | null>(null);
  const [form, setForm] = useState(defaults);

  const connectedBrokerAccounts = useMemo(() => brokers.filter((b) => String(b.status || "").toUpperCase() === "CONNECTED"), [brokers]);
  const connectedDemoBrokers = useMemo(() => connectedBrokerAccounts.filter((b) => brokerMode(b) === "DEMO"), [connectedBrokerAccounts]);
  const connectedLiveBrokers = useMemo(() => connectedBrokerAccounts.filter((b) => brokerMode(b) === "LIVE"), [connectedBrokerAccounts]);
  const brokerOptions = form.mode === "LIVE" ? connectedLiveBrokers : connectedDemoBrokers;
  const selectedBroker = useMemo(() => brokers.find((b) => b.id === form.broker_account_id), [brokers, form.broker_account_id]);
  const selectedFundedProfile = useMemo(() => fundedProfiles.find((p) => p.id === form.funded_profile_id) || null, [fundedProfiles, form.funded_profile_id]);
  const selectedFundedPhase = useMemo(() => selectedFundedProfile?.phases?.find((p) => p.phase_number === form.funded_phase_number) || null, [selectedFundedProfile, form.funded_phase_number]);
  // Phase 6: server RULES_INCOMPLETE verdict for the selected profile/phase blocks creation.
  const fundedRuleIssues = useMemo(() => profileRuleIssues(selectedFundedProfile, String(selectedFundedProfile?.challenge_type || "").toUpperCase() === "INSTANT" ? null : form.funded_phase_number), [selectedFundedProfile, form.funded_phase_number]);
  const selectFundedProfile = (profile: FundedAccountProfile | undefined | null) => {
    const defaults = profile?.metadata_json?.risk_defaults;
    setForm((prev) => ({
      ...prev,
      funded_profile_id: profile?.id || "",
      funded_phase_number: String(profile?.challenge_type || "").toUpperCase() === "INSTANT" ? null : (profile?.phases?.[0]?.phase_number ?? null),
      ...(defaults ? {
        funded_risk_mode: defaults.risk_mode as FundedLiveRiskMode,
        ...(defaults.risk_mode === "FIXED" && defaults.fixed_risk_pct != null ? { funded_fixed_risk_pct: Number(defaults.fixed_risk_pct) } : {}),
        ...(defaults.safety_buffer_pct != null ? { funded_safety_buffer_pct: Number(defaults.safety_buffer_pct) } : {}),
      } : {}),
    }));
  };
  const reloadFundedProfiles = async (selectId?: string) => {
    const rows = (await fundedBacktestsApi.listProfiles().catch(() => [])).filter((p) => p.is_active !== false);
    setFundedProfiles(rows);
    if (selectId) selectFundedProfile(rows.find((p) => p.id === selectId));
  };
  const duplicateFundedProfile = async () => {
    if (!selectedFundedProfile) return;
    try {
      const copy = await fundedBacktestsApi.duplicateProfile(selectedFundedProfile.id);
      showToast(`Private copy of ${selectedFundedProfile.name} v${selectedFundedProfile.version ?? 1} created and selected.`, "success");
      await reloadFundedProfiles(copy.id);
    } catch (err: any) {
      showToast(err?.response?.data?.detail?.message || err?.response?.data?.detail || "Could not duplicate the profile.", "error");
    }
  };
  const selectedFundedMaxDrawdownMode = useMemo(() => {
    if (!selectedFundedProfile) return "";
    if (String(selectedFundedProfile.challenge_type || "").toUpperCase() !== "INSTANT") return String(selectedFundedPhase?.max_drawdown_mode || "").toUpperCase();
    const rules: any = selectedFundedProfile.rules_json || {};
    const payout: any = selectedFundedProfile.payout_config || {};
    return String(payout.max_drawdown_mode || rules.max_drawdown_mode || "").toUpperCase();
  }, [selectedFundedProfile, selectedFundedPhase]);
  // Display values come from the server's verified broker view; readiness is decided by the server only.
  const brokerFinancials = useMemo(() => brokerFinancialsOf(selectedBroker), [selectedBroker]);
  const brokerMetricsFresh = Boolean(brokerFinancials.synced_at) && !brokerFinancials.stale;
  const readinessKey = useMemo(() => readinessKeyOf(form), [form]);
  const fundedCompatibilityReady = fundedCreateAllowed(form.account_policy_type, readiness, readinessKey);
  const fundedSubscriptionAllowed = accessStatus?.funded_live?.allowed ?? accessStatus?.allowed ?? true;
  const selectedPolicyAccessBlocked = form.account_policy_type === "FUNDED"
    ? fundedSubscriptionAllowed === false
    : accessStatus?.allowed === false;
  const selectedProvider = ((selectedBroker?.broker_code || selectedBroker?.broker_name || "") as string).toUpperCase();
  const isUpstox = selectedProvider === "UPSTOX";
  const isCtrader = selectedProvider === "CTRADER" || selectedProvider === "CTRADER_API";
  // TradeLocker in-progress state is derived by the server from broker history (read-only here).
  const inProgressAuto = form.account_policy_type === "FUNDED" && form.funded_attach_mode === "EXISTING_IN_PROGRESS" && autoDerivesInProgress(selectedProvider);
  const inProgressKey = `${form.broker_account_id}|${form.funded_profile_id}|${form.funded_phase_number}|${inProgressAuto}`;
  const selectedCtraderAccount = (selectedBroker?.metadata_json as any)?.ctrader_selected_account || (selectedBroker?.metadata_json as any)?.selected_account || null;
  const activeInstruments = useMemo(() => {
    const active = marketInstruments.filter((item) => item.is_active !== false);
    return active.length ? active : marketInstruments;
  }, [marketInstruments]);
  const brokerInstrumentChoices = useMemo<MarketInstrument[]>(() => {
    const usable = brokerSymbols.filter((item) => item?.symbol && item.success !== false);
    if (!usable.length) return activeInstruments;
    return usable.map((item) => {
      const exact = String(item.symbol).trim();
      const canonical = activeInstruments.find((candidate) => {
        const a = String(candidate.symbol || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
        const b = exact.toUpperCase().replace(/[^A-Z0-9]/g, "");
        return a === b || b.startsWith(a) || a.startsWith(b);
      });
      return {
        ...(canonical || {}),
        symbol: exact,
        name: item.description || item.name || canonical?.name || exact,
        broker_symbol: exact,
        instrument_key: exact,
        market: selectedProvider || canonical?.market || canonical?.asset_class || "BROKER",
        asset_class: canonical?.asset_class || canonical?.market || undefined,
      } as MarketInstrument;
    });
  }, [brokerSymbols, activeInstruments, selectedProvider]);
  const filteredInstruments = useMemo(() => {
    const q = instrumentSearch.trim().toUpperCase();
    const rows = q
      ? brokerInstrumentChoices.filter((item) => [item.symbol, item.name, item.asset_class, item.market, item.exchange, item.broker_symbol, (item as any).instrument_key].some((value) => String(value || "").toUpperCase().includes(q)))
      : brokerInstrumentChoices;
    return rows.slice(0, 500);
  }, [brokerInstrumentChoices, instrumentSearch]);
  const selectedInstrument = useMemo(() => brokerInstrumentChoices.find((item) => String(item.symbol).toUpperCase() === form.instrument.toUpperCase()), [brokerInstrumentChoices, form.instrument]);
  const selectedInstrumentDisplay = selectedInstrument ? instrumentLabel(selectedInstrument) : form.instrument;
  const selectedMarket = String(selectedInstrument?.market || selectedInstrument?.asset_class || (selectedInstrument as any)?.segment || "").toUpperCase();
  const selectedExchange = String(selectedInstrument?.exchange || form.exchange || "").toUpperCase();
  const isIndianInstrument = selectedMarket.includes("INDIAN") || ["NSE", "NSE_EQ", "NSE_FO", "BSE"].some((value) => selectedExchange.includes(value));
  const resolvedBrokerSymbol = form.broker_symbol || instrumentKeyValue(selectedInstrument) || form.instrument;
  const showInstrumentKeyField = Boolean(
    isUpstox ||
    isIndianInstrument ||
    String((selectedBroker as any)?.requires_instrument_key || "").toLowerCase() === "true" ||
    (selectedInstrument && instrumentKeyValue(selectedInstrument) && instrumentKeyValue(selectedInstrument).toUpperCase() !== String(selectedInstrument.symbol || "").toUpperCase() && isUpstox)
  );
  const showExchangeField = isUpstox || isIndianInstrument;
  const deployableStrategies = useMemo(
    () => strategies.filter((strategy) => form.mode === "LIVE" ? isLiveReady(strategy) : isDemoReady(strategy)),
    [strategies, form.mode],
  );

  useEffect(() => {
    const load = async () => {
      try {
        setLoading(true);
        const [strategyRows, brokerRows, access, instrumentRows, profileRows] = await Promise.all([
          liveTradingApi.listStrategies(),
          liveTradingApi.listBrokerAccounts(),
          liveTradingApi.getLiveAccessStatus().catch(() => null),
          liveTradingApi.listMarketInstruments().catch(() => []),
          fundedBacktestsApi.listProfiles().catch(() => []),
        ]);
        if (access) setAccessStatus(access);
        setStrategies(strategyRows);
        setBrokers(brokerRows);
        setMarketInstruments(instrumentRows);
        setFundedProfiles(profileRows.filter((p) => p.is_active !== false));
      } catch (error: any) {
        showToast(errorMessage(error, "Failed to load form data"), "error");
      } finally {
        setLoading(false);
      }
    };
    load();
  }, [showToast]);

  useEffect(() => {
    if (form.mode === "DEMO" && connectedDemoBrokers.length === 0 && connectedLiveBrokers.length > 0) {
      setForm((prev) => ({ ...prev, mode: "LIVE", broker_account_id: connectedLiveBrokers[0]?.id || "" }));
      return;
    }
    const options = form.mode === "LIVE" ? connectedLiveBrokers : connectedDemoBrokers;
    if (!form.broker_account_id && options.length > 0) {
      setForm((prev) => ({ ...prev, broker_account_id: options[0].id }));
    }
    if (form.broker_account_id && !options.some((broker) => broker.id === form.broker_account_id)) {
      setForm((prev) => ({ ...prev, broker_account_id: options[0]?.id || "" }));
    }
  }, [connectedDemoBrokers, connectedLiveBrokers, form.mode, form.broker_account_id]);

  useEffect(() => {
    const accountId = form.broker_account_id;
    if (!accountId) {
      setBrokerSymbols([]);
      setBrokerSymbolsError(null);
      return;
    }
    let cancelled = false;
    setBrokerSymbolsLoading(true);
    setBrokerSymbolsError(null);
    void liveTradingApi.listBrokerSymbols(accountId, "", 2000).then((rows) => {
      if (cancelled) return;
      const usable = (rows || []).filter((row) => row?.symbol && row.success !== false);
      setBrokerSymbols(usable);
      const failed = (rows || []).find((row) => row?.success === false);
      if (failed && !usable.length) setBrokerSymbolsError(String(failed.message || "Unable to load symbols from selected broker."));
    }).catch((error: any) => {
      if (!cancelled) {
        setBrokerSymbols([]);
        setBrokerSymbolsError(errorMessage(error, "Unable to load symbols from selected broker."));
      }
    }).finally(() => { if (!cancelled) setBrokerSymbolsLoading(false); });
    return () => { cancelled = true; };
  }, [form.broker_account_id]);

  useEffect(() => {
    const first = deployableStrategies[0];
    if (!deployableStrategies.some((strategy) => strategy.id === form.strategy_id)) {
      setForm((prev) => ({
        ...prev,
        strategy_id: first?.id || "",
        name: first ? `${first.name} Live Deployment` : prev.name,
      }));
    }
  }, [deployableStrategies, form.strategy_id]);

  useEffect(() => {
    if (!brokerInstrumentChoices.length) return;
    const preferred = brokerInstrumentChoices.find((item) => String(item.symbol).toUpperCase() === "XAUUSD") || brokerInstrumentChoices.find((item) => String(item.symbol).toUpperCase().startsWith("XAUUSD")) || brokerInstrumentChoices[0];
    if (brokerInstrumentChoices.some((item) => String(item.symbol).toUpperCase() === form.instrument.toUpperCase())) return;
    selectInstrument(preferred.symbol);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [brokerInstrumentChoices, form.instrument]);

  const selectInstrument = (symbol: string) => {
    const instrument = brokerInstrumentChoices.find((item) => String(item.symbol).toUpperCase() === symbol.toUpperCase());
    if (!instrument) {
      setForm((prev) => ({ ...prev, instrument: symbol.toUpperCase() }));
      setInstrumentSearch(symbol.toUpperCase());
      setInstrumentOpen(false);
      return;
    }
    const key = instrumentKeyValue(instrument);
    setForm((prev) => ({
      ...prev,
      instrument: instrument.symbol,
      exchange: instrument.exchange || "",
      segment: instrument.market || instrument.asset_class || "",
      broker_symbol: key || instrument.symbol || "",
      instrument_key: key || instrument.symbol || "",
    }));
    setInstrumentSearch(instrumentLabel(instrument));
    setInstrumentOpen(false);
  };

  useEffect(() => {
    if (selectedInstrument && !instrumentOpen) {
      setInstrumentSearch(instrumentLabel(selectedInstrument));
    }
  }, [selectedInstrument, instrumentOpen]);

  useEffect(() => {
    if (form.account_policy_type !== "FUNDED") return;
    const profile = selectedFundedProfile || fundedProfiles[0] || null;
    if (!profile) return;
    const phase = String(profile.challenge_type || "").toUpperCase() === "INSTANT" ? null : (profile.phases?.[0]?.phase_number ?? null);
    if (!selectedFundedProfile) {
      const riskDefaults = profile.metadata_json?.risk_defaults;
      setForm((prev) => ({
        ...prev,
        funded_profile_id: profile.id,
        funded_phase_number: phase,
        ...(riskDefaults ? {
          funded_risk_mode: riskDefaults.risk_mode as FundedLiveRiskMode,
          ...(riskDefaults.risk_mode === "FIXED" && riskDefaults.fixed_risk_pct != null
            ? { funded_fixed_risk_pct: Number(riskDefaults.fixed_risk_pct) } : {}),
          ...(riskDefaults.safety_buffer_pct != null
            ? { funded_safety_buffer_pct: Number(riskDefaults.safety_buffer_pct) } : {}),
        } : {}),
      }));
    } else if (String(profile.challenge_type || "").toUpperCase() !== "INSTANT" && !profile.phases?.some((p) => p.phase_number === form.funded_phase_number)) {
      setForm((prev) => ({ ...prev, funded_phase_number: phase }));
    }
  }, [form.account_policy_type, form.funded_phase_number, fundedProfiles, selectedFundedProfile]);

  useEffect(() => { setInProgress(null); setInProgressError(null); }, [inProgressKey]);

  /** Read-only server derivation of the in-progress funded state from verified broker history. */
  const loadInProgressState = async () => {
    if (!inProgressAuto || !form.broker_account_id || !form.funded_profile_id) return;
    setInProgressLoading(true);
    setInProgressError(null);
    try {
      setInProgress(await liveTradingApi.deriveFundedInProgressState({
        broker_account_id: form.broker_account_id, funded_profile_id: form.funded_profile_id,
        funded_phase_number: form.funded_phase_number ?? null,
      }));
    } catch (error: any) {
      setInProgress(null);
      setInProgressError(errorMessage(error, "Could not derive the in-progress state from broker history"));
    } finally {
      setInProgressLoading(false);
    }
  };

  const buildDeploymentPayload = () => {
    const resolvedInstrument = selectedInstrument?.symbol || form.instrument;
    const resolvedKey = form.instrument_key || instrumentKeyValue(selectedInstrument) || resolvedInstrument;
    return {
      ...form,
      // Server-generated for TradeLocker in-progress accounts; client values are never sent.
      funded_initialization_json: inProgressAuto ? {} : form.funded_initialization_json,
      broker_account_id: form.broker_account_id || null,
      funded_profile_id: form.account_policy_type === "FUNDED" && form.funded_profile_id ? form.funded_profile_id : null,
      instrument: resolvedInstrument,
      broker_symbol: form.broker_symbol || resolvedKey || resolvedInstrument,
      instrument_key: resolvedKey || null,
      exchange: form.exchange || selectedInstrument?.exchange || null,
      segment: form.segment || selectedInstrument?.market || selectedInstrument?.asset_class || null,
    };
  };

  /** Ask the server for the authoritative verdict (dry-run create validation + funded guard). */
  const checkReadiness = async () => {
    if (!form.broker_account_id || !form.strategy_id) return;
    const key = readinessKey;
    try {
      setReadinessLoading(true);
      const result = await liveTradingApi.validateDeployment(buildDeploymentPayload());
      setReadiness({ key, result });
    } catch (error: any) {
      setReadiness({ key, result: { ready: false, reason: errorMessage(error, "Readiness check failed"), checked_at: new Date().toISOString() } });
    } finally {
      setReadinessLoading(false);
    }
  };

  /** Release the account's previous funded assignment (server-guarded: flat, unused, audited), then re-check. */
  const releaseAssignment = async () => {
    const brokerId = form.broker_account_id;
    if (!brokerId) return;
    if (!window.confirm("Release this account's current funded profile assignment? The server refuses if any deployment, position, order or reservation still uses it. History is kept.")) return;
    setReleasingAssignment(true);
    try {
      await liveTradingApi.releaseFundedAssignment(brokerId, "Released from New Deployment to assign a different funded profile");
      showToast("Funded assignment released", "success");
      await checkReadiness();
    } catch (error: any) {
      showToast(errorMessage(error, "Release refused"), "error");
    } finally {
      setReleasingAssignment(false);
    }
  };

  /** Sync Broker: fresh broker read + saved snapshot, refreshed broker list, then server readiness. */
  const syncSelectedBroker = async () => {
    const brokerId = form.broker_account_id;
    if (!brokerId) return;
    setBrokerSyncing(true);
    setBrokerSyncError(null);
    try {
      const test = await liveTradingApi.testBrokerConnection(brokerId);
      const connection: any = (test as any)?.connection;
      if (connection && connection.connected === false) {
        setBrokerSyncError(String(connection.message || "Broker did not confirm the connection."));
      }
      // Replace the cached broker rows so balance/equity/snapshot time update without a reload.
      const fresh = await liveTradingApi.listBrokerAccounts();
      setBrokers(fresh);
      if (!connection || connection.connected !== false) {
        if (inProgressAuto) await loadInProgressState();
        await checkReadiness();
      }
    } catch (error: any) {
      setBrokerSyncError(errorMessage(error, "Broker sync failed"));
    } finally {
      setBrokerSyncing(false);
    }
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (form.account_policy_type === "FUNDED" && fundedSubscriptionAllowed === false) {
      showToast(accessStatus?.funded_live?.message || "Active paid subscription required for Funded / Prop Live Trading.", "error");
      return;
    }
    if (form.account_policy_type !== "FUNDED" && accessStatus?.allowed === false) {
      showToast("Active subscription required to deploy live strategies", "error");
      return;
    }
    if (!form.strategy_id) {
      showToast("No deployable strategy found for selected mode", "error");
      return;
    }
    if (!form.broker_account_id) {
      showToast("Select a connected broker account.", "error");
      return;
    }
    if (!selectedBroker || String(selectedBroker.status || "").toUpperCase() !== "CONNECTED") {
      showToast("Selected broker account is not connected.", "error");
      return;
    }
    const selectedMode = brokerMode(selectedBroker);
    if (selectedMode && selectedMode !== form.mode) {
      showToast(`Selected broker account is not ${form.mode}.`, "error");
      return;
    }
    if (!selectedInstrument && !form.instrument) {
      showToast("Select instrument from Market Master.", "error");
      return;
    }
    if (form.mode === "LIVE" && connectedLiveBrokers.length === 0) {
      showToast("No connected broker account found for this mode.", "error");
      return;
    }
    if (form.mode === "DEMO" && connectedDemoBrokers.length === 0) {
      showToast("No connected broker account found for this mode.", "error");
      return;
    }
    if (showInstrumentKeyField && !(form.instrument_key || form.broker_symbol)) {
      showToast("Instrument key is required for this broker/instrument.", "error");
      return;
    }
    const selectedInstrumentKey = form.instrument_key || instrumentKeyValue(selectedInstrument);
    if (isUpstox && (!selectedInstrumentKey || !selectedInstrumentKey.includes("|"))) {
      showToast("Selected instrument does not have Upstox instrument_key. Update Market Master first.", "error");
      return;
    }
    if (isCtrader) {
      if (!selectedCtraderAccount) {
        showToast("Please sync/select a cTrader trading account before creating deployment", "error");
        return;
      }
      const accountMode = String(selectedCtraderAccount.account_type || selectedBroker?.mode || "").toUpperCase();
      const normalizedAccountMode = accountMode === "REAL" ? "LIVE" : accountMode;
      if (normalizedAccountMode && normalizedAccountMode !== form.mode) {
        showToast(`Selected cTrader account is not ${form.mode}.`, "error");
        return;
      }
    }
    if (form.account_policy_type === "FUNDED") {
      if (!selectedFundedProfile) { showToast("Select a funded account profile.", "error"); return; }
      if (fundedRuleIssues.length > 0) { showToast(`RULES_INCOMPLETE: the selected profile is missing ${fundedRuleIssues.length} firm rule(s). Edit the profile first.`, "error"); return; }
      if (String(selectedFundedProfile.challenge_type || "").toUpperCase() !== "INSTANT" && !form.funded_phase_number) { showToast("Select the current funded phase.", "error"); return; }
      if (form.funded_risk_mode === "FIXED" && form.funded_fixed_risk_pct <= 0) { showToast("Fixed funded risk must be greater than 0%.", "error"); return; }
      const brokerCurrency = String(brokerFinancials.currency || "").toUpperCase();
      if (brokerCurrency && brokerCurrency !== String(selectedFundedProfile.account_currency || "").toUpperCase()) { showToast(`Broker currency ${brokerCurrency} does not match funded profile currency ${selectedFundedProfile.account_currency}.`, "error"); return; }
      if (form.funded_attach_mode === "EXISTING_IN_PROGRESS" && inProgressAuto && inProgress?.status !== "VERIFIED") {
        showToast("The in-progress account state is not verified from broker history yet. Sync the broker; missing data keeps the deployment blocked.", "error"); return;
      }
      if (form.funded_attach_mode === "EXISTING_IN_PROGRESS" && !inProgressAuto) {
        const init = form.funded_initialization_json || {};
        const positive = (key: string) => Number(init[key] || 0) > 0;
        if (!positive("today_start_balance")) { showToast("Today start balance is required and must be greater than 0 for an existing in-progress funded account.", "error"); return; }
        if (!positive("today_start_equity")) { showToast("Today start equity is required and must be greater than 0 for an existing in-progress funded account.", "error"); return; }
        if (["TRAILING_BALANCE", "HIGH_WATER_MARK"].includes(selectedFundedMaxDrawdownMode) && !positive("existing_high_water_balance")) { showToast("Existing high-water balance is required for this trailing funded account.", "error"); return; }
        if (["TRAILING_EQUITY", "HIGH_WATER_MARK"].includes(selectedFundedMaxDrawdownMode) && !positive("existing_high_water_equity")) { showToast("Existing high-water equity is required for this trailing funded account.", "error"); return; }
        for (const key of ["completed_trading_days", "completed_qualifying_days"]) {
          const value = init[key];
          if (value !== undefined && value !== "" && Number(value) < 0) { showToast(`${key.replace(/_/g, " " )} cannot be negative.`, "error"); return; }
        }
      }
    }
    try {
      setSaving(true);
      const created = await liveTradingApi.createDeployment(buildDeploymentPayload());
      showToast("Deployment created", "success");
      router.push(`/live-trading/${created.id}`);
    } catch (error: any) {
      const gate = extractGateDetail(error);
      if (gate) {
        if (gate.funded_live) {
          setAccessStatus((prev) => ({
            allowed: prev?.allowed ?? true,
            requires_subscription: prev?.requires_subscription ?? false,
            message: prev?.message,
            recommended_coupon: gate.recommended_coupon ?? prev?.recommended_coupon ?? null,
            subscription: prev?.subscription ?? null,
            funded_live: gate.funded_live,
          }));
        } else {
          setAccessStatus(gate);
        }
        showToast(gate.message || gate.funded_live?.message || "Active subscription required to deploy live strategies", "error");
      } else {
        showToast(errorMessage(error, "Failed to create deployment"), "error");
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <PageShell>
      <PageHeader
        title="Create Live Deployment"
        subtitle="Create DEMO or LIVE broker deployments using your connected broker account."
        actions={<Link href="/live-trading"><Button variant="outline" className="gap-2 border-white/10 bg-white/5 text-white hover:bg-white/10"><ArrowLeft className="h-4 w-4" />Back</Button></Link>}
      />

      {accessStatus?.allowed === false && (
        <GlassCard className="mb-6 rounded-3xl border border-amber-300/25 bg-amber-400/10 p-5" hoverEffect={false}>
          <div className="flex flex-col gap-4 md:flex-row md:items-center md:justify-between">
            <div className="flex items-start gap-3">
              <ShieldAlert className="mt-1 h-5 w-5 text-amber-200" />
              <div>
                <h3 className="font-semibold text-white">Subscription required</h3>
                <p className="mt-1 text-sm text-purple-100/75">
                  Live trading deployment is available for active subscribers.
                  {accessStatus.recommended_coupon ? ` Use coupon ${accessStatus.recommended_coupon} for discount.` : ""}
                </p>
              </div>
            </div>
            <div className="flex gap-2">
              {accessStatus.recommended_coupon && <Button onClick={() => router.push(`/billing/checkout?type=subscription&plan=PRO&period=MONTHLY&coupon=${encodeURIComponent(accessStatus.recommended_coupon || "")}`)} className="bg-gradient-to-r from-brand-purple to-brand-violet text-slate-950">Apply Coupon</Button>}
              <Button onClick={() => router.push("/pricing")} className="bg-gradient-to-r from-brand-purple to-brand-violet text-white">View Plans</Button>
            </div>
          </div>
        </GlassCard>
      )}

      <GlassCard className="p-6" hoverEffect={false}>
        {loading ? (
          <p className="text-purple-100">Loading deployable strategies and connected broker accounts...</p>
        ) : (
          <form onSubmit={submit} className="space-y-6">
            <section className="rounded-2xl border border-white/10 bg-white/5 p-5" aria-labelledby="account-type-heading">
              <div className="mb-4">
                <h2 id="account-type-heading" className="text-base font-semibold text-white">Account Type</h2>
                <p className="mt-1 text-xs text-purple-200/75">Choose the account policy first. Broker execution remains DEMO or LIVE in both cases.</p>
              </div>
              <div className="grid gap-3 md:grid-cols-2">
                <button
                  type="button"
                  onClick={() => setForm((prev) => ({ ...prev, account_policy_type: "STANDARD" }))}
                  className={`rounded-2xl border p-4 text-left transition ${form.account_policy_type === "STANDARD" ? "border-cyan-300/50 bg-cyan-400/15 ring-1 ring-cyan-300/30" : "border-white/10 bg-black/10 hover:border-white/20 hover:bg-white/5"}`}
                >
                  <div className="flex items-center justify-between gap-3"><span className="font-semibold text-white">Standard Broker Account</span>{form.account_policy_type === "STANDARD" && <BadgePill>Selected</BadgePill>}</div>
                  <p className="mt-2 text-xs leading-5 text-purple-200/75">Use the existing standard live risk controls and broker execution flow.</p>
                </button>
                <button
                  type="button"
                  onClick={() => setForm((prev) => ({ ...prev, account_policy_type: "FUNDED" }))}
                  className={`rounded-2xl border p-4 text-left transition ${form.account_policy_type === "FUNDED" ? "border-emerald-300/50 bg-emerald-400/15 ring-1 ring-emerald-300/30" : "border-white/10 bg-black/10 hover:border-white/20 hover:bg-white/5"}`}
                >
                  <div className="flex items-center justify-between gap-3"><span className="font-semibold text-white">Funded / Prop Account</span><span className="flex flex-wrap justify-end gap-1"><BadgePill>Subscriber Only</BadgePill>{form.account_policy_type === "FUNDED" && <BadgePill>Selected</BadgePill>}</span></div>
                  <p className="mt-2 text-xs leading-5 text-purple-200/75">Attach an existing funded profile and enforce prop drawdown, phase and dynamic/fixed risk rules server-side. An active paid subscription is required.</p>
                </button>
              </div>
            </section>

            {form.account_policy_type === "FUNDED" && (
              fundedSubscriptionAllowed ? (
                <div className="rounded-xl border border-emerald-400/20 bg-emerald-400/10 p-4 text-sm text-emerald-100">
                  <div className="flex gap-2"><ShieldCheck className="mt-0.5 h-4 w-4" /><span><strong>Funded Live subscriber access:</strong> active. You may configure a Funded / Prop deployment; broker and funded guard readiness are still validated separately.</span></div>
                </div>
              ) : (
                <div className="flex flex-col gap-3 rounded-xl border border-amber-300/25 bg-amber-400/10 p-4 text-sm text-amber-100 md:flex-row md:items-center md:justify-between">
                  <div className="flex gap-2"><ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" /><div><strong>Funded / Prop Live Trading requires an active paid subscription.</strong><div className="mt-1 text-xs text-amber-100/80">The backend also enforces this rule, so the funded deployment cannot be created by bypassing the browser.</div></div></div>
                  <Button type="button" onClick={() => router.push("/pricing")} className="bg-gradient-to-r from-brand-purple to-brand-violet text-white">View Plans</Button>
                </div>
              )
            )}

            <div className="rounded-xl border border-emerald-400/20 bg-emerald-400/10 p-4 text-sm text-emerald-100">
              <div className="flex gap-2"><ShieldCheck className="mt-0.5 h-4 w-4" /><span>DEMO and LIVE deployments require a connected broker account.</span></div>
            </div>

            {!deployableStrategies.length && (
              <div className="rounded-xl border border-amber-400/25 bg-amber-400/10 p-4 text-sm text-amber-100">
                No deployable strategy found for {form.mode}. Run verification/sandbox and ask admin to enable deployment.
              </div>
            )}

            {connectedDemoBrokers.length === 0 && connectedLiveBrokers.length === 0 && (
              <div className="flex flex-col gap-3 rounded-xl border border-amber-400/25 bg-amber-400/10 p-4 text-sm text-amber-100 md:flex-row md:items-center md:justify-between">
                <div>
                  <div className="font-semibold text-white">No connected broker account found.</div>
                  <div>Connect a broker account before creating DEMO or LIVE deployments.</div>
                </div>
                <Link href="/brokers" className="rounded-lg bg-brand-purple px-4 py-2 font-semibold text-white hover:bg-brand-violet">Connect Broker</Link>
              </div>
            )}

            {form.mode === "LIVE" && connectedLiveBrokers.length === 0 && (
              <div className="flex flex-col gap-3 rounded-xl border border-amber-400/25 bg-amber-400/10 p-4 text-sm text-amber-100 md:flex-row md:items-center md:justify-between">
                <div>
                  <div className="font-semibold text-white">No connected broker found for this mode.</div>
                  <div>No connected broker account found for this mode.</div>
                </div>
                <Link href="/brokers" className="rounded-lg bg-brand-purple px-4 py-2 font-semibold text-white hover:bg-brand-violet">Connect Broker</Link>
              </div>
            )}

            {form.mode === "DEMO" && connectedDemoBrokers.length === 0 && connectedLiveBrokers.length > 0 && (
              <div className="flex flex-col gap-3 rounded-xl border border-cyan-400/25 bg-cyan-400/10 p-4 text-sm text-cyan-100 md:flex-row md:items-center md:justify-between">
                <div>
                  <div className="font-semibold text-white">No connected DEMO broker found.</div>
                  <div>Connect a DEMO broker account, or switch to LIVE if your LIVE broker account is connected.</div>
                </div>
                <Link href="/brokers" className="rounded-lg bg-brand-purple px-4 py-2 font-semibold text-white hover:bg-brand-violet">Connect Broker</Link>
              </div>
            )}

            <div className="grid grid-cols-1 gap-5 md:grid-cols-2 xl:grid-cols-3">
              <Field label="Deployment name" help="A friendly name to identify this broker deployment in your workspace."><input required className={inputClass} value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} /></Field>
              <Field label="Deployable strategy" help="Only strategies approved for the selected mode are shown here."><select required className={selectClass} value={form.strategy_id} onChange={(e) => setForm({ ...form, strategy_id: e.target.value })}>{deployableStrategies.length === 0 && <option value="">No deployable strategy found</option>}{deployableStrategies.map((strategy) => <option key={strategy.id} value={strategy.id}>{strategy.name} • {form.mode === "LIVE" ? "Live Approved" : "Demo Ready"}</option>)}</select></Field>

              <Field label="Instrument" help="Search symbols from the selected connected broker. Broker naming/suffixes are preserved exactly; Market Master is only a fallback.">
                <div className="relative">
                  <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-purple-200/70" />
                  <input
                    className={`${inputClass} pl-9 pr-9`}
                    value={instrumentOpen ? instrumentSearch : selectedInstrumentDisplay}
                    onFocus={() => { setInstrumentOpen(true); setInstrumentSearch(""); }}
                    onChange={(e) => { setInstrumentOpen(true); setInstrumentSearch(e.target.value); }}
                    placeholder="Search symbol, name, market, exchange..."
                  />
                  <ChevronDown className="pointer-events-none absolute right-3 top-2.5 h-4 w-4 text-purple-200/70" />
                  {instrumentOpen && (
                    <div className="absolute z-30 mt-2 max-h-72 w-full overflow-y-auto rounded-xl border border-white/10 bg-slate-950/95 p-1 shadow-2xl backdrop-blur-xl">
                      {brokerSymbolsLoading && <div className="px-3 py-2 text-xs text-purple-200">Loading exact symbols from selected broker…</div>}
                      {!brokerSymbolsLoading && !brokerInstrumentChoices.length && <div className="px-3 py-2 text-xs text-amber-200">No instruments returned by the selected broker or Market Master.</div>}
                      {!brokerSymbolsLoading && brokerInstrumentChoices.length > 0 && filteredInstruments.length === 0 && <div className="px-3 py-2 text-xs text-amber-200">No matching instruments found.</div>}
                      {filteredInstruments.map((instrument) => (
                        <button
                          key={String(instrument.id || instrument.symbol)}
                          type="button"
                          onMouseDown={(e) => e.preventDefault()}
                          onClick={() => selectInstrument(instrument.symbol)}
                          className="block w-full rounded-lg px-3 py-2 text-left text-sm text-purple-50 hover:bg-white/10"
                        >
                          {instrumentLabel(instrument)}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                <p className={`mt-1 text-xs ${brokerSymbolsError ? "text-amber-200" : "text-purple-300"}`}>{brokerSymbolsError || (brokerSymbols.length ? `Loaded ${brokerSymbols.length} exact symbols from ${selectedProvider || "broker"}. ${instrumentOpen && instrumentSearch.trim() ? `Showing ${filteredInstruments.length} matching result(s); clear the search box to see all.` : `Showing up to ${Math.min(500, brokerInstrumentChoices.length)} instruments in the dropdown.`}` : form.broker_account_id ? "Using Market Master fallback until broker symbols are available." : "Select a broker account first.")}</p>
              </Field>

              <Field label="Timeframe" help="The candle timeframe used by the live strategy runner."><select className={selectClass} value={form.timeframe} onChange={(e) => setForm({ ...form, timeframe: e.target.value })}>{["M5", "M15", "M30", "H1", "H4", "D1"].map((tf) => <option key={tf} value={tf}>{tf}</option>)}</select></Field>

              {showInstrumentKeyField ? (
                <Field label={isUpstox ? "Upstox instrument key" : "Broker symbol / instrument key"} help={isUpstox ? "Required for Upstox Indian instruments." : "Broker-specific symbol or instrument key required for this broker/instrument."}>
                  <input className={inputClass} placeholder={isUpstox ? "NSE_EQ|INE002A01018" : "Broker symbol / instrument key"} value={form.instrument_key} onChange={(e) => setForm({ ...form, instrument_key: e.target.value.trim(), broker_symbol: e.target.value.trim() })} />
                  <p className="text-xs text-purple-300">{isUpstox ? "Required for Upstox Indian instruments." : "Used only for broker-specific symbol mapping."}</p>
                </Field>
              ) : selectedInstrument && resolvedBrokerSymbol && resolvedBrokerSymbol.toUpperCase() !== String(selectedInstrument.symbol || "").toUpperCase() ? (
                <div className="rounded-xl border border-white/10 bg-white/5 p-4 text-sm text-purple-100">
                  <div className="text-xs uppercase tracking-wide text-purple-300">Mapping</div>
                  <div className="mt-1 font-medium text-white">Broker symbol: {resolvedBrokerSymbol}</div>
                </div>
              ) : null}

              {showExchangeField && (
                <Field label="Exchange / Segment" help="Exchange or segment mapping used by Indian brokers, for example NSE_EQ or NSE_FO.">
                  <input className={inputClass} placeholder="NSE_EQ / NSE_FO" value={form.exchange} onChange={(e) => setForm({ ...form, exchange: e.target.value.toUpperCase() })} />
                  {form.segment && <p className="text-xs text-purple-300">Segment: {form.segment}</p>}
                </Field>
              )}

              <Field label="Mode" help="DEMO and LIVE are broker execution environments. Funded is a separate account policy, not a broker mode."><select className={selectClass} value={form.mode} onChange={(e) => setForm({ ...form, mode: e.target.value as LiveMode, broker_account_id: "" })}><option value="DEMO" disabled={connectedDemoBrokers.length === 0}>DEMO / Broker</option><option value="LIVE" disabled={connectedLiveBrokers.length === 0}>LIVE / Broker</option></select></Field>
              <Field label="Broker account" help="Required for DEMO and LIVE broker execution. Risk is calculated from broker account balance/equity where available."><select required className={selectClass} value={form.broker_account_id} onChange={(e) => setForm({ ...form, broker_account_id: e.target.value })}><option value="">Select connected {form.mode} broker</option>{brokerOptions.map((broker) => {
                const code = String(broker.broker_code || broker.broker_name || "BROKER").toUpperCase();
                const mode = brokerMode(broker) || form.mode;
                const login = broker.login_id || (broker.metadata_json as any)?.selected_account?.login || (broker.metadata_json as any)?.selected_account?.account_number || "";
                const server = broker.server_name || (broker.metadata_json as any)?.selected_account?.server || (broker.metadata_json as any)?.selected_account?.server_name || "";
                const suffix = [login, server].filter(Boolean).join("/");
                const label = `${code} • ${broker.account_label || broker.broker_name || "Broker"} • ${mode} • ${broker.status || "CONNECTED"}${suffix ? ` • ${suffix}` : ""}`;
                return <option key={broker.id} value={broker.id}>{label}</option>;
              })}</select>
                <div className="mt-2 flex flex-wrap items-center gap-2">
                  <Button type="button" onClick={syncSelectedBroker} disabled={!form.broker_account_id || brokerSyncing || readinessLoading} title="Sync broker balance/equity and re-check readiness" className="h-8 gap-2 bg-white/10 px-3 text-xs text-white hover:bg-white/15">
                    {brokerSyncing || readinessLoading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
                    {brokerSyncing ? "Syncing broker…" : readinessLoading ? "Checking readiness…" : "Sync Broker"}
                  </Button>
                  {selectedBroker && <span className={`text-xs ${brokerMetricsFresh ? "text-emerald-200" : "text-amber-200"}`}>
                    Last sync: {brokerFinancials.synced_at ? new Date(String(brokerFinancials.synced_at)).toLocaleString() : "never"}{brokerFinancials.synced_at ? (brokerMetricsFresh ? " • fresh" : " • stale") : ""}
                    {form.account_policy_type !== "FUNDED" && brokerFinancials.balance != null ? ` • Balance ${Number(brokerFinancials.balance).toLocaleString(undefined, { maximumFractionDigits: 2 })}` : ""}
                    {form.account_policy_type !== "FUNDED" && brokerFinancials.equity != null ? ` • Equity ${Number(brokerFinancials.equity).toLocaleString(undefined, { maximumFractionDigits: 2 })}` : ""}
                    {form.account_policy_type !== "FUNDED" && brokerFinancials.currency ? ` ${brokerFinancials.currency}` : ""}
                  </span>}
                </div>
                {brokerSyncError && <p className="mt-1 text-xs text-rose-300">Sync error: {brokerSyncError}</p>}
                <p className="text-xs text-purple-300">Risk is calculated from broker account balance/equity where available.</p></Field>

              {form.account_policy_type === "STANDARD" && <Field label="Risk per trade" help="Percent of broker balance/equity risked on one trade. Example: 1% means 0.01 internally."><select className={selectClass} value={form.risk_per_trade} onChange={(e) => setForm({ ...form, risk_per_trade: Number(e.target.value) })}>{riskOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}</select><p className="text-xs text-purple-300">Displayed as percent. Stored internally as decimal fraction.</p></Field>}
              <Field label="RR ratio" help="Reward-to-risk target used when the strategy or runtime engine calculates target price."><select className={selectClass} value={form.rr_ratio} onChange={(e) => setForm({ ...form, rr_ratio: Number(e.target.value) })}>{rrOptions.map((value) => <option key={value} value={value}>1:{value}</option>)}</select></Field>
              {form.account_policy_type === "STANDARD" && <Field label="Max daily loss" help="Optional AlgoAgentX daily-loss guard. None means no extra deployment-level daily-loss cap; broker/funded rules still apply where relevant."><select className={selectClass} value={form.max_daily_loss == null ? "NONE" : String(form.max_daily_loss)} onChange={(e) => setForm({ ...form, max_daily_loss: e.target.value === "NONE" ? null : Number(e.target.value) })}><option value="NONE">None / Unlimited</option>{maxDailyLossOptions.map((value) => <option key={value} value={value}>{value}</option>)}</select></Field>}
              <Field label="Max trades per day" help="Optional deployment-level trade-count cap. None means AlgoAgentX will not add a daily trade limit; the strategy may emit all valid signals subject to the other live risk checks."><select className={selectClass} value={form.max_trades_per_day == null ? "NONE" : String(form.max_trades_per_day)} onChange={(e) => setForm({ ...form, max_trades_per_day: e.target.value === "NONE" ? null : Number(e.target.value) })}><option value="NONE">None / Strategy signals</option>{maxTradesPerDayOptions.map((value) => <option key={value} value={value}>{value}</option>)}</select></Field>
              <Field label="Max open positions" help="Maximum open positions allowed at the same time for this deployment."><input type="number" className={inputClass} value={form.max_open_positions} onChange={(e) => setForm({ ...form, max_open_positions: Number(e.target.value) })} /></Field>
            </div>

            {form.account_policy_type === "FUNDED" && (
              <div className="space-y-4 rounded-2xl border border-emerald-300/20 bg-emerald-300/5 p-5">
                <div className="flex items-start gap-3">
                  <ShieldCheck className="mt-0.5 h-5 w-5 text-emerald-300" />
                  <div><h3 className="font-semibold text-white">Funded Account Guard</h3><p className="text-xs text-purple-200/75">Prop-firm rules are enforced by the API from fresh broker balance/equity. Legacy fallback deployment capital is never used for funded sizing.</p></div>
                </div>
                <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
                  <Field label="Funded Account Profile" help="Existing funded profile is snapshotted into this live deployment so later profile edits cannot silently change active rules.">
                    <select className={selectClass} value={form.funded_profile_id} onChange={(e) => selectFundedProfile(fundedProfiles.find((x) => x.id === e.target.value))}>
                      <option value="">Select funded profile</option>{([["Global templates", true], ["My private profiles", false]] as Array<[string, boolean]>).map(([groupLabel, isTemplate]) => { const rows = fundedProfiles.filter((p) => Boolean(p.is_template) === isTemplate); return rows.length ? <optgroup key={groupLabel} label={groupLabel}>{rows.map((p) => <option key={p.id} value={p.id}>{p.is_template ? "[Template] " : ""}{p.name} · v{p.version ?? 1} · {p.provider_name || "Provider"} · {p.account_currency} {Number(p.account_size).toLocaleString()}</option>)}</optgroup> : null; })}
                    </select>
                  </Field>
                  {selectedFundedProfile && String(selectedFundedProfile.challenge_type || "").toUpperCase() !== "INSTANT" && <Field label="Current Stage / Phase" help="Live phase does not advance automatically. PASS READY waits for explicit provider transition."><select className={selectClass} value={form.funded_phase_number ?? ""} onChange={(e) => setForm({ ...form, funded_phase_number: Number(e.target.value) })}>{(selectedFundedProfile.phases || []).map((p) => <option key={p.phase_number} value={p.phase_number}>{p.phase_name || `Phase ${p.phase_number}`}</option>)}</select></Field>}
                  <Field label="Attach Mode" help="Use Existing In-Progress only when attaching an already-traded funded account. Trailing rules may require provider high-water/start-of-day values."><select className={selectClass} value={form.funded_attach_mode} onChange={(e) => setForm({ ...form, funded_attach_mode: e.target.value as FundedAttachMode })}><option value="NEW_OR_RESET_ACCOUNT">New / Reset Account</option><option value="EXISTING_IN_PROGRESS">Existing In-Progress Account</option></select></Field>
                  <Field label="Funded Risk Mode" help="Dynamic selects the profile risk ladder by account return. Fixed uses one requested risk percentage, still capped by funded loss capacity."><select className={selectClass} value={form.funded_risk_mode} onChange={(e) => setForm({ ...form, funded_risk_mode: e.target.value as FundedLiveRiskMode })}><option value="DYNAMIC">Dynamic Risk Ladder</option><option value="FIXED">Fixed Risk %</option></select></Field>
                  {form.funded_risk_mode === "FIXED" && <Field label="Fixed funded risk" help="Requested risk per entry. The funded guard may reduce it near a DD boundary."><select className={selectClass} value={form.funded_fixed_risk_pct} onChange={(e) => setForm({ ...form, funded_fixed_risk_pct: Number(e.target.value) })}>{riskOptions.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}</select></Field>}
                  <Field label="Safety Buffer %" help="AlgoAgentX conservative buffer applied to remaining daily/max drawdown capacity. 5 means 5% of remaining capacity is reserved."><input type="number" min="0" max="99" step="0.5" className={inputClass} value={form.funded_safety_buffer_pct * 100} onChange={(e) => setForm({ ...form, funded_safety_buffer_pct: Number(e.target.value) / 100 })} /></Field>
                  <Field label="Configured maximum risk %" help="Optional hard cap above dynamic/fixed requested risk."><input type="number" min="0.01" max="10" step="0.25" className={inputClass} value={form.funded_configured_max_risk_pct * 100} onChange={(e) => setForm({ ...form, funded_configured_max_risk_pct: Number(e.target.value) / 100 })} /></Field>
                  <Field label="Additional AlgoAgentX Daily Safety Cap" help="Optional extra AlgoAgentX loss cap. None means no extra deployment-level cap; the funded profile remains authoritative."><select className={selectClass} value={form.max_daily_loss == null ? "NONE" : String(form.max_daily_loss)} onChange={(e) => setForm({ ...form, max_daily_loss: e.target.value === "NONE" ? null : Number(e.target.value) })}><option value="NONE">None / Funded rules only</option>{maxDailyLossOptions.map((value) => <option key={value} value={value}>{value}</option>)}</select></Field>
                </div>

                <div className="flex flex-wrap items-center gap-2" data-testid="funded-profile-tools">
                  <Button type="button" size="sm" variant="outline" className="border-white/10 bg-white/5 text-white hover:bg-white/10" onClick={() => setProfileDialog({ open: true, mode: "create", initial: null })}>Create profile</Button>
                  {selectedFundedProfile && <Button type="button" size="sm" variant="outline" className="border-white/10 bg-white/5 text-white hover:bg-white/10" onClick={duplicateFundedProfile}>Duplicate as my profile</Button>}
                  {selectedFundedProfile && !selectedFundedProfile.is_template && <Button type="button" size="sm" variant="outline" className="border-white/10 bg-white/5 text-white hover:bg-white/10" onClick={() => setProfileDialog({ open: true, mode: "edit", initial: selectedFundedProfile })}>Edit profile (new version)</Button>}
                  {selectedFundedProfile && <ProfileLineage profile={selectedFundedProfile} templates={fundedProfiles.filter((p) => p.is_template)} />}
                </div>
                {selectedFundedProfile && <ProfileRuleStatus profile={selectedFundedProfile} phaseNumber={form.funded_phase_number} />}
                {selectedFundedProfile && <ProfileVersionHistory key={selectedFundedProfile.id} profileId={selectedFundedProfile.id} />}
                {selectedFundedProfile && <FundedReadinessPanel
                  profileLabel={`${selectedFundedProfile.name} v${selectedFundedProfile.version ?? 1}${String(selectedFundedProfile.challenge_type || "").toUpperCase() !== "INSTANT" ? ` · Phase ${form.funded_phase_number ?? "—"}` : ""}`}
                  accountLabel={selectedBroker ? `${selectedBroker.account_label} (${brokerMode(selectedBroker)})` : null}
                  stats={[
                    { label: "Provider", value: selectedFundedProfile.provider_name || "—" },
                    { label: "Account size", value: `${selectedFundedProfile.account_currency} ${Number(selectedFundedProfile.account_size).toLocaleString()}` },
                    ...(selectedFundedPhase ? [
                      { label: "Daily DD", value: `${(Number(selectedFundedPhase.daily_drawdown_pct) * 100).toFixed(2)}% · ${selectedFundedPhase.daily_drawdown_mode}` },
                      { label: "Max DD", value: `${(Number(selectedFundedPhase.max_drawdown_pct) * 100).toFixed(2)}% · ${selectedFundedPhase.max_drawdown_mode}` },
                    ] : []),
                    { label: "Rule timezone", value: String((selectedFundedProfile.rules_json as any)?.rule_timezone || "UTC") },
                    { label: "Challenge", value: String(selectedFundedProfile.challenge_type || "—") },
                    { label: "Balance", value: brokerFinancials.balance != null ? `${Number(brokerFinancials.balance).toLocaleString(undefined, { maximumFractionDigits: 2 })} ${brokerFinancials.currency || ""}`.trim() : "Not synced" },
                    { label: "Equity", value: brokerFinancials.equity != null ? `${Number(brokerFinancials.equity).toLocaleString(undefined, { maximumFractionDigits: 2 })} ${brokerFinancials.currency || ""}`.trim() : "Not synced" },
                    { label: "Broker data", value: brokerMetricsFresh ? "Fresh" : "Stale" },
                  ]}
                  guardStats={readinessGuardStats(readiness?.result)}
                  state={readinessStateOf(readinessLoading, readiness, readinessKey)}
                  checkedAt={readiness?.result.checked_at}
                  reason={readiness?.result.reason}
                  canRecheck={Boolean(form.broker_account_id && form.strategy_id)}
                  onRecheck={checkReadiness}
                  onRelease={isAssignmentConflict(readiness?.result.reason) ? releaseAssignment : undefined}
                  releasing={releasingAssignment}
                />}

                {form.funded_risk_mode === "DYNAMIC" && selectedFundedProfile && <div className="rounded-xl border border-white/10 bg-black/10 p-4"><div className="mb-2 text-xs font-semibold uppercase tracking-wide text-purple-200">Dynamic risk ladder snapshot</div><div className="grid gap-2 md:grid-cols-2 xl:grid-cols-3">{(selectedFundedProfile.risk_tiers || []).filter((t) => t.is_active).map((tier) => <div key={`${tier.sort_order}-${tier.name}`} className="rounded-lg border border-white/10 bg-white/5 px-3 py-2 text-xs text-purple-100"><div className="font-medium text-white">{tier.name}</div><div>{tier.min_account_return_pct == null ? "−∞" : `${(Number(tier.min_account_return_pct) * 100).toFixed(2)}%`} → {tier.max_account_return_pct == null ? "+∞" : `${(Number(tier.max_account_return_pct) * 100).toFixed(2)}%`} · Risk {(Number(tier.risk_percent) * 100).toFixed(2)}%</div></div>)}</div></div>}

                {inProgressAuto && <FundedInProgressStatePanel state={inProgress} loading={inProgressLoading} error={inProgressError} onDerive={loadInProgressState} canDerive={Boolean(form.broker_account_id && form.funded_profile_id)} />}
                {form.funded_attach_mode === "EXISTING_IN_PROGRESS" && !inProgressAuto && <details className="rounded-xl border border-amber-300/20 bg-amber-400/5 p-4"><summary className="cursor-pointer text-sm font-medium text-amber-100">Advanced in-progress account state</summary><p className="mt-2 text-xs text-amber-100/80">Today start balance/equity are required. Drawdown mode: <strong>{selectedFundedMaxDrawdownMode || "profile-defined"}</strong>. Historical high-water values become required for trailing rules; AlgoAgentX will not guess them.</p><div className="mt-4 grid gap-4 md:grid-cols-2 xl:grid-cols-3">{[
                  ["today_start_balance", "Today start balance"], ["today_start_equity", "Today start equity"], ["existing_high_water_balance", "Existing high-water balance"], ["existing_high_water_equity", "Existing high-water equity"], ["completed_trading_days", "Completed trading days"], ["completed_qualifying_days", "Completed qualifying days"],
                ].map(([key, label]) => <Field key={key} label={label} help="Required when needed to reconstruct an existing funded provider state safely. The API validates all required values again."><input type="number" min="0" step={String(key).includes("days") ? "1" : "0.01"} className={inputClass} value={String(form.funded_initialization_json[key] ?? "")} onChange={(e) => setForm({ ...form, funded_initialization_json: { ...form.funded_initialization_json, [key]: e.target.value === "" ? "" : Number(e.target.value) } })} /></Field>)}</div></details>}
              </div>
            )}

            {isUpstox && <div className="rounded-xl border border-cyan-400/25 bg-cyan-400/10 p-4 text-sm text-cyan-100">Upstox deployment requires the Upstox instrument key. Example Reliance: NSE_EQ|INE002A01018.</div>}
            {isCtrader && <div className="rounded-xl border border-purple-400/25 bg-purple-400/10 p-4 text-sm text-purple-100">cTrader deployment uses the selected synced cTrader account. LIVE also requires platform cTrader LIVE configuration.</div>}

            <div className="flex flex-wrap gap-4 rounded-xl border border-white/10 bg-white/5 p-4">
              <label className="flex items-center gap-2 text-sm text-purple-100"><input type="checkbox" checked={form.allow_short} onChange={(e) => setForm({ ...form, allow_short: e.target.checked })} />Allow short<FieldHelpTooltip label="Allow short" content="Allow the strategy to open short/sell positions when sell signals are approved." /></label>
              <label className="flex items-center gap-2 text-sm text-purple-100"><input type="checkbox" checked={form.auto_trade_enabled} onChange={(e) => setForm({ ...form, auto_trade_enabled: e.target.checked })} />Auto trade enabled<FieldHelpTooltip label="Auto trade enabled" content="When enabled, approved signals can be sent to the execution engine. Keep disabled until QA is complete." /></label>
            </div>

            <Button disabled={saving || !form.strategy_id || !form.broker_account_id || selectedPolicyAccessBlocked || (form.account_policy_type === "FUNDED" && !fundedCompatibilityReady)} className="border-0 bg-gradient-to-r from-brand-purple to-brand-violet text-white hover:brightness-110">{selectedPolicyAccessBlocked ? (form.account_policy_type === "FUNDED" ? "Funded Subscription Required" : "Subscription Required") : saving ? "Creating..." : "Create Deployment"}</Button>
          </form>
        )}
      </GlassCard>
      <ProfileDialog open={profileDialog.open} onOpenChange={(open) => setProfileDialog((prev) => ({ ...prev, open }))} initial={profileDialog.initial} mode={profileDialog.mode} onSaved={(profile) => { void reloadFundedProfiles(profile.id); }} />
    </PageShell>
  );
}

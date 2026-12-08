"use client";

import { useEffect, useMemo, useState } from "react";
import { Database, Edit, Loader2, Plus, RefreshCcw, Save, Search, X } from "lucide-react";
import { toast } from "sonner";

import { adminApi, MarketMasterAssetClass, MarketMasterInstrument, MarketMasterInstrumentPayload } from "@/lib/api/admin";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { GlassCard } from "@/components/ui/GlassCard";
import { PageHeader } from "@/components/ui/PageHeader";

const fieldClass =
  "w-full rounded-xl border border-border/60 bg-card/25 px-3 py-2 text-sm text-foreground outline-none transition-colors placeholder:text-muted-foreground focus:border-primary/50 focus:ring-2 focus:ring-primary/35";

const quantityModes = ["SHARES", "LOTS", "UNITS", "CONTRACTS"];
const exchangeOptions = ["GLOBAL", "MT5", "BINANCE", "NSE", "BSE", "UPSTOX", "ZERODHA", "ANGEL", "DHAN", "GROWW", "BYBIT", "OKX"];
const assetClassOptions = ["FOREX", "METAL", "CRYPTO", "INDIAN_EQUITY", "INDIAN_INDEX", "FUTURES", "COMMODITY"];
const currencyOptions = ["USD", "INR", "EUR", "GBP", "JPY", "USDT"];
const currencySymbols: Record<string, string> = { USD: "$", INR: "₹", EUR: "€", GBP: "£", JPY: "¥", USDT: "$" };

const instrumentPresets: Array<{ label: string; payload: MarketMasterInstrumentPayload }> = [
  { label: "XAUUSD · Gold vs US Dollar · MT5 suffix m", payload: { symbol: "XAUUSD", name: "Gold vs US Dollar", exchange: "MT5", market: "METAL", instrument_type: "METAL", asset_class: "METAL", base_currency: "XAU", quote_currency: "USD", account_currency: "USD", currency_symbol: "$", price_unit_name: "points", quantity_mode: "LOTS", contract_size: 100, tick_size: 0.01, tick_value_per_lot: 1, pip_size: 0.01, min_lot: 0.01, lot_step: 0.01, price_precision: 2, quantity_precision: 2, broker_symbol: "XAUUSDm", is_active: true, is_tradeable_backtest: true, is_tradeable_live: true } },
  { label: "XAGUSD · Silver vs US Dollar · MT5 suffix m", payload: { symbol: "XAGUSD", name: "Silver vs US Dollar", exchange: "MT5", market: "METAL", instrument_type: "METAL", asset_class: "METAL", base_currency: "XAG", quote_currency: "USD", account_currency: "USD", currency_symbol: "$", price_unit_name: "points", quantity_mode: "LOTS", contract_size: 5000, tick_size: 0.001, tick_value_per_lot: 5, pip_size: 0.001, min_lot: 0.01, lot_step: 0.01, price_precision: 3, quantity_precision: 2, broker_symbol: "XAGUSDm", is_active: true, is_tradeable_backtest: true, is_tradeable_live: true } },
  { label: "BTCUSD · Bitcoin vs US Dollar · MT5 suffix m", payload: { symbol: "BTCUSD", name: "Bitcoin vs US Dollar", exchange: "MT5", market: "CRYPTO", instrument_type: "CRYPTO", asset_class: "CRYPTO", base_currency: "BTC", quote_currency: "USD", account_currency: "USD", currency_symbol: "$", price_unit_name: "points", quantity_mode: "LOTS", contract_size: 1, tick_size: 0.01, tick_value_per_lot: 0.01, pip_size: 0.01, min_lot: 0.01, lot_step: 0.01, price_precision: 2, quantity_precision: 2, broker_symbol: "BTCUSDm", is_active: true, is_tradeable_backtest: true, is_tradeable_live: true } },
  { label: "GBPUSD · Pound vs US Dollar · MT5 suffix m", payload: { symbol: "GBPUSD", name: "Great Britain Pound vs US Dollar", exchange: "MT5", market: "FOREX", instrument_type: "FOREX", asset_class: "FOREX", base_currency: "GBP", quote_currency: "USD", account_currency: "USD", currency_symbol: "$", price_unit_name: "pips", quantity_mode: "LOTS", contract_size: 100000, tick_size: 0.00001, tick_value_per_lot: 1, pip_size: 0.0001, min_lot: 0.01, lot_step: 0.01, price_precision: 5, quantity_precision: 2, broker_symbol: "GBPUSDm", is_active: true, is_tradeable_backtest: true, is_tradeable_live: true } },
  { label: "GBPJPY · Pound vs Japanese Yen · MT5 suffix m", payload: { symbol: "GBPJPY", name: "Great Britain Pound vs Japanese Yen", exchange: "MT5", market: "FOREX", instrument_type: "FOREX", asset_class: "FOREX", base_currency: "GBP", quote_currency: "JPY", account_currency: "USD", currency_symbol: "$", price_unit_name: "pips", quantity_mode: "LOTS", contract_size: 100000, tick_size: 0.001, tick_value_per_lot: 1, pip_size: 0.01, min_lot: 0.01, lot_step: 0.01, price_precision: 3, quantity_precision: 2, broker_symbol: "GBPJPYm", is_active: true, is_tradeable_backtest: true, is_tradeable_live: true } },
  { label: "USDJPY · US Dollar vs Japanese Yen · MT5 suffix m", payload: { symbol: "USDJPY", name: "US Dollar vs Japanese Yen", exchange: "MT5", market: "FOREX", instrument_type: "FOREX", asset_class: "FOREX", base_currency: "USD", quote_currency: "JPY", account_currency: "USD", currency_symbol: "$", price_unit_name: "pips", quantity_mode: "LOTS", contract_size: 100000, tick_size: 0.001, tick_value_per_lot: 1, pip_size: 0.01, min_lot: 0.01, lot_step: 0.01, price_precision: 3, quantity_precision: 2, broker_symbol: "USDJPYm", is_active: true, is_tradeable_backtest: true, is_tradeable_live: true } },
  { label: "EURUSD · Euro vs US Dollar · MT5 suffix m", payload: { symbol: "EURUSD", name: "Euro vs US Dollar", exchange: "MT5", market: "FOREX", instrument_type: "FOREX", asset_class: "FOREX", base_currency: "EUR", quote_currency: "USD", account_currency: "USD", currency_symbol: "$", price_unit_name: "pips", quantity_mode: "LOTS", contract_size: 100000, tick_size: 0.00001, tick_value_per_lot: 1, pip_size: 0.0001, min_lot: 0.01, lot_step: 0.01, price_precision: 5, quantity_precision: 2, broker_symbol: "EURUSDm", is_active: true, is_tradeable_backtest: true, is_tradeable_live: true } },
  { label: "EURCAD · Euro vs Canadian Dollar · MT5 suffix m", payload: { symbol: "EURCAD", name: "Euro vs Canadian Dollar", exchange: "MT5", market: "FOREX", instrument_type: "FOREX", asset_class: "FOREX", base_currency: "EUR", quote_currency: "CAD", account_currency: "USD", currency_symbol: "$", price_unit_name: "pips", quantity_mode: "LOTS", contract_size: 100000, tick_size: 0.00001, tick_value_per_lot: 1, pip_size: 0.0001, min_lot: 0.01, lot_step: 0.01, price_precision: 5, quantity_precision: 2, broker_symbol: "EURCADm", is_active: true, is_tradeable_backtest: true, is_tradeable_live: true } },
];

type FieldDef = { key: keyof MarketMasterInstrumentPayload; label: string; type?: "text" | "number" | "integer" | "checkbox" | "select" | "decimal"; options?: string[]; hint?: string };

const TRADING_COSTS_SECTION_TITLE = "4. Trading costs (Forex/CFD)";

const editorSections: Array<{ title: string; description: string; fields: FieldDef[] }> = [
  {
    title: "1. General information",
    description: "Identity, classification and currencies.",
    fields: [
      { key: "symbol", label: "Symbol *" },
      { key: "name", label: "Instrument Name" },
      { key: "exchange", label: "Exchange / Data Source *", type: "select", options: exchangeOptions },
      { key: "asset_class", label: "Asset Class", type: "select" },
      { key: "market", label: "Market", type: "select", options: assetClassOptions },
      { key: "instrument_type", label: "Instrument Type", type: "select", options: assetClassOptions },
      { key: "broker_symbol", label: "Broker Symbol", hint: "e.g. XAUUSDm for MT5 suffix brokers" },
      { key: "base_currency", label: "Base Currency" },
      { key: "quote_currency", label: "Quote Currency" },
      { key: "account_currency", label: "Account Currency", type: "select", options: currencyOptions },
      { key: "currency_symbol", label: "Currency Symbol", type: "select", options: ["$", "₹", "€", "£", "¥"] },
    ],
  },
  {
    title: "2. Contract and quantity specifications",
    description: "LOTS instruments need contract size, minimum lot and lot step.",
    fields: [
      { key: "quantity_mode", label: "Quantity Mode", type: "select", options: quantityModes },
      { key: "contract_size", label: "Contract Size", type: "number" },
      { key: "lot_size", label: "Lot Size (units per lot)", type: "integer" },
      { key: "min_lot", label: "Min Lot", type: "number" },
      { key: "max_lot", label: "Max Lot", type: "number" },
      { key: "lot_step", label: "Lot Step", type: "number" },
      { key: "min_quantity", label: "Min Quantity", type: "number" },
      { key: "max_quantity", label: "Max Quantity", type: "number" },
      { key: "quantity_step", label: "Quantity Step", type: "number" },
      { key: "quantity_precision", label: "Quantity Precision (decimals)", type: "integer" },
    ],
  },
  {
    title: "3. Pricing / tick specifications",
    description: "Tick size is required for tradeable instruments.",
    fields: [
      { key: "tick_size", label: "Tick Size", type: "number" },
      { key: "tick_value_per_lot", label: "Tick Value / Lot", type: "number" },
      { key: "pip_size", label: "Pip Size", type: "number" },
      { key: "price_precision", label: "Price Precision (decimals)", type: "integer" },
      { key: "price_unit_name", label: "Price Unit", type: "select", options: ["points", "pips", "rupees", "ticks"] },
    ],
  },
  {
    title: TRADING_COSTS_SECTION_TITLE,
    description: "Backtest cost defaults for Forex/CFD (lot-based) instruments. Users may override them per run.",
    fields: [
      { key: "historical_price_basis", label: "Historical Price Basis", type: "select", options: ["BID", "MID", "ASK", "UNKNOWN"], hint: "Price side of imported candles. Non-zero costs run only on BID." },
      { key: "default_spread_price", label: "Default Spread (price units)", type: "decimal", hint: "e.g. 0.25 for XAUUSD, 0.00012 for EURUSD" },
      { key: "commission_per_lot_round_turn", label: "Commission / Lot Round Turn", type: "decimal", hint: "Account currency per 1 lot, open + close" },
      { key: "default_slippage_price", label: "Default Slippage (price units)", type: "decimal", hint: "Applied to entries, stops and market exits" },
    ],
  },
  {
    title: "5. Trading availability",
    description: "Inactive instruments pause automatic history fetching (Auto Fetch preference is kept) and cannot be backtested.",
    fields: [
      { key: "is_active", label: "Active", type: "checkbox" },
      { key: "is_tradeable_backtest", label: "Backtest Tradeable", type: "checkbox" },
      { key: "is_tradeable_live", label: "Live Tradeable", type: "checkbox" },
    ],
  },
];

const allFieldKeys = editorSections.flatMap((section) => section.fields.map((field) => field.key));
const costFieldKeys = ["default_spread_price", "commission_per_lot_round_turn", "default_slippage_price"] as const;
const DECIMAL_RE = /^(\d+(\.\d*)?|\.\d+)$/;
/** Trading costs exist only for lot-based Forex/CFD instruments (backend cost model: LOTS only). */
const isLotBased = (form: Record<string, any>) => String(form.quantity_mode || "").toUpperCase() === "LOTS";
const positiveKeys = ["contract_size", "tick_size", "tick_value_per_lot", "pip_size", "min_lot", "max_lot", "lot_step", "min_quantity", "max_quantity", "quantity_step"] as const;
const assetQuantityModes: Record<string, string[]> = {
  FOREX: ["LOTS"], METAL: ["LOTS"], CRYPTO: ["LOTS", "UNITS"], INDIAN_EQUITY: ["SHARES"], US_STOCK: ["SHARES"],
  INDIAN_INDEX: ["CONTRACTS", "LOTS"], FUTURES: ["CONTRACTS", "LOTS"], COMMODITY: ["CONTRACTS", "LOTS"],
};

function getErrorMessage(error: any, fallback: string) {
  const detail = error?.response?.data?.detail;
  if (Array.isArray(detail)) {
    return detail.map((item: any) => `${Array.isArray(item?.loc) ? item.loc[item.loc.length - 1] : "field"}: ${item?.msg || "invalid"}`).join("; ");
  }
  return detail || error?.response?.data?.message || error?.message || fallback;
}

function formatValue(value: any) {
  if (value === null || value === undefined || value === "") return "—";
  return String(value);
}

const isBlank = (value: unknown) => value === undefined || value === null || value === "";

/** Mirrors backend rules so the admin sees problems before saving. Backend remains authoritative. */
function validateForm(form: MarketMasterInstrumentPayload): Record<string, string> {
  const errors: Record<string, string> = {};
  const v = form as Record<string, any>;
  if (!String(v.symbol || "").trim()) errors.symbol = "Symbol is required";
  if (!String(v.exchange || "").trim()) errors.exchange = "Exchange is required";
  for (const key of positiveKeys) {
    if (!isBlank(v[key]) && !(Number(v[key]) > 0)) errors[key] = "Must be greater than 0";
  }
  if (!isBlank(v.lot_size) && !(Number.isInteger(Number(v.lot_size)) && Number(v.lot_size) >= 1)) errors.lot_size = "Must be a whole number ≥ 1";
  for (const key of ["price_precision", "quantity_precision"]) {
    if (!isBlank(v[key]) && !(Number.isInteger(Number(v[key])) && Number(v[key]) >= 0 && Number(v[key]) <= 10)) errors[key] = "Whole number 0–10";
  }
  if (!isBlank(v.min_quantity) && !isBlank(v.max_quantity) && Number(v.min_quantity) > Number(v.max_quantity)) errors.min_quantity = "Cannot exceed Max Quantity";
  if (!isBlank(v.min_lot) && !isBlank(v.max_lot) && Number(v.min_lot) > Number(v.max_lot)) errors.min_lot = "Cannot exceed Max Lot";
  if (!isBlank(v.tick_size) && !isBlank(v.pip_size) && Number(v.pip_size) < Number(v.tick_size)) errors.pip_size = "Cannot be smaller than Tick Size";
  if (isBlank(v.tick_size) && (v.is_tradeable_backtest || v.is_tradeable_live)) errors.tick_size = "Required for tradeable instruments";
  if (v.quantity_mode === "LOTS") {
    for (const key of ["contract_size", "min_lot", "lot_step"]) if (isBlank(v[key])) errors[key] = errors[key] || "Required for LOTS";
  }
  if (isLotBased(v)) {
    const tick = isBlank(v.tick_size) ? null : Number(v.tick_size);
    for (const key of costFieldKeys) {
      const raw = v[key];
      if (isBlank(raw)) continue;
      const text = String(raw).trim();
      if (!DECIMAL_RE.test(text) || !Number.isFinite(Number(text))) { errors[key] = "Non-negative decimal, e.g. 0.25"; continue; }
      const value = Number(text);
      if (key !== "commission_per_lot_round_turn" && value > 0 && tick !== null && value < tick) {
        errors[key] = `Below tick size (${tick}): enter price units, not MT5 points`;
      }
    }
  }
  const allowed = v.asset_class ? assetQuantityModes[v.asset_class] : undefined;
  if (allowed && v.quantity_mode && !allowed.includes(v.quantity_mode)) errors.quantity_mode = `${v.asset_class} uses ${allowed.join(" or ")}`;
  return errors;
}

function normalizePatch(values: MarketMasterInstrumentPayload): MarketMasterInstrumentPayload {
  const next: MarketMasterInstrumentPayload = { ...values };
  for (const key of Object.keys(next) as Array<keyof MarketMasterInstrumentPayload>) {
    const value = next[key];
    if (value === "") (next as any)[key] = null;
  }
  for (const key of costFieldKeys) {
    const value = (next as any)[key];
    if (typeof value === "string") (next as any)[key] = value.trim() === "" ? null : Number(value.trim());
  }
  return next;
}

type TriState = "" | "true" | "false";
const triToBool = (value: TriState) => (value === "" ? undefined : value === "true");

export default function AdminMarketMasterPage() {
  const [items, setItems] = useState<MarketMasterInstrument[]>([]);
  const [assetClasses, setAssetClasses] = useState<MarketMasterAssetClass[]>([]);
  const [search, setSearch] = useState("");
  const [assetFilter, setAssetFilter] = useState("");
  const [exchangeFilter, setExchangeFilter] = useState("");
  const [activeFilter, setActiveFilter] = useState<TriState>("");
  const [backtestFilter, setBacktestFilter] = useState<TriState>("");
  const [liveFilter, setLiveFilter] = useState<TriState>("");
  const [seenExchanges, setSeenExchanges] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [editing, setEditing] = useState<MarketMasterInstrument | null>(null);
  const [form, setForm] = useState<MarketMasterInstrumentPayload>({});
  const [serverError, setServerError] = useState("");
  const [showErrors, setShowErrors] = useState(false);

  const activeCount = useMemo(() => items.filter((item) => item.is_active).length, [items]);
  const backtestCount = useMemo(() => items.filter((item) => item.is_active && item.is_tradeable_backtest).length, [items]);
  const liveCount = useMemo(() => items.filter((item) => item.is_active && item.is_tradeable_live).length, [items]);
  const assetChoices = useMemo(() => Array.from(new Set([...assetClasses.map((item) => item.code), ...assetClassOptions])).sort(), [assetClasses]);
  const exchangeChoices = useMemo(() => Array.from(new Set([...exchangeOptions, ...seenExchanges])).sort(), [seenExchanges]);
  const formErrors = useMemo(() => validateForm(form), [form]);
  const hasFilters = Boolean(search || assetFilter || exchangeFilter || activeFilter || backtestFilter || liveFilter);

  const loadData = async (nextSearch = search) => {
    setLoading(true);
    try {
      const [instrumentRows, classRows] = await Promise.all([
        adminApi.getMarketMasterInstruments(nextSearch.trim() || undefined, {
          asset_class: assetFilter || undefined,
          exchange: exchangeFilter || undefined,
          is_active: triToBool(activeFilter),
          is_tradeable_backtest: triToBool(backtestFilter),
          is_tradeable_live: triToBool(liveFilter),
        }),
        adminApi.getMarketMasterAssetClasses(),
      ]);
      setItems(instrumentRows || []);
      setAssetClasses(classRows || []);
      setSeenExchanges((prev) => Array.from(new Set([...prev, ...(instrumentRows || []).map((row) => String(row.exchange || "")).filter(Boolean)])));
    } catch (error) {
      toast.error(getErrorMessage(error, "Failed to load market master data"));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadData();
    // Filters reload immediately; free-text search is submitted explicitly.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [assetFilter, exchangeFilter, activeFilter, backtestFilter, liveFilter]);

  const resetDialogState = () => { setServerError(""); setShowErrors(false); };

  const openEditor = (item: MarketMasterInstrument) => {
    resetDialogState();
    setEditing(item);
    const next: Record<string, any> = {};
    for (const key of allFieldKeys) {
      const value = (item as any)[key];
      next[key] = typeof value === "boolean" ? value : value ?? "";
    }
    next.exchange = item.exchange || "GLOBAL";
    next.market = item.market || item.asset_class || "";
    next.instrument_type = item.instrument_type || item.asset_class || "";
    setForm(next as MarketMasterInstrumentPayload);
  };

  const openCreate = () => {
    resetDialogState();
    setEditing({ id: 0, symbol: "", name: "", is_active: true, is_tradeable_backtest: true, is_tradeable_live: false });
    setForm({ ...instrumentPresets[0].payload });
  };

  const saveInstrument = async () => {
    if (!editing) return;
    setShowErrors(true);
    setServerError("");
    if (Object.keys(formErrors).length) {
      toast.error("Fix the highlighted fields before saving");
      return;
    }
    setSaving(true);
    try {
      if (editing.id === 0) {
        const createPayload = normalizePatch(form) as Record<string, any>;
        if (!isLotBased(createPayload)) {
          for (const key of [...costFieldKeys, "historical_price_basis"]) delete createPayload[key];
        }
        await adminApi.createMarketMasterInstrument(createPayload as MarketMasterInstrumentPayload);
        toast.success("Instrument created");
      } else {
        // Send only changed fields: unchanged legacy values are never rewritten.
        const patch: Record<string, any> = {};
        for (const key of allFieldKeys) {
          const before = (editing as any)[key] ?? "";
          const after = (form as any)[key] ?? "";
          if (String(before) !== String(after)) patch[key] = after;
        }
        if (!isLotBased(form as Record<string, any>)) {
          for (const key of [...costFieldKeys, "historical_price_basis"]) delete patch[key];
        }
        if (!Object.keys(patch).length) {
          toast.info("No changes to save");
          setEditing(null);
          return;
        }
        await adminApi.updateMarketMasterInstrument(editing.id, normalizePatch(patch as MarketMasterInstrumentPayload));
        toast.success("Instrument updated");
      }
      setEditing(null);
      await loadData();
    } catch (error) {
      const message = getErrorMessage(error, "Failed to save instrument");
      setServerError(message);
      toast.error(message);
    } finally {
      setSaving(false);
    }
  };

  const updateField = (key: keyof MarketMasterInstrumentPayload, value: any) => {
    setForm((prev) => {
      const next = { ...prev, [key]: value };
      if (key === "account_currency" && typeof value === "string" && currencySymbols[value]) {
        next.currency_symbol = currencySymbols[value];
      }
      if (key === "asset_class" && typeof value === "string") {
        next.market = next.market || value;
        next.instrument_type = next.instrument_type || value;
      }
      return next;
    });
  };

  const applyPreset = (indexValue: string) => {
    const index = Number(indexValue);
    const preset = Number.isFinite(index) ? instrumentPresets[index] : null;
    if (!preset) return;
    setForm((prev) => ({ ...prev, ...preset.payload }));
    toast.success(`${preset.payload.symbol} preset applied`);
  };

  const clearFilters = () => {
    setSearch(""); setAssetFilter(""); setExchangeFilter(""); setActiveFilter(""); setBacktestFilter(""); setLiveFilter("");
    if (!assetFilter && !exchangeFilter && !activeFilter && !backtestFilter && !liveFilter) loadData("");
  };

  const renderField = (field: FieldDef) => {
    const value = (form as any)[field.key];
    const error = showErrors ? formErrors[field.key as string] : undefined;
    const errorNode = error ? <span className="block text-xs text-rose-300">{error}</span> : field.hint ? <span className="block text-xs text-purple-100/55">{field.hint}</span> : null;
    const cls = `${fieldClass} ${error ? "border-rose-400/70" : ""}`;
    if (field.type === "checkbox") {
      return (
        <label key={field.key} className="flex items-center justify-between gap-3 rounded-2xl border border-white/10 bg-white/5 px-4 py-3 text-sm text-purple-100">
          <span>{field.label}</span>
          <input type="checkbox" checked={Boolean(value)} onChange={(event) => updateField(field.key, event.target.checked)} className="h-5 w-5 accent-violet-500" />
        </label>
      );
    }
    if (field.type === "select") {
      const options = field.key === "asset_class" ? assetChoices : field.key === "exchange" ? exchangeChoices : field.options || [];
      const withCurrent = value && !options.includes(value) ? [value, ...options] : options;
      return (
        <label key={field.key} className="space-y-2 text-sm text-purple-100">
          <span>{field.label}</span>
          <select className={cls} value={(value as string) || ""} onChange={(event) => updateField(field.key, event.target.value)}>
            <option value="">Select</option>
            {withCurrent.map((option) => <option key={option} value={option}>{option}</option>)}
          </select>
          {errorNode}
        </label>
      );
    }
    if (field.type === "decimal") {
      return (
        <label key={field.key} className="space-y-2 text-sm text-purple-100">
          <span>{field.label}</span>
          <input
            className={cls}
            type="text"
            inputMode="decimal"
            placeholder="Not set"
            value={value ?? ""}
            onChange={(event) => updateField(field.key, event.target.value.replace(",", "."))}
          />
          {errorNode}
        </label>
      );
    }
    const numeric = field.type === "number" || field.type === "integer";
    return (
      <label key={field.key} className="space-y-2 text-sm text-purple-100">
        <span>{field.label}</span>
        <input
          className={cls}
          type={numeric ? "number" : "text"}
          step={field.type === "integer" ? 1 : numeric ? "any" : undefined}
          min={numeric ? 0 : undefined}
          value={value ?? ""}
          onChange={(event) => {
            const raw = event.target.value;
            updateField(field.key, numeric ? (raw === "" ? "" : Number(raw)) : field.key === "symbol" ? raw.toUpperCase() : raw);
          }}
        />
        {errorNode}
      </label>
    );
  };

  const triSelect = (label: string, value: TriState, onChange: (next: TriState) => void, yes: string, no: string) => (
    <label className="space-y-1 text-xs text-purple-100/75">
      <span>{label}</span>
      <select className={fieldClass} value={value} onChange={(event) => onChange(event.target.value as TriState)}>
        <option value="">All</option>
        <option value="true">{yes}</option>
        <option value="false">{no}</option>
      </select>
    </label>
  );

  const flagBadge = (on: boolean, yes = "Yes", no = "No") => (
    <Badge className={on ? "border-emerald-400/30 bg-emerald-500/10 text-emerald-100" : "border-rose-400/30 bg-rose-500/10 text-rose-100"}>{on ? yes : no}</Badge>
  );

  return (
    <div className="space-y-6">
      <PageHeader
        title="Market Master"
        subtitle="Manage instrument specifications, quantity rules, ticks, and backtest/live availability."
        actions={
          <div className="flex flex-wrap gap-2">
            <Button className="rounded-xl" variant="outline" onClick={() => loadData()} disabled={loading}>
              <RefreshCcw className="mr-2 h-4 w-4" /> Refresh
            </Button>
            <Button className="rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet text-white" onClick={openCreate}>
              <Plus className="mr-2 h-4 w-4" /> Add Instrument
            </Button>
          </div>
        }
      />

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {[["Shown Instruments", items.length], ["Active", activeCount], ["Backtest Tradeable", backtestCount], ["Live Tradeable", liveCount]].map(([label, value]) => (
          <GlassCard key={String(label)} className="p-5" depth={2}>
            <p className="text-sm text-purple-100/75">{label}</p>
            <p className="mt-2 text-3xl font-bold text-white">{value}</p>
          </GlassCard>
        ))}
      </div>

      <GlassCard className="p-5" depth={3}>
        <div className="mb-4 flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
          <div className="flex items-center gap-3">
            <div className="flex h-11 w-11 items-center justify-center rounded-2xl border border-white/10 bg-white/10 text-purple-100">
              <Database className="h-5 w-5" />
            </div>
            <div>
              <h2 className="text-lg font-semibold text-white">Instrument Master</h2>
              <p className="text-sm text-purple-100/70">Indian stocks, indices, forex, metals, crypto and future markets.</p>
            </div>
          </div>
          <form className="flex gap-2" onSubmit={(event) => { event.preventDefault(); loadData(search); }}>
            <div className="relative">
              <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-purple-100/60" />
              <input className={`${fieldClass} pl-9`} placeholder="Search symbol / name / broker symbol..." value={search} onChange={(event) => setSearch(event.target.value)} />
            </div>
            <Button type="submit" className="rounded-xl" variant="outline" disabled={loading}>Search</Button>
          </form>
        </div>

        <div className="mb-5 grid gap-3 sm:grid-cols-2 lg:grid-cols-6">
          <label className="space-y-1 text-xs text-purple-100/75">
            <span>Asset Class</span>
            <select className={fieldClass} value={assetFilter} onChange={(event) => setAssetFilter(event.target.value)}>
              <option value="">All</option>
              {assetChoices.map((code) => <option key={code} value={code}>{code}</option>)}
            </select>
          </label>
          <label className="space-y-1 text-xs text-purple-100/75">
            <span>Exchange</span>
            <select className={fieldClass} value={exchangeFilter} onChange={(event) => setExchangeFilter(event.target.value)}>
              <option value="">All</option>
              {exchangeChoices.map((code) => <option key={code} value={code}>{code}</option>)}
            </select>
          </label>
          {triSelect("Status", activeFilter, setActiveFilter, "Active", "Inactive")}
          {triSelect("Backtest Tradeable", backtestFilter, setBacktestFilter, "Yes", "No")}
          {triSelect("Live Tradeable", liveFilter, setLiveFilter, "Yes", "No")}
          <div className="flex items-end">
            <Button type="button" variant="outline" className="w-full rounded-xl" onClick={clearFilters} disabled={!hasFilters || loading}>Clear filters</Button>
          </div>
        </div>

        <div className="admin-table-scroll overflow-x-auto rounded-2xl border border-white/10">
          <table className="admin-data-table w-full min-w-[1180px] text-left text-sm">
            <thead className="bg-white/10 text-xs uppercase tracking-wide text-purple-100/75">
              <tr>
                {["Symbol / Name", "Asset / Exchange", "Currency", "Qty Mode", "Contract", "Lot (min–max / step)", "Qty (min–max / step)", "Tick / Pip", "Precision", "Active", "Backtest", "Live", ""].map((h) => (
                  <th key={h} className={`px-4 py-3 ${h === "" ? "text-right" : ""}`}>{h || "Action"}</th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-white/10">
              {loading ? (
                <tr>
                  <td colSpan={13} className="px-4 py-10 text-center text-purple-100/80">
                    <Loader2 className="mx-auto mb-2 h-6 w-6 animate-spin" /> Loading market master...
                  </td>
                </tr>
              ) : items.length === 0 ? (
                <tr>
                  <td colSpan={13} className="px-4 py-10 text-center text-purple-100/80">{hasFilters ? "No instruments match these filters." : "No instruments found."}</td>
                </tr>
              ) : (
                items.map((item) => (
                  <tr key={item.id} className={`text-purple-50 transition-colors hover:bg-white/5 ${item.is_active ? "" : "opacity-70"}`}>
                    <td className="px-4 py-3"><div className="font-semibold text-white">{item.symbol}</div><div className="text-xs text-purple-100/65">{formatValue(item.name)}{item.broker_symbol ? ` · ${item.broker_symbol}` : ""}</div></td>
                    <td className="px-4 py-3">{formatValue(item.asset_class)}<div className="text-xs text-purple-100/65">{formatValue(item.exchange)}</div></td>
                    <td className="px-4 py-3">{formatValue(item.account_currency)}</td>
                    <td className="px-4 py-3"><Badge className="border-violet-400/30 bg-violet-500/10 text-violet-100">{formatValue(item.quantity_mode)}</Badge></td>
                    <td className="px-4 py-3">{formatValue(item.contract_size)}{item.lot_size ? <div className="text-xs text-purple-100/65">lot size {item.lot_size}</div> : null}</td>
                    <td className="px-4 py-3">{formatValue(item.min_lot)} – {formatValue(item.max_lot)}<div className="text-xs text-purple-100/65">step {formatValue(item.lot_step)}</div></td>
                    <td className="px-4 py-3">{formatValue(item.min_quantity)} – {formatValue(item.max_quantity)}<div className="text-xs text-purple-100/65">step {formatValue(item.quantity_step)}</div></td>
                    <td className="px-4 py-3">{formatValue(item.tick_size)}<div className="text-xs text-purple-100/65">pip {formatValue(item.pip_size)} · value {formatValue(item.tick_value_per_lot)}</div></td>
                    <td className="px-4 py-3">{formatValue(item.price_precision)} / {formatValue(item.quantity_precision)}</td>
                    <td className="px-4 py-3">{flagBadge(item.is_active, "Active", "Inactive")}</td>
                    <td className="px-4 py-3">{flagBadge(item.is_tradeable_backtest)}</td>
                    <td className="px-4 py-3">{flagBadge(item.is_tradeable_live)}</td>
                    <td className="px-4 py-3 text-right">
                      <Button size="sm" className="rounded-xl" variant="outline" onClick={() => openEditor(item)}>
                        <Edit className="mr-2 h-4 w-4" /> Edit
                      </Button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </GlassCard>

      <Dialog open={Boolean(editing)} onOpenChange={(open) => !open && setEditing(null)}>
        <DialogContent className="max-h-[92vh] max-w-4xl overflow-y-auto border-white/10 bg-navy-800 text-white shadow-2xl">
          <DialogHeader>
            <DialogTitle className="flex items-center justify-between text-white">
              <span>{editing?.id === 0 ? "Add Instrument" : `Edit ${editing?.symbol}`}</span>
              <Button variant="ghost" size="sm" className="rounded-xl text-white hover:bg-white/10" onClick={() => setEditing(null)}>
                <X className="h-4 w-4" />
              </Button>
            </DialogTitle>
          </DialogHeader>

          {editing?.id === 0 ? (
            <div className="rounded-2xl border border-violet-400/20 bg-violet-500/10 p-4">
              <label className="space-y-2 text-sm text-purple-100">
                <span>Quick Instrument Preset</span>
                <select className={fieldClass} onChange={(event) => applyPreset(event.target.value)} defaultValue="">
                  <option value="">Choose preset to auto-fill symbol, broker symbol, lot, tick, pip, currency</option>
                  {instrumentPresets.map((preset, index) => (
                    <option key={preset.label} value={index}>{preset.label}</option>
                  ))}
                </select>
              </label>
              <p className="mt-2 text-xs text-purple-100/70">For MT5 suffix brokers, keep internal Symbol clean, for example XAUUSD, and set Broker Symbol as XAUUSDm.</p>
            </div>
          ) : (
            <p className="text-xs text-purple-100/70">Only changed fields are saved. Renaming a symbol is refused while live deployments reference it.</p>
          )}

          {serverError ? <div role="alert" className="rounded-xl border border-rose-400/40 bg-rose-500/10 p-3 text-sm text-rose-100">{serverError}</div> : null}
          {showErrors && Object.keys(formErrors).length ? (
            <div role="alert" className="rounded-xl border border-amber-400/40 bg-amber-500/10 p-3 text-sm text-amber-100">
              {Object.keys(formErrors).length} field(s) need attention.
            </div>
          ) : null}

          <div className="space-y-5">
            {editorSections.map((section) => {
              const isCostSection = section.title === TRADING_COSTS_SECTION_TITLE;
              if (isCostSection && !isLotBased(form as Record<string, any>)) {
                return (
                  <section key={section.title} className="rounded-2xl border border-white/10 bg-white/[0.03] p-4 text-xs text-purple-100/65">
                    <h3 className="text-sm font-semibold text-white">{section.title}</h3>
                    <p>Trading-cost defaults apply only to lot-based Forex/CFD instruments (Quantity Mode LOTS).</p>
                  </section>
                );
              }
              return (
                <section key={section.title} className="space-y-3 rounded-2xl border border-white/10 bg-white/[0.03] p-4">
                  <div>
                    <h3 className="text-sm font-semibold text-white">{section.title}</h3>
                    <p className="text-xs text-purple-100/65">{section.description}</p>
                  </div>
                  {isCostSection ? (
                    <div className="rounded-xl border border-violet-400/20 bg-violet-500/10 p-3 text-xs leading-relaxed text-purple-100/80" data-testid="price-units-help">
                      Enter spread and slippage in <strong>price units</strong>, the same units as the candle prices — not MT5 points.
                      Example: XAUUSD with tick size 0.01 and a 25-point spread → <strong>0.25</strong>. EURUSD with tick size 0.00001 and a
                      12-point (1.2 pip) spread → <strong>0.00012</strong>. Points × tick size = price units.
                      {(form as any).tick_size ? <> Tick size for this instrument: <strong>{String((form as any).tick_size)}</strong>.</> : null}
                      {" "}Leave a value empty to make users enter it themselves (0 is used if they do not).
                    </div>
                  ) : null}
                  <div className="grid gap-4 sm:grid-cols-2 md:grid-cols-3">{section.fields.map(renderField)}</div>
                </section>
              );
            })}
          </div>

          <div className="flex justify-end gap-3 border-t border-white/10 pt-4">
            <Button variant="outline" className="rounded-xl" onClick={() => setEditing(null)} disabled={saving}>Cancel</Button>
            <Button className="rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet text-white" onClick={saveInstrument} disabled={saving}>
              {saving ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Save className="mr-2 h-4 w-4" />}
              Save
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}

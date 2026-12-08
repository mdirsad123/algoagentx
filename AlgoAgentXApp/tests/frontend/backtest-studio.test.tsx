/**
 * BT-UI-01/02: trading-cost form logic, date presets and the shared Trading Costs section
 * (node:test + react-dom/server, no network). No cost math is tested here because the
 * frontend does none: the backend calculates every cost.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import { TradingCostsResult, TradingCostsSection, tradingCostsSummaryLabel } from "@/components/backtest-workspace/TradingCostsSection";
import type { InstrumentOption, TradingCostsPreview } from "@/lib/api/backtests";
import { resolveDatePreset } from "@/lib/backtest/datePresets";
import {
  INITIAL_TRADING_COSTS,
  evaluateTradingCosts,
  parseCostInput,
  tradingCostsStateFromSnapshot,
  withPreviewFingerprint,
  type TradingCostsState,
} from "@/lib/backtest/tradingCosts";

const noop = () => undefined;

const gold = (overrides: Partial<InstrumentOption> = {}): InstrumentOption => ({
  id: 1,
  symbol: "XAUUSD",
  quantity_mode: "LOTS",
  tick_size: 0.01,
  account_currency: "USD",
  default_spread_price: 0.25,
  commission_per_lot_round_turn: 7,
  default_slippage_price: 0.05,
  historical_price_basis: "BID",
  ...overrides,
});

const state = (patch: Partial<TradingCostsState> = {}): TradingCostsState => ({ ...INITIAL_TRADING_COSTS, ...patch });

// ------------------------------------------------------------------ decimal parsing

test("cost inputs accept non-negative decimals only", () => {
  assert.deepEqual(parseCostInput(""), { value: null });
  assert.equal(parseCostInput("0.25").value, 0.25);
  assert.equal(parseCostInput(".5").value, 0.5);
  assert.equal(parseCostInput("0.00012").value, 0.00012);
  for (const bad of ["-1", "abc", "1e3", "1,5", "0.2.5"]) assert.ok(parseCostInput(bad).error, bad);
});

// ------------------------------------------------------------------ evaluation

const backendCheck = (patch: Partial<TradingCostsPreview> = {}): TradingCostsPreview => ({
  enabled: true,
  valid: true,
  errors: [],
  price_basis: "BID",
  ...patch,
});


test("non lot-based instruments never send costs", () => {
  const result = evaluateTradingCosts(gold({ quantity_mode: "SHARES" }), state({ toggle: "on" }));
  assert.equal(result.applicable, false);
  assert.equal(result.enabled, false);
  assert.equal(result.request, null);
  assert.deepEqual(result.errors, []);
});

test("costs are never enabled automatically, even for a declared-BID instrument with defaults", () => {
  const auto = evaluateTradingCosts(gold(), state());
  assert.equal(auto.enabled, false);
  assert.equal(auto.request, null);
  assert.equal(auto.canOfferDefaults, false, "nothing is offered before the backend verifies the data");
});

test("defaults are offered only after the backend verifies BID, and a manual choice is preserved", () => {
  const verifiedBid = backendCheck({ enabled: false, price_basis: "BID" });
  const offer = evaluateTradingCosts(gold({ historical_price_basis: null }), state(), verifiedBid);
  assert.equal(offer.canOfferDefaults, true);
  assert.equal(offer.enabled, false);

  for (const basis of ["UNKNOWN", "MID", "ASK"]) {
    const noOffer = evaluateTradingCosts(gold(), state(), backendCheck({ enabled: false, price_basis: basis }));
    assert.equal(noOffer.canOfferDefaults, false, basis);
    assert.ok(noOffer.resolutionHint, basis);
  }
  assert.match(
    evaluateTradingCosts(gold(), state(), backendCheck({ enabled: false, price_basis: "UNKNOWN" })).resolutionHint || "",
    /Market Master/,
  );

  // An explicit "off" is never overridden by an offer.
  assert.equal(evaluateTradingCosts(gold(), state({ toggle: "off" }), verifiedBid).canOfferDefaults, false);
  // No defaults configured: nothing to offer.
  const bare = gold({ default_spread_price: null, commission_per_lot_round_turn: null, default_slippage_price: null });
  assert.equal(evaluateTradingCosts(bare, state(), verifiedBid).canOfferDefaults, false);
});

test("costs switched on send nulls so the backend fills instrument defaults", () => {
  const result = evaluateTradingCosts(gold(), state({ toggle: "on" }));
  assert.equal(result.enabled, true);
  assert.equal(result.blocked, false);
  assert.deepEqual(result.request, {
    enabled: true,
    spread_price: null,
    commission_per_lot_round_turn: null,
    slippage_price: null,
    slippage_on: "ENTRY_AND_STOP",
  });
  assert.ok(result.fields.every((field) => field.usingDefault));
});

test("user overrides are sent as numbers", () => {
  const result = evaluateTradingCosts(gold(), state({ toggle: "on", spread: "0.3", commission: "0" }));
  assert.equal(result.request?.spread_price, 0.3);
  assert.equal(result.request?.commission_per_lot_round_turn, 0);
  assert.equal(result.request?.slippage_price, null);
});

test("costs are off by default for every declared price basis", () => {
  for (const basis of [null, "BID", "UNKNOWN", "MID", "ASK"]) {
    const result = evaluateTradingCosts(gold({ historical_price_basis: basis }), state());
    assert.equal(result.enabled, false, String(basis));
    assert.equal(result.request, null);
  }
});

test("the declared basis alone never blocks: it is a hint until the backend preview verifies the data", () => {
  const undeclared = evaluateTradingCosts(gold({ historical_price_basis: null }), state({ toggle: "on" }));
  assert.equal(undeclared.blocked, false);
  assert.equal(undeclared.basisDeclared, false);
  assert.equal(undeclared.basisSource, "declared");
  assert.deepEqual(undeclared.errors, []);
  assert.match(undeclared.basisNote || "", /Preview checks the stored candles/);
  assert.ok(undeclared.request, "an explicit toggle is still sent for backend verification");

  const mid = evaluateTradingCosts(gold({ historical_price_basis: "MID" }), state({ toggle: "on" }));
  assert.equal(mid.blocked, false);
  assert.match(mid.basisNote || "", /MID/);
});

test("backend effective basis overrides the declared one and its rejection blocks the run", () => {
  // Declared BID, but the stored candles resolve to UNKNOWN: the backend wins and blocks.
  const rejected = evaluateTradingCosts(
    gold(),
    state({ toggle: "on" }),
    backendCheck({ valid: false, price_basis: "UNKNOWN", errors: ["Trading costs cannot be applied: candle price basis is UNKNOWN."] }),
  );
  assert.equal(rejected.basis, "UNKNOWN");
  assert.equal(rejected.basisSource, "preview");
  assert.equal(rejected.blocked, true);
  assert.match(rejected.blockReason || "", /UNKNOWN/);
  assert.equal(tradingCostsSummaryLabel(rejected), "Fix trading costs");

  // Undeclared instrument whose feed provenance is BID: verified by the backend, runnable.
  const verified = evaluateTradingCosts(gold({ historical_price_basis: null }), state({ toggle: "on" }), backendCheck());
  assert.equal(verified.basis, "BID");
  assert.equal(verified.basisSource, "preview");
  assert.equal(verified.blocked, false);
  assert.equal(verified.basisNote, undefined);
});

test("a backend check is ignored when costs are off", () => {
  const result = evaluateTradingCosts(gold(), state({ toggle: "off" }), backendCheck({ valid: false, errors: ["x"] }));
  assert.equal(result.blocked, false);
  assert.equal(result.request, null);
});

test("all-zero costs are allowed on any basis", () => {
  const result = evaluateTradingCosts(
    gold({ historical_price_basis: "UNKNOWN" }),
    state({ toggle: "on", spread: "0", commission: "0", slippage: "0" }),
  );
  assert.equal(result.blocked, false);
  assert.deepEqual(result.errors, []);
});

test("slippage turned off does not count as a non-zero cost", () => {
  const result = evaluateTradingCosts(
    gold({ historical_price_basis: "UNKNOWN", default_spread_price: null, commission_per_lot_round_turn: null }),
    state({ toggle: "on", slippageOn: "NONE" }),
  );
  assert.equal(result.hasNonZero, false);
  assert.equal(result.blocked, false);
});

test("invalid override blocks the run and points at price units below the tick size", () => {
  const invalid = evaluateTradingCosts(gold(), state({ toggle: "on", spread: "abc" }));
  assert.ok(invalid.errors.some((error) => error.includes("Spread")));

  const points = evaluateTradingCosts(gold({ tick_size: 0.01 }), state({ toggle: "on", spread: "0.001" }));
  assert.match(points.fields[0].warning || "", /price units/);
});

test("turning costs off explicitly drops the costs section", () => {
  const result = evaluateTradingCosts(gold(), state({ toggle: "off" }));
  assert.equal(result.enabled, false);
  assert.equal(result.request, null);
  assert.equal(tradingCostsSummaryLabel(result), "Off");
});

test("rerun snapshot restores only user-entered values", () => {
  assert.deepEqual(tradingCostsStateFromSnapshot(undefined), INITIAL_TRADING_COSTS);
  assert.equal(tradingCostsStateFromSnapshot({ enabled: false }).toggle, "off");
  const restored = tradingCostsStateFromSnapshot({
    enabled: true,
    spread_price: 0.3,
    commission_per_lot_round_turn: 7,
    slippage_price: 0,
    slippage_on: "NONE",
    sources: { spread_price: "USER", commission_per_lot_round_turn: "INSTRUMENT_DEFAULT", slippage_price: "NOT_CONFIGURED" },
  });
  assert.deepEqual(restored, { toggle: "on", spread: "0.3", commission: "", slippage: "", slippageOn: "NONE" });
});

// ------------------------------------------------------------------ date presets

test("date presets are clamped to stored coverage", () => {
  const coverage = { start: "2024-03-10", end: "2026-11-30" };
  assert.deepEqual(resolveDatePreset("MAX", coverage, "2026-12-08"), { start: "2024-03-10", end: "2026-11-30" });
  assert.deepEqual(resolveDatePreset("1M", coverage, "2026-12-08"), { start: "2026-10-30", end: "2026-11-30" });
  assert.deepEqual(resolveDatePreset("YTD", coverage, "2026-12-08"), { start: "2026-01-01", end: "2026-11-30" });
  assert.deepEqual(resolveDatePreset("1Y", { start: "2026-06-01", end: "2026-11-30" }, "2026-12-08"), { start: "2026-06-01", end: "2026-11-30" });
  // Coverage newer than today never pushes the end date into the future.
  assert.equal(resolveDatePreset("3M", { start: "2020-01-01", end: "2030-01-01" }, "2026-12-08").end, "2026-12-08");
});

// ------------------------------------------------------------------ rendering

test("trading costs section shows defaults, price basis and the credits distinction", () => {
  const instrument = gold();
  const html = renderToStaticMarkup(
    <TradingCostsSection instrument={instrument} state={state({ toggle: "on" })} evaluation={evaluateTradingCosts(instrument, state({ toggle: "on" }))} onChange={noop} />,
  );
  assert.ok(html.includes("Instrument default"));
  assert.ok(html.includes("BID"));
  assert.ok(html.includes("separate from the credits"));
});

test("trading costs section shows an undeclared basis as a non-blocking hint", () => {
  const instrument = gold({ historical_price_basis: null });
  const html = renderToStaticMarkup(
    <TradingCostsSection instrument={instrument} state={state({ toggle: "on" })} evaluation={evaluateTradingCosts(instrument, state({ toggle: "on" }))} onChange={noop} />,
  );
  assert.ok(html.includes("Not declared"));
  assert.ok(html.includes("trading-costs-basis-note"));
  assert.ok(!html.includes("trading-costs-error"));
});

test("trading costs section shows the backend rejection and the verified basis", () => {
  const instrument = gold();
  const evaluation = evaluateTradingCosts(
    instrument,
    state({ toggle: "on" }),
    backendCheck({ valid: false, price_basis: "MID", errors: ["Trading costs cannot be applied: candles are MID."] }),
  );
  const html = renderToStaticMarkup(<TradingCostsSection instrument={instrument} state={state({ toggle: "on" })} evaluation={evaluation} onChange={noop} />);
  assert.ok(html.includes("trading-costs-error"));
  assert.ok(html.includes("candles are MID"));
  assert.ok(html.includes("(verified)"));
});

test("trading costs section offers defaults after a verified BID preview and explains UNKNOWN data", () => {
  const instrument = gold();
  const offer = renderToStaticMarkup(
    <TradingCostsSection instrument={instrument} state={state()} evaluation={evaluateTradingCosts(instrument, state(), backendCheck({ enabled: false }))} onChange={noop} />,
  );
  assert.ok(offer.includes("trading-costs-offer"));
  assert.ok(offer.includes("Apply instrument defaults"));

  const unknown = renderToStaticMarkup(
    <TradingCostsSection
      instrument={instrument}
      state={state()}
      evaluation={evaluateTradingCosts(instrument, state(), backendCheck({ enabled: false, price_basis: "UNKNOWN" }))}
      onChange={noop}
    />,
  );
  assert.ok(!unknown.includes("trading-costs-offer"));
  assert.ok(unknown.includes("trading-costs-resolution"));
});

test("cost result panel renders only for runs that used the cost model", () => {
  assert.equal(renderToStaticMarkup(<TradingCostsResult summary={{ total_trades: 3 } as any} />), "");
  const html = renderToStaticMarkup(
    <TradingCostsResult
      summary={{ gross_pnl: 120, total_spread_cost: 10, total_commission_cost: 7, total_slippage_cost: 3, total_costs: 20, avg_cost_per_trade: 5, costs_pct_of_gross_profit: 12.5, cost_model: { enabled: true, price_basis: "BID" } }}
      currency="USD"
    />,
  );
  assert.ok(html.includes("Total trading costs"));
  assert.ok(html.includes("12.50%"));
  assert.ok(html.includes("not credits"));
});

// ------------------------------------------------------------------ BT-QA-02 preview freeze

test("run carries the preview fingerprint only for enabled costs and never mutates the form config", () => {
  const config = { risk: { initial_capital: 10000 }, costs: { enabled: true, spread_price: null } };
  const sent = withPreviewFingerprint(config, "fp-123");
  assert.equal((sent.costs as Record<string, unknown>).preview_fingerprint, "fp-123");
  assert.equal((sent.costs as Record<string, unknown>).spread_price, null, "no resolved value is sent from the browser");
  assert.equal((config.costs as Record<string, unknown>).preview_fingerprint, undefined, "preview signature input unchanged");

  const off = { costs: { enabled: false } };
  assert.equal(withPreviewFingerprint(off, "fp"), off);
  const none = { risk: {} };
  assert.equal(withPreviewFingerprint(none, "fp"), none);
  assert.equal(withPreviewFingerprint(config, null), config);
});

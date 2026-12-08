/**
 * BT-UI-03: cost display in Backtest History and Reports (node:test + react-dom/server).
 * Values are shown exactly as stored; legacy runs must never show fabricated zero costs.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import { CostBreakdownPanel, HistoryCostCell } from "@/components/backtest-history/CostReport";
import {
  COST_NOT_APPLIED_MESSAGE,
  COST_UNAVAILABLE_MESSAGE,
  RUN_COST_CSV_HEADERS,
  TRADE_COST_CSV_HEADERS,
  runCostCsvValues,
  runCostStatus,
  runtimeCostsSnapshot,
  tradeCostCsvValues,
  tradeHasCosts,
} from "@/lib/backtest/costReport";

const appliedSummary = {
  gross_pnl: 520,
  total_spread_cost: 12.5,
  total_commission_cost: 14,
  total_slippage_cost: 3.5,
  total_costs: 30,
  avg_cost_per_trade: 7.5,
  costs_pct_of_gross_profit: 4.2,
  cost_model: {
    enabled: true,
    price_basis: "BID",
    spread_price: 0.25,
    commission_per_lot_round_turn: 7,
    slippage_price: 0.05,
    slippage_on: "ENTRY_AND_STOP",
    sources: { spread_price: "INSTRUMENT", commission_per_lot_round_turn: "USER", slippage_price: "INSTRUMENT" },
    model_version: "forex_cfd_v1",
  },
};

test("legacy runs (no cost metadata) are unavailable, never zero", () => {
  assert.equal(runCostStatus({}), "unavailable");
  assert.equal(runCostStatus(null), "unavailable");
  const csv = runCostCsvValues({});
  assert.equal(csv.length, RUN_COST_CSV_HEADERS.length);
  assert.deepEqual(csv.slice(0, -1), ["", "", "", "", "", "", "", ""]);
  assert.equal(csv[csv.length - 1], "Unavailable");
  assert.ok(!csv.includes(0));
});

test("runs that recorded costs as off are not applied", () => {
  assert.equal(runCostStatus({ cost_model: { enabled: false } }), "not_applied");
  assert.equal(runCostStatus({}, { enabled: false }), "not_applied");
  assert.equal(runCostCsvValues({ cost_model: { enabled: false } }).at(-1), "Not applied");
});

test("applied runs export stored totals and the historical price basis", () => {
  assert.equal(runCostStatus(appliedSummary), "applied");
  const csv = runCostCsvValues(appliedSummary);
  assert.deepEqual(csv, [520, 12.5, 14, 3.5, 30, 7.5, 4.2, "BID", "Applied"]);
});

test("runtime snapshot costs are read from JSON strings and objects", () => {
  assert.equal(runtimeCostsSnapshot(JSON.stringify({ costs: { enabled: true, price_basis: "BID" } }))?.price_basis, "BID");
  assert.equal(runtimeCostsSnapshot({ costs: { enabled: false } })?.enabled, false);
  assert.equal(runtimeCostsSnapshot({}), null);
  assert.equal(runtimeCostsSnapshot("not json"), null);
});

test("trade cost CSV cells are blank for legacy trades and exact for costed trades", () => {
  assert.equal(TRADE_COST_CSV_HEADERS.length, 9);
  assert.equal(tradeHasCosts({}), false);
  assert.deepEqual(tradeCostCsvValues({}), ["", "", "", "", "", "", "", "", ""]);
  const trade = {
    intended_entry_price: 2000,
    fill_entry_price: 2000.3,
    intended_exit_price: 2010,
    fill_exit_price: 2010,
    gross_pnl: 97,
    spread_cost: 2.5,
    commission_cost: 7,
    slippage_cost: 0.5,
    total_cost: 10,
  };
  assert.equal(tradeHasCosts(trade), true);
  assert.deepEqual(tradeCostCsvValues(trade), [2000, 2000.3, 2010, 2010, 97, 2.5, 7, 0.5, 10]);
});

test("history cell shows the unavailable message for legacy completed runs", () => {
  const html = renderToStaticMarkup(<HistoryCostCell summary={{}} currencySymbol="$" completed />);
  assert.ok(html.includes("No breakdown"));
  assert.ok(html.includes(COST_UNAVAILABLE_MESSAGE));
  assert.ok(!html.includes("$0"));
});

test("history cell shows gross and costs for applied runs", () => {
  const html = renderToStaticMarkup(<HistoryCostCell summary={appliedSummary} currencySymbol="$" completed />);
  assert.ok(html.includes("Gross"));
  assert.ok(html.includes("Costs"));
});

test("report panel prints the exact legacy message", () => {
  const html = renderToStaticMarkup(<CostBreakdownPanel summary={{}} currencySymbol="$" netPnl={100} />);
  assert.ok(html.includes(COST_UNAVAILABLE_MESSAGE));
  assert.ok(!html.includes("cost-model-settings"));
});

test("report panel says costs were not applied for cost-free runs", () => {
  const html = renderToStaticMarkup(<CostBreakdownPanel summary={{ cost_model: { enabled: false } }} currencySymbol="$" />);
  assert.ok(html.includes(COST_NOT_APPLIED_MESSAGE));
});

test("report panel shows totals and the historical cost settings for applied runs", () => {
  const html = renderToStaticMarkup(<CostBreakdownPanel summary={appliedSummary} currencySymbol="$" netPnl={490} note="Funded position size." />);
  assert.ok(html.includes("cost-model-settings"));
  assert.ok(html.includes("Gross PnL"));
  assert.ok(html.includes("Net PnL"));
  assert.ok(html.includes("BID"));
  assert.ok(html.includes("Funded position size."));
});

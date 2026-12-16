"use client";

import { useState } from "react";
import { ChevronDown, Copy, Edit3, ListChecks, RefreshCw, Settings2, ShoppingCart, Trash2, Wifi } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { BrokerAccount, CTraderTradingAccount } from "@/types/live-trading";
import { CTRADER_CODES, brokerCodeOf, defaultCtraderOrderSymbol, isCtraderDemoSelected, money } from "./broker-utils";

/**
 * Manage menu of the account overview: Test, Sync Instruments, Reconnect, Edit, Generate Token, Delete,
 * and for cTrader accounts Sync, Select Account and Test Demo Order. Moved from the old Brokers page.
 * These are the existing broker actions; the trade-history Sync button is separate.
 */
export function ManageBrokerMenu({ broker, onChanged, onEdit, onTokenGenerated, onDeleted }: {
  broker: BrokerAccount;
  onChanged: () => void | Promise<void>;
  onEdit: (broker: BrokerAccount) => void;
  onTokenGenerated: (broker: BrokerAccount, token: string) => void;
  onDeleted: () => void;
}) {
  const { showToast } = useToast();
  const code = brokerCodeOf(broker);
  const isMt5 = code === "MT5";
  const isCtrader = CTRADER_CODES.has(code);
  const ctraderSelected = isCtrader ? ((broker.metadata_json as any)?.ctrader_selected_account || null) : null;
  const [busy, setBusy] = useState<string | null>(null);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteWarning, setDeleteWarning] = useState<string | null>(null);
  const [deleteForce, setDeleteForce] = useState(false);
  const [ctraderSelectTarget, setCtraderSelectTarget] = useState<{ broker: BrokerAccount; accounts: CTraderTradingAccount[] } | null>(null);
  const [ctraderOrderOpen, setCtraderOrderOpen] = useState(false);
  const [ctraderOrderForm, setCtraderOrderForm] = useState({ symbol: "EURUSD", side: "BUY" as "BUY" | "SELL", volume: "1000", stop_loss: "", take_profit: "" });
  const [placingCtraderOrder, setPlacingCtraderOrder] = useState(false);
  const [ctraderOrderResult, setCtraderOrderResult] = useState<Record<string, unknown> | null>(null);

  const testConnection = async () => {
    try {
      setBusy("test");
      const result = await liveTradingApi.testBrokerConnection(broker.id);
      showToast(result.connection.message || (result.connection.connected ? "Broker connected" : "Broker connection failed"), result.connection.connected ? "success" : "error");
      await onChanged();
    } catch (error: any) {
      showToast(error.message || "Connection test failed", "error");
    } finally {
      setBusy(null);
    }
  };

  const syncTradeLocker = async () => {
    try {
      setBusy("instruments");
      const result = await liveTradingApi.syncTradeLockerAccount(broker.id);
      showToast(`TradeLocker synced: ${result.symbols_count} symbols`, "success"); await onChanged();
    } catch (error: any) {showToast(error.message || "TradeLocker sync failed", "error");}
    finally {setBusy(null);}
  };

  const syncBroker = async (target: BrokerAccount = broker) => {
    try {
      setBusy("sync");
      const result = await liveTradingApi.syncBrokerAccount(target.id);
      if (result.requires_account_selection && result.accounts?.length) {
        setCtraderSelectTarget({ broker: result.broker_account || target, accounts: result.accounts });
        showToast("Select your cTrader trading account to finish sync.", "success");
      } else {
        const synced = result.symbols_synced !== undefined ? ` Symbols synced: ${result.symbols_synced}.` : "";
        showToast(`Broker sync completed.${synced}`, "success");
      }
      await onChanged();
    } catch (error: any) {
      showToast(error.message || "Broker sync failed", "error");
    } finally {
      setBusy(null);
    }
  };

  const openCtraderAccountSelector = async () => {
    try {
      setBusy("select");
      const result = await liveTradingApi.getCtraderAccounts(broker.id);
      setCtraderSelectTarget({ broker: result.broker_account || broker, accounts: result.accounts || [] });
    } catch (error: any) {
      showToast(error.message || "Failed to load cTrader accounts", "error");
    } finally {
      setBusy(null);
    }
  };

  const selectCtraderAccount = async (account: CTraderTradingAccount) => {
    if (!ctraderSelectTarget) return;
    const accountId = String(account.ctrader_account_id || account.account_number || "");
    if (!accountId) {
      showToast("Account selection required", "error");
      return;
    }
    try {
      setBusy("select");
      await liveTradingApi.selectCtraderAccount(ctraderSelectTarget.broker.id, accountId);
      const target = ctraderSelectTarget.broker;
      setCtraderSelectTarget(null);
      showToast("cTrader trading account selected", "success");
      await syncBroker(target);
    } catch (error: any) {
      showToast(error.message || "Failed to select cTrader account", "error");
    } finally {
      setBusy(null);
    }
  };

  const openCtraderDemoOrder = () => {
    if (!ctraderSelected) {
      showToast("Select and sync a cTrader demo account before placing a test order.", "error");
      return;
    }
    if (!isCtraderDemoSelected(ctraderSelected, broker)) {
      showToast("cTrader live order execution is disabled in this phase.", "error");
      return;
    }
    setCtraderOrderResult(null);
    setCtraderOrderForm({ symbol: defaultCtraderOrderSymbol(broker), side: "BUY", volume: "1000", stop_loss: "", take_profit: "" });
    setCtraderOrderOpen(true);
  };

  const submitCtraderDemoOrder = async () => {
    try {
      setPlacingCtraderOrder(true);
      const result = await liveTradingApi.placeCtraderTestOrder(broker.id, {
        symbol: ctraderOrderForm.symbol,
        side: ctraderOrderForm.side,
        volume: ctraderOrderForm.volume,
        stop_loss: ctraderOrderForm.stop_loss || null,
        take_profit: ctraderOrderForm.take_profit || null,
        comment: "AlgoAgentX cTrader DEMO test order",
      });
      setCtraderOrderResult(result as unknown as Record<string, unknown>);
      showToast(result.message || "cTrader demo order placed", "success");
      await onChanged();
    } catch (error: any) {
      showToast(error.message || "cTrader demo order failed", "error");
    } finally {
      setPlacingCtraderOrder(false);
    }
  };

  const generateAgentToken = async () => {
    try {
      setBusy("token");
      const result = await liveTradingApi.generateMt5AgentToken(broker.id, "DEMO");
      showToast("MT5 Agent token generated. Copy it now; it is shown only once.", "success");
      onTokenGenerated(broker, result.agent_token);
      await onChanged();
    } catch (error: any) {
      showToast(error.message || "Failed to generate MT5 Agent token", "error");
    } finally {
      setBusy(null);
    }
  };

  const confirmDelete = async () => {
    try {
      await liveTradingApi.deleteBrokerAccount(broker.id, deleteForce);
      showToast("Broker account deleted", "success");
      setDeleteOpen(false);
      onDeleted();
    } catch (error: any) {
      const detail = error?.response?.data?.detail;
      if (error?.response?.status === 409) {
        setDeleteWarning(typeof detail === "string" ? detail : detail?.message || error.message || "This broker is used by active deployments.");
        setDeleteForce(true);
      } else {
        showToast(error.message || "Failed to delete broker account", "error");
      }
    }
  };

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button variant="outline" className="gap-2 border-white/15 bg-white/5 text-white hover:bg-white/10" disabled={busy !== null}>
            <Settings2 className="h-4 w-4" /> {busy ? "Working..." : "Manage"} <ChevronDown className="h-4 w-4" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-56">
          <DropdownMenuLabel>Connection</DropdownMenuLabel>
          <DropdownMenuItem onSelect={() => void testConnection()}><Wifi className="mr-2 h-4 w-4" /> Test connection</DropdownMenuItem>
          {code === "TRADELOCKER" && <DropdownMenuItem onSelect={() => void syncTradeLocker()}><ListChecks className="mr-2 h-4 w-4" /> Sync instruments</DropdownMenuItem>}
          {isCtrader && <DropdownMenuItem onSelect={() => void syncBroker()}><RefreshCw className="mr-2 h-4 w-4" /> Sync cTrader account</DropdownMenuItem>}
          {isCtrader && <DropdownMenuItem onSelect={() => void openCtraderAccountSelector()}><ListChecks className="mr-2 h-4 w-4" /> Select account</DropdownMenuItem>}
          {isCtrader && (isCtraderDemoSelected(ctraderSelected, broker)
            ? <DropdownMenuItem onSelect={() => openCtraderDemoOrder()}><ShoppingCart className="mr-2 h-4 w-4" /> Test demo order</DropdownMenuItem>
            : <DropdownMenuItem disabled><ShoppingCart className="mr-2 h-4 w-4" /> Live orders disabled</DropdownMenuItem>)}
          <DropdownMenuItem onSelect={() => onEdit(broker)}><RefreshCw className="mr-2 h-4 w-4" /> Reconnect</DropdownMenuItem>
          <DropdownMenuItem onSelect={() => onEdit(broker)}><Edit3 className="mr-2 h-4 w-4" /> Edit</DropdownMenuItem>
          {isMt5 && <DropdownMenuItem onSelect={() => void generateAgentToken()}><Copy className="mr-2 h-4 w-4" /> Generate agent token</DropdownMenuItem>}
          <DropdownMenuSeparator />
          <DropdownMenuItem className="text-rose-200 focus:text-rose-100" onSelect={() => { setDeleteWarning(null); setDeleteForce(false); setDeleteOpen(true); }}><Trash2 className="mr-2 h-4 w-4" /> Delete</DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>

      <Dialog open={deleteOpen} onOpenChange={setDeleteOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="text-white">Delete broker account?</DialogTitle>
            <DialogDescription>{broker.account_label} will be removed. Stored credentials will be cleared and never exposed. Its saved trade history is removed too.</DialogDescription>
          </DialogHeader>
          {deleteWarning && <div className="rounded-xl border border-yellow-400/30 bg-yellow-500/10 p-3 text-sm text-yellow-100">{deleteWarning}<div className="mt-2 font-semibold">Click Confirm Force Delete only after stopping or moving related deployments.</div></div>}
          <div className="flex flex-wrap justify-end gap-2"><Button onClick={() => setDeleteOpen(false)} className="bg-white/10 text-white hover:bg-white/15">Cancel</Button><Button onClick={confirmDelete} className="bg-red-500/20 text-red-100 hover:bg-red-500/30"><Trash2 className="mr-2 h-4 w-4" />{deleteForce ? "Confirm Force Delete" : "Delete"}</Button></div>
        </DialogContent>
      </Dialog>

      <Dialog open={ctraderSelectTarget !== null} onOpenChange={(open) => { if (!open) setCtraderSelectTarget(null); }}>
        <DialogContent className="max-w-3xl">
          <DialogHeader>
            <DialogTitle className="text-white">Select cTrader Trading Account</DialogTitle>
            <DialogDescription>Choose which linked cTrader account AlgoAgentX should use for balance, symbols, and future trading setup.</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            {ctraderSelectTarget?.accounts.length === 0 && <div className="rounded-xl border border-yellow-400/30 bg-yellow-500/10 p-4 text-sm text-yellow-100">No cTrader account found. Reconnect cTrader and make sure account permission is approved.</div>}
            {ctraderSelectTarget?.accounts.map((account, index) => (
              <button key={`${account.ctrader_account_id || account.account_number || index}`} type="button" onClick={() => selectCtraderAccount(account)} className="w-full rounded-xl border border-white/10 bg-white/5 p-4 text-left hover:bg-white/10">
                <div className="flex flex-col justify-between gap-2 md:flex-row md:items-center"><div><div className="font-semibold text-white">{account.account_number || account.ctrader_account_id || `Account ${index + 1}`}</div><div className="text-sm text-purple-200">{account.broker_name || "cTrader"} • {account.account_type || "DEMO/LIVE"}</div></div><Badge className="bg-emerald-500/20 text-emerald-100">Select</Badge></div>
                <div className="mt-3 grid grid-cols-1 gap-2 text-sm text-purple-100 md:grid-cols-4"><span>Balance: {money(account.balance)}</span><span>Equity: {money(account.equity)}</span><span>Free margin: {money(account.free_margin)}</span><span>Currency: {account.currency || "—"}</span></div>
              </button>
            ))}
          </div>
        </DialogContent>
      </Dialog>

      <Dialog open={ctraderOrderOpen} onOpenChange={setCtraderOrderOpen}>
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle className="text-white">cTrader Test Demo Order</DialogTitle>
            <DialogDescription>This will place a demo market order on the selected cTrader demo account. Live cTrader orders remain blocked.</DialogDescription>
          </DialogHeader>
          <div className="rounded-xl border border-yellow-400/30 bg-yellow-500/10 p-3 text-sm text-yellow-100">Confirm the symbol and volume. Use the smallest safe demo volume supported by your cTrader symbol metadata.</div>
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <label className="text-sm text-purple-100">Symbol<input value={ctraderOrderForm.symbol} onChange={(e) => setCtraderOrderForm({ ...ctraderOrderForm, symbol: e.target.value.toUpperCase() })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" /></label>
            <label className="text-sm text-purple-100">Side<select value={ctraderOrderForm.side} onChange={(e) => setCtraderOrderForm({ ...ctraderOrderForm, side: e.target.value as "BUY" | "SELL" })} className="mt-1 w-full rounded-xl border border-white/10 bg-navy-800 px-3 py-2 text-white outline-none"><option value="BUY">BUY</option><option value="SELL">SELL</option></select></label>
            <label className="text-sm text-purple-100">Volume<input value={ctraderOrderForm.volume} onChange={(e) => setCtraderOrderForm({ ...ctraderOrderForm, volume: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" /></label>
            <label className="text-sm text-purple-100">Stop Loss Optional<input value={ctraderOrderForm.stop_loss} onChange={(e) => setCtraderOrderForm({ ...ctraderOrderForm, stop_loss: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" /></label>
            <label className="text-sm text-purple-100">Take Profit Optional<input value={ctraderOrderForm.take_profit} onChange={(e) => setCtraderOrderForm({ ...ctraderOrderForm, take_profit: e.target.value })} className="mt-1 w-full rounded-xl border border-white/10 bg-white/10 px-3 py-2 text-white outline-none" /></label>
          </div>
          {ctraderOrderResult && <div className="rounded-xl border border-green-400/30 bg-green-500/10 p-4 text-sm text-green-100"><div className="font-semibold text-white">Order Result</div><div className="mt-2 grid grid-cols-1 gap-2 md:grid-cols-2"><span>Order ID: {String(ctraderOrderResult.order_id || "—")}</span><span>Status: {String(ctraderOrderResult.status || "—")}</span><span>Symbol: {String(ctraderOrderResult.symbol || "—")}</span><span>Side / Volume: {String(ctraderOrderResult.side || "—")} {String(ctraderOrderResult.volume || "")}</span></div></div>}
          <div className="flex flex-wrap justify-end gap-2"><Button onClick={() => setCtraderOrderOpen(false)} className="bg-white/10 text-white hover:bg-white/15">Cancel</Button><Button onClick={submitCtraderDemoOrder} disabled={placingCtraderOrder} className="bg-brand-purple text-white hover:bg-brand-violet">{placingCtraderOrder ? "Placing..." : "Confirm Demo Market Order"}</Button></div>
        </DialogContent>
      </Dialog>
    </>
  );
}

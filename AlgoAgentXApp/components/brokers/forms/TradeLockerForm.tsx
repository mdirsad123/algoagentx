"use client";

import { FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/shared/toast";
import { liveTradingApi } from "@/lib/api/live-trading";
import type { BrokerAccount } from "@/types/live-trading";

/** TradeLocker connect/edit form (moved unchanged from the old Brokers page). */
export function TradeLockerForm({ editing, onSaved }: { editing: BrokerAccount | null; onSaved: () => void | Promise<void> }) {
  const { showToast } = useToast();
  const meta = (editing?.metadata_json || {}) as any;
  const [saving, setSaving] = useState(false);
  const [tlForm, setTlForm] = useState({account_label: editing?.account_label || "TradeLocker", email: editing?.login_id || "", password: "", server: editing?.server_name || "", environment: meta.tradelocker_environment || "demo", account_id: String(meta.tradelocker_account_id || ""), acc_num: String(meta.tradelocker_acc_num ?? "0")});
  const [tlAccounts, setTlAccounts] = useState<{id: string; accNum: number; name: string}[]>([]);
  const [tlDiscovering, setTlDiscovering] = useState(false);

  const discoverTradeLocker = async () => {
    if (!tlForm.email || !tlForm.server || (!tlForm.password && !editing)) { showToast('Enter email, password and server first', 'error'); return; }
    setTlDiscovering(true);
    try {
      const result = editing && !tlForm.password
        ? await liveTradingApi.listTradeLockerAccounts(editing.id)
        : await liveTradingApi.discoverTradeLockerAccounts({email: tlForm.email, password: tlForm.password, server: tlForm.server, environment: tlForm.environment});
      setTlAccounts(result.accounts);
      if (result.accounts.length === 1) {
        setTlForm(prev => ({...prev, account_id: result.accounts[0].id, acc_num: String(result.accounts[0].accNum)}));
      }
      showToast(`Found ${result.accounts.length} TradeLocker account(s). Select the one you want.`, 'success');
    } catch (error: any) { showToast(error.message || 'Could not fetch TradeLocker accounts', 'error'); }
    finally { setTlDiscovering(false); }
  };

  const submitTradeLocker = async (event: FormEvent) => {
    event.preventDefault();
    if (!tlForm.account_id || !tlAccounts.some(a => a.id === tlForm.account_id && String(a.accNum) === tlForm.acc_num)) { showToast("Fetch accounts and select a verified account before saving", "error"); return; }
    if (!editing && !tlForm.password.trim()) { showToast("TradeLocker password required", "error"); return; }
    try {
      setSaving(true);
      const payload = {broker_code: "TRADELOCKER", broker_name: "TRADELOCKER", account_label: tlForm.account_label, auth_type: "EMAIL_PASSWORD", mode: "DEMO" as const,
        server_name: tlForm.server, login_id: tlForm.email,
        ...(tlForm.password ? {encrypted_password: tlForm.password} : {}),
        metadata_json: {provider: "TRADELOCKER", tradelocker_environment: tlForm.environment, tradelocker_account_id: tlForm.account_id, tradelocker_acc_num: Number(tlForm.acc_num)} };
      if (editing) await liveTradingApi.updateBrokerAccount(editing.id, payload); else await liveTradingApi.createBrokerAccount(payload);
      showToast("TradeLocker account saved. Run Test and Sync to load balance, equity and symbols.", "success");
      await onSaved();
    } catch (error: any) {showToast(error.message || "TradeLocker save failed", "error");}
    finally {setSaving(false);}
  };

  return (
    <form onSubmit={submitTradeLocker} className="space-y-4">
      <p className="text-sm text-purple-200">Enter email, password and server, click Fetch Accounts, then select a trading account. Orders remain disabled until separately validated. Store credentials only on a trusted HTTPS deployment.</p>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <label className="text-sm text-purple-100">Label<input required value={tlForm.account_label} onChange={e => setTlForm({...tlForm, account_label:e.target.value})} className="mt-1 w-full rounded-xl bg-white/10 p-3" /></label>
        <label className="text-sm text-purple-100">Environment<select value={tlForm.environment} onChange={e => setTlForm({...tlForm, environment:e.target.value})} className="mt-1 w-full rounded-xl bg-navy-800 p-3"><option value="demo">Demo</option><option value="live">Live account (orders gated)</option></select></label>
        <label className="text-sm text-purple-100">Email<input required type="email" autoComplete="username" value={tlForm.email} onChange={e => setTlForm({...tlForm, email:e.target.value})} className="mt-1 w-full rounded-xl bg-white/10 p-3" /></label>
        <label className="text-sm text-purple-100">Password<input type="password" autoComplete="new-password" required={!editing} value={tlForm.password} onChange={e => setTlForm({...tlForm, password:e.target.value})} placeholder={editing ? "Leave blank to retain password" : "TradeLocker password"} className="mt-1 w-full rounded-xl bg-white/10 p-3" /></label>
        <label className="text-sm text-purple-100">Server<input required value={tlForm.server} onChange={e => setTlForm({...tlForm, server:e.target.value})} className="mt-1 w-full rounded-xl bg-white/10 p-3" /></label>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <Button type="button" disabled={tlDiscovering} onClick={() => void discoverTradeLocker()} className="bg-white/15 text-white">{tlDiscovering ? 'Fetching accounts...' : 'Fetch Accounts'}</Button>
        {tlAccounts.length > 0 && <label className="flex-1 text-sm text-purple-100">Select TradeLocker Account
          <select required value={tlForm.account_id ? `${tlForm.account_id}:${tlForm.acc_num}` : ''} onChange={e => { const found = tlAccounts.find(a => `${a.id}:${a.accNum}` === e.target.value); if (found) setTlForm(prev => ({...prev, account_id: found.id, acc_num: String(found.accNum)})); }} className="mt-1 w-full rounded-xl bg-navy-800 p-3">
            <option value="">Choose an account</option>
            {tlAccounts.map(a => <option key={`${a.id}:${a.accNum}`} value={`${a.id}:${a.accNum}`}>{a.id} · accNum {a.accNum} · {a.name}</option>)}
          </select>
        </label>}
      </div>

      <Button type="submit" disabled={saving} className="bg-brand-purple text-white">{saving ? "Saving..." : "Save TradeLocker Account"}</Button>
    </form>
  );
}

"use client"

import { Fragment, useEffect, useState } from "react"
import { adminApi, User } from "@/lib/api/admin"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { RefreshCw, Trash2, UserPlus, Pencil, Coins, ShieldCheck, ChevronDown, ChevronRight } from "lucide-react"
import { toast } from "sonner"
import { formatDateIST } from "@/lib/timezone";
import FeatureAccessDialog from "./FeatureAccessDialog"
import CustomerDetails from "./CustomerDetails"

const emptyForm = { email: "", password: "", fullname: "", mobile: "", role: "user", is_active: true }

export default function AdminUsersPage() {
  const [expandedId, setExpandedId] = useState<string | null>(null)
  const [users, setUsers] = useState<User[]>([])
  const [total, setTotal] = useState(0)
  const [skip, setSkip] = useState(0)
  const [search, setSearch] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [modalOpen, setModalOpen] = useState(false)
  const [creditModalOpen, setCreditModalOpen] = useState(false)
  const [editing, setEditing] = useState<User | null>(null)
  const [creditUser, setCreditUser] = useState<User | null>(null)
  const [creditMode, setCreditMode] = useState<"add" | "deduct">("add")
  const [creditAmount, setCreditAmount] = useState(100)
  const [creditReason, setCreditReason] = useState("")
  const [form, setForm] = useState<any>(emptyForm)
  const [featureUser, setFeatureUser] = useState<User | null>(null)

  const fetchUsers = async (nextSkip = skip) => {
    setLoading(true)
    try {
      setError(null)
      const data = await adminApi.getUsers(nextSkip, 20, search)
      setUsers(data.items || [])
      setTotal(data.total || 0)
      setSkip(nextSkip)
    } catch (e: any) {
      const msg = e?.response?.data?.detail || "Failed to load users"
      setError(msg)
      toast.error(msg)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { fetchUsers(0) }, [])

  const submit = async () => {
    try {
      if (editing) {
        await adminApi.updateUser(editing.id, { email: form.email, fullname: form.fullname, mobile: form.mobile, role: form.role })
        toast.success("User updated")
      } else {
        await adminApi.createUser(form)
        toast.success("User created")
      }
      setModalOpen(false)
      setEditing(null)
      setForm(emptyForm)
      fetchUsers(skip)
    } catch (e: any) {
      toast.error(e?.response?.data?.detail || "Action failed")
    }
  }

  const adjustCredits = async () => {
    if (!creditUser) return
    try {
      if (creditMode === "add") await adminApi.addCredits(creditUser.id, creditAmount, creditReason || "Admin credit add")
      else await adminApi.deductCredits(creditUser.id, creditAmount, creditReason || "Admin credit deduct")
      toast.success("Credits updated")
      setCreditModalOpen(false)
      setCreditUser(null)
      setCreditReason("")
      setCreditAmount(100)
      fetchUsers(skip)
    } catch (e: any) {
      toast.error(e?.response?.data?.detail || "Unable to update credits")
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-3xl font-semibold text-white">Users</h1>
          <p className="text-sm text-purple-200">Full admin control for user lifecycle, plans and credits.</p>
        </div>
        <div className="flex gap-2">
          <Button onClick={() => fetchUsers(skip)} variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10"><RefreshCw className="mr-2 h-4 w-4" />Refresh</Button>
          <Button onClick={() => { setEditing(null); setForm(emptyForm); setModalOpen(true) }} className="bg-gradient-to-r from-brand-purple to-brand-violet text-white"><UserPlus className="mr-2 h-4 w-4" />Add User</Button>
        </div>
      </div>

      <div className="rounded-3xl border border-white/10 bg-white/5 p-5 backdrop-blur-xl shadow-xl">
        <div className="admin-filter-bar mb-4 flex gap-3">
          <Input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search by email or name" className="max-w-sm border-white/10 bg-white/5 text-white placeholder:text-purple-200/70" />
          <Button onClick={() => fetchUsers(0)} variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10">Search</Button>
        </div>

        {error && <div className="mb-4 rounded-2xl border border-rose-400/20 bg-rose-500/10 p-4 text-rose-200">{error}</div>}

        <div className="admin-table-scroll overflow-auto">
          <table className="admin-data-table w-full min-w-[1200px] text-sm text-white">
            <thead>
              <tr className="border-b border-white/10 text-left text-purple-200">
                <th className="px-3 py-3">User</th>
                <th className="px-3 py-3">Role</th>
                <th className="px-3 py-3">Plan</th>
                <th className="px-3 py-3">Credits</th>
                <th className="px-3 py-3">Status</th>
                <th className="px-3 py-3">Features</th>
                <th className="px-3 py-3">Mobile</th>
                <th className="px-3 py-3">Joined</th>
                <th className="admin-actions-cell px-3 py-3">Actions</th>
              </tr>
            </thead>
            <tbody>
              {loading ? <tr><td className="px-3 py-8 text-purple-200" colSpan={9}>Loading users...</td></tr> : users.length === 0 ? <tr><td className="px-3 py-8 text-center text-purple-200" colSpan={9}>No data found</td></tr> : users.map((user) => (
                <Fragment key={user.id}>
                <tr className="border-b border-white/5">
                  <td className="px-3 py-3">
                    <button type="button" aria-expanded={expandedId === user.id} onClick={() => setExpandedId(expandedId === user.id ? null : user.id)} className="flex items-start gap-1 text-left" title="Show customer details">
                      {expandedId === user.id ? <ChevronDown className="mt-0.5 h-4 w-4 shrink-0" /> : <ChevronRight className="mt-0.5 h-4 w-4 shrink-0" />}
                      <span><span className="block">{user.fullname || '—'}</span><span className="block text-xs text-purple-200">{user.email}</span></span>
                    </button>
                  </td>
                  <td className="px-3 py-3">
                    <select value={user.role} onChange={async (e) => { try { await adminApi.updateUserRole(user.id, e.target.value); toast.success("Role updated"); fetchUsers(skip) } catch (err: any) { toast.error(err?.response?.data?.detail || "Unable to update role") } }} className="rounded-xl border border-white/10 bg-slate-950/60 px-3 py-2 text-white">
                      <option value="user">user</option>
                      <option value="admin">admin</option>
                    </select>
                  </td>
                  <td className="px-3 py-3">
                    <div className="rounded-full bg-purple-500/20 px-3 py-1 text-xs text-purple-200 uppercase inline-flex">{user.plan || 'free'}</div>
                    <div className="text-xs text-purple-200 mt-1">{user.billing_period || 'NONE'} • {user.subscription_status || 'NONE'}</div>
                  </td>
                  <td className="px-3 py-3">{user.credits ?? 0}</td>
                  <td className="px-3 py-3">
                    <button className={`rounded-full px-3 py-1 text-xs ${user.is_active ? 'bg-emerald-500/15 text-emerald-300' : 'bg-rose-500/15 text-rose-300'}`} onClick={async () => { try { await adminApi.updateUserStatus(user.id, !user.is_active); toast.success("Status updated"); fetchUsers(skip) } catch (err: any) { toast.error(err?.response?.data?.detail || "Unable to update status") } }}>{user.is_active ? 'Active' : 'Inactive'}</button>
                  </td>
                  <td className="px-3 py-3">
                    <div className="flex flex-wrap gap-1">
                      {([["brokers", "Brokers"], ["live_trading", "Live"], ["alerts", "Alerts"]] as const).filter(([key]) => user.feature_access?.[key]).map(([key, label]) => (
                        <span key={key} className="rounded-full bg-emerald-500/15 px-2 py-0.5 text-xs text-emerald-300">{label}</span>
                      ))}
                      {([["brokers", "Brokers"], ["live_trading", "Live"], ["alerts", "Alerts"]] as const).filter(([key]) => user.feature_access_overrides?.[key] === false).map(([key, label]) => (
                        <span key={`blocked-${key}`} title="Individually blocked" className="rounded-full bg-rose-500/15 px-2 py-0.5 text-xs text-rose-300">{label} blocked</span>
                      ))}
                      {!user.feature_access || !Object.values(user.feature_access).some(Boolean) ? <span className="text-xs text-purple-200/70">None</span> : null}
                    </div>
                  </td>
                  <td className="px-3 py-3">{user.mobile || '—'}</td>
                  <td className="px-3 py-3">{formatDateIST(user.created_at)}</td>
                  <td className="admin-actions-cell px-3 py-3">
                    <div className="admin-actions-row">
                      <Button variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10" onClick={() => { setEditing(user); setForm({ ...emptyForm, ...user }); setModalOpen(true) }}><Pencil className="mr-2 h-4 w-4" />Edit</Button>
                      <Button variant="outline" className="border-cyan-400/20 bg-cyan-500/10 text-cyan-200 hover:bg-cyan-500/20" onClick={() => { setCreditUser(user); setCreditMode("add"); setCreditReason(""); setCreditModalOpen(true) }}><Coins className="mr-2 h-4 w-4" />Credits</Button>
                      <Button variant="outline" className="border-emerald-400/20 bg-emerald-500/10 text-emerald-200 hover:bg-emerald-500/20" onClick={() => setFeatureUser(user)}><ShieldCheck className="mr-2 h-4 w-4" />Feature Access</Button>
                      <Button variant="outline" className="border-rose-400/20 bg-rose-500/10 text-rose-200 hover:bg-rose-500/20" onClick={async () => { if (!window.confirm(`Delete ${user.email}?`)) return; try { await adminApi.deleteUser(user.id); toast.success("User deleted"); fetchUsers(skip) } catch (err: any) { toast.error(err?.response?.data?.detail || "Unable to delete user") } }}><Trash2 className="mr-2 h-4 w-4" />Delete</Button>
                    </div>
                  </td>
                </tr>
                {expandedId === user.id && (
                  <tr className="border-b border-white/5 bg-white/[0.02]">
                    <td colSpan={9} className="px-3 py-3"><CustomerDetails userId={user.id} /></td>
                  </tr>
                )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>

        <div className="mt-4 flex items-center justify-between text-sm text-purple-200">
          <div>Showing {users.length} of {total}</div>
          <div className="flex gap-2">
            <Button disabled={skip === 0} onClick={() => fetchUsers(Math.max(0, skip - 20))} variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10">Previous</Button>
            <Button disabled={skip + 20 >= total} onClick={() => fetchUsers(skip + 20)} variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10">Next</Button>
          </div>
        </div>
      </div>

      <Dialog open={modalOpen} onOpenChange={setModalOpen}>
        <DialogContent className="max-h-[90vh] overflow-y-auto border-purple-400/20 bg-gradient-to-br from-navy-900 to-navy-950 p-6 text-white shadow-2xl">
          <DialogHeader><DialogTitle>{editing ? 'Edit user' : 'Create user'}</DialogTitle></DialogHeader>
          <div className="space-y-3">
            <Input placeholder="Email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} className="border-white/20 bg-white/10 text-white placeholder:text-purple-200/70" />
            {!editing && <Input placeholder="Password" type="password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} className="border-white/20 bg-white/10 text-white placeholder:text-purple-200/70" />}
            <Input placeholder="Full name" value={form.fullname || ''} onChange={(e) => setForm({ ...form, fullname: e.target.value })} className="border-white/20 bg-white/10 text-white placeholder:text-purple-200/70" />
            <Input placeholder="Mobile" value={form.mobile || ''} onChange={(e) => setForm({ ...form, mobile: e.target.value })} className="border-white/20 bg-white/10 text-white placeholder:text-purple-200/70" />
            <select value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value })} className="w-full rounded-xl border border-white/20 bg-white/10 px-3 py-2 text-white"><option value="user">user</option><option value="admin">admin</option></select>
          </div>
          <DialogFooter>
            <Button variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10" onClick={() => setModalOpen(false)}>Cancel</Button>
            <Button onClick={submit} className="bg-gradient-to-r from-brand-purple to-brand-violet text-white">{editing ? 'Save changes' : 'Create user'}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <FeatureAccessDialog
        user={featureUser}
        open={!!featureUser}
        onOpenChange={(open) => { if (!open) setFeatureUser(null) }}
        onSaved={(userId, data) => setUsers((prev) => prev.map((u) => (u.id === userId ? { ...u, feature_access: data.effective, feature_access_overrides: data.overrides } : u)))}
      />

      <Dialog open={creditModalOpen} onOpenChange={setCreditModalOpen}>
        <DialogContent className="max-h-[90vh] overflow-y-auto border-purple-400/20 bg-gradient-to-br from-navy-900 to-navy-950 p-6 text-white shadow-2xl">
          <DialogHeader><DialogTitle>Adjust credits {creditUser ? `for ${creditUser.email}` : ''}</DialogTitle></DialogHeader>
          <div className="space-y-3">
            <select value={creditMode} onChange={(e) => setCreditMode(e.target.value as any)} className="w-full rounded-xl border border-white/20 bg-white/10 px-3 py-2 text-white"><option value="add">Add credits</option><option value="deduct">Deduct credits</option></select>
            <Input type="number" value={creditAmount} onChange={(e) => setCreditAmount(Number(e.target.value))} className="border-white/20 bg-white/10 text-white" />
            <Input placeholder="Reason" value={creditReason} onChange={(e) => setCreditReason(e.target.value)} className="border-white/20 bg-white/10 text-white placeholder:text-purple-200/70" />
          </div>
          <DialogFooter>
            <Button variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10" onClick={() => setCreditModalOpen(false)}>Cancel</Button>
            <Button onClick={adjustCredits} className="bg-gradient-to-r from-brand-purple to-brand-violet text-white">Save</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}

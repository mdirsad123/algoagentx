"use client"

import { useEffect, useState } from "react"
import { Clock, Loader2 } from "lucide-react"
import { toast } from "sonner"
import {
  adminApi,
  type EffectiveFeatureState,
  type FeatureKey,
  type FeatureOverrideAction,
  type GlobalAccessMode,
  type User,
  type UserFeatureAccess,
} from "@/lib/api/admin"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { formatDateTimeIST } from "@/lib/timezone"

const MODE_LABEL: Record<GlobalAccessMode, string> = {
  disabled: "Disabled for everyone",
  selected: "Selected users only",
  everyone: "Enabled for everyone",
}

const STATE_STYLE: Record<EffectiveFeatureState["state"], { label: string; cls: string }> = {
  available: { label: "Has access", cls: "border-emerald-400/30 bg-emerald-500/15 text-emerald-100" },
  upgrade_required: { label: "Plan does not include it", cls: "border-amber-400/30 bg-amber-500/15 text-amber-100" },
  access_restricted: { label: "No access (admin)", cls: "border-rose-400/30 bg-rose-500/15 text-rose-100" },
  unavailable: { label: "Disabled platform-wide", cls: "border-white/15 bg-white/10 text-purple-100" },
}

const ACTION_LABEL: Record<FeatureOverrideAction, string> = {
  grant: "Grant",
  block: "Revoke / block",
  clear: "Clear (follow global default)",
}

function errorText(e: any, fallback: string) {
  const detail = e?.response?.data?.detail
  if (typeof detail === "string") return detail
  if (Array.isArray(detail)) return detail.map((d: any) => d?.msg).filter(Boolean).join("; ") || fallback
  return detail?.message || fallback
}

function overrideText(data: UserFeatureAccess, key: FeatureKey): string {
  const detail = data.override_details?.[key]
  if (!detail) return "No individual setting"
  const what = detail.enabled ? "Granted" : "Blocked"
  if (!detail.active) return `${what} (expired ${formatDateTimeIST(detail.expires_at || undefined)})`
  return detail.expires_at ? `${what} until ${formatDateTimeIST(detail.expires_at)}` : `${what} (permanent)`
}

function historyText(h: UserFeatureAccess["history"][number]): string {
  const action = h.action || (h.new_enabled ? "grant" : "block")
  const verb = action === "grant" ? "granted" : action === "block" ? "revoked / blocked" : "cleared"
  return verb + (h.expires_at ? ` until ${formatDateTimeIST(h.expires_at)}` : "")
}

interface Draft {
  feature: FeatureKey
  action: FeatureOverrideAction
  expiresAt: string
  reason: string
}

/**
 * Per-user feature permissions (AC-1). The backend decides access from, in order: server kill
 * switches, the global mode, this user's override, and the user's plan. An override here only
 * affects the admin layer: it never bypasses a global disable or the subscription plan.
 */
export default function FeatureAccessDialog({
  user,
  open,
  onOpenChange,
  onSaved,
}: {
  user: User | null
  open: boolean
  onOpenChange: (open: boolean) => void
  onSaved: (userId: string, data: UserFeatureAccess) => void
}) {
  const [data, setData] = useState<UserFeatureAccess | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)

  useEffect(() => {
    if (!open || !user) return
    let cancelled = false
    setLoading(true)
    setLoadError(null)
    setData(null)
    setDraft(null)
    adminApi
      .getUserFeatureAccess(user.id)
      .then((res) => !cancelled && setData(res))
      .catch((e) => !cancelled && setLoadError(errorText(e, "Unable to load feature access")))
      .finally(() => !cancelled && setLoading(false))
    return () => {
      cancelled = true
    }
  }, [open, user])

  const reasonOk = (draft?.reason.trim().length || 0) >= 3

  const apply = async () => {
    if (!user || !draft || !reasonOk) return
    setSaving(true)
    try {
      const res = await adminApi.changeUserFeatureOverride(user.id, {
        feature: draft.feature,
        action: draft.action,
        reason: draft.reason.trim(),
        expires_at: draft.action !== "clear" && draft.expiresAt ? new Date(draft.expiresAt).toISOString() : null,
      })
      setData(res)
      setDraft(null)
      onSaved(user.id, res)
      toast.success("Feature access updated")
    } catch (e: any) {
      toast.error(errorText(e, "Unable to update feature access"))
    } finally {
      setSaving(false)
    }
  }

  const features = data?.available_features || []
  const labelOf = (key: FeatureKey) => features.find((f) => f.key === key)?.label || key

  return (
    <Dialog open={open} onOpenChange={(v) => !saving && onOpenChange(v)}>
      <DialogContent className="max-h-[90vh] max-w-3xl overflow-y-auto border-purple-400/20 bg-gradient-to-br from-navy-900 to-navy-950 p-6 text-white shadow-2xl">
        <DialogHeader>
          <DialogTitle>Feature access</DialogTitle>
          <DialogDescription className="text-purple-200">
            {user?.email}
            {data?.plan ? ` · Plan: ${data.plan.code}${data.plan.subscription_active ? "" : " (no active subscription)"}` : ""}
          </DialogDescription>
        </DialogHeader>

        {loading && (
          <div className="flex items-center gap-2 py-6 text-purple-200"><Loader2 className="h-4 w-4 animate-spin" />Loading current access…</div>
        )}
        {loadError && <div className="rounded-2xl border border-rose-400/20 bg-rose-500/10 p-4 text-sm text-rose-200">{loadError}</div>}

        {data && (
          <div className="space-y-2">
            <p className="text-xs text-purple-200/80">
              Order of checks: platform kill switch → global mode → individual override → subscription plan. An individual grant never bypasses a global disable or the plan.
            </p>
            {features.map(({ key, label, description }) => {
              const mode: GlobalAccessMode = data.global_modes?.[key] ?? "selected"
              const eff = data.effective_details?.[key]
              const style = eff ? STATE_STYLE[eff.state] : null
              const editing = draft?.feature === key
              return (
                <div key={key} className="rounded-2xl border border-white/10 bg-white/5 p-3">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="font-medium">{label}</div>
                      {description && <div className="text-xs text-purple-200/80">{description}</div>}
                      <div className="mt-1 text-xs text-purple-300">
                        Global: {MODE_LABEL[mode]} · {overrideText(data, key)}
                      </div>
                      {data.override_details?.[key]?.reason && (
                        <div className="text-xs text-purple-200/70">Reason: {data.override_details[key]?.reason}</div>
                      )}
                      {eff?.message && eff.state !== "available" && <div className="mt-1 text-xs text-amber-200/90">{eff.message}</div>}
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      {style && <span className={`rounded-full border px-2 py-0.5 text-xs ${style.cls}`}>{style.label}</span>}
                      <Button
                        size="sm"
                        variant="outline"
                        className="border-white/15 bg-white/5 text-white hover:bg-white/10"
                        disabled={saving}
                        onClick={() =>
                          setDraft(editing ? null : { feature: key, action: data.overrides?.[key] === true ? "block" : "grant", expiresAt: "", reason: "" })
                        }
                      >
                        {editing ? "Cancel" : "Change"}
                      </Button>
                    </div>
                  </div>

                  {editing && draft && (
                    <div className="mt-3 grid gap-2 rounded-xl border border-purple-400/20 bg-navy-950/60 p-3 md:grid-cols-3">
                      <label className="text-xs text-purple-200">
                        Action
                        <select
                          className="mt-1 w-full rounded-lg border border-white/15 bg-navy-900 px-2 py-1.5 text-sm text-white"
                          value={draft.action}
                          onChange={(e) => setDraft({ ...draft, action: e.target.value as FeatureOverrideAction })}
                        >
                          {(Object.keys(ACTION_LABEL) as FeatureOverrideAction[]).map((a) => (
                            <option key={a} value={a}>{ACTION_LABEL[a]}</option>
                          ))}
                        </select>
                      </label>
                      <label className="text-xs text-purple-200">
                        <span className="inline-flex items-center gap-1"><Clock className="h-3 w-3" />Expires (optional)</span>
                        <input
                          type="datetime-local"
                          disabled={draft.action === "clear"}
                          className="mt-1 w-full rounded-lg border border-white/15 bg-navy-900 px-2 py-1.5 text-sm text-white disabled:opacity-50"
                          value={draft.expiresAt}
                          onChange={(e) => setDraft({ ...draft, expiresAt: e.target.value })}
                        />
                      </label>
                      <label className="text-xs text-purple-200">
                        Reason (required)
                        <input
                          type="text"
                          maxLength={500}
                          placeholder="Why is this changing?"
                          className="mt-1 w-full rounded-lg border border-white/15 bg-navy-900 px-2 py-1.5 text-sm text-white"
                          value={draft.reason}
                          onChange={(e) => setDraft({ ...draft, reason: e.target.value })}
                        />
                      </label>
                      <div className="flex items-center justify-between gap-2 md:col-span-3">
                        <span className="text-xs text-purple-200/80">
                          {draft.action === "clear"
                            ? "Removes the individual setting; the user follows the global mode."
                            : draft.expiresAt
                              ? "Temporary: after expiry the user falls back to the global mode automatically."
                              : "Permanent until changed."}
                        </span>
                        <Button onClick={apply} disabled={!reasonOk || saving} className="bg-gradient-to-r from-brand-purple to-brand-violet text-white">
                          {saving && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}Apply
                        </Button>
                      </div>
                    </div>
                  )}
                </div>
              )
            })}
            {data.role === "admin" && (
              <p className="text-xs text-amber-200/90">This is an admin account. Admin accounts use the admin console and cannot open the user workspace; grant features to a normal user account.</p>
            )}
            {data.history.length > 0 && (
              <div className="pt-2">
                <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-purple-200/80">Audit history</div>
                <ul className="max-h-48 space-y-1 overflow-y-auto text-xs text-purple-100/85">
                  {data.history.slice(0, 30).map((h, i) => (
                    <li key={i}>
                      {labelOf(h.feature)} {historyText(h)} by {h.changed_by_email || "unknown"} · {formatDateTimeIST(h.changed_at || undefined)}
                      {h.reason ? ` — “${h.reason}”` : ""}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}

        <DialogFooter>
          <Button variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10" disabled={saving} onClick={() => onOpenChange(false)}>Close</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

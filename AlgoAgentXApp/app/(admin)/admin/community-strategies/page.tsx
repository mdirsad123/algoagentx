"use client"

import { useEffect, useMemo, useState } from "react"
import { adminApi, AdminUserStrategy } from "@/lib/api/admin"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Badge } from "@/components/ui/badge"
import { RefreshCw } from "lucide-react"
import { toast } from "sonner"
import { formatDateTimeIST } from "@/lib/timezone"

const METHOD_LABEL: Record<string, string> = {
  INDICATOR_BUILDER: "Indicator Builder",
  PYTHON_EDITOR: "Python Editor",
  PYTHON_UPLOAD: "Uploaded .py",
}

/** Moderation view of user-authored strategies. Unpublishing never deletes content or reports. */
export default function AdminCommunityStrategiesPage() {
  const [items, setItems] = useState<AdminUserStrategy[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [search, setSearch] = useState("")
  const [publicOnly, setPublicOnly] = useState(true)
  const [busyId, setBusyId] = useState<string | null>(null)

  const load = async () => {
    try {
      setLoading(true)
      setError(null)
      setItems((await adminApi.getUserStrategies()) || [])
    } catch (e: any) {
      const msg = e?.message || "Failed to load user strategies"
      setError(msg)
      toast.error(msg)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { void load() }, [])

  const visible = useMemo(() => {
    const q = search.trim().toLowerCase()
    return items.filter((row) => {
      if (publicOnly && String(row.visibility || "").toUpperCase() !== "PUBLIC") return false
      if (!q) return true
      return [row.name, row.creatorName, row.market, row.timeframe].some((v) => String(v || "").toLowerCase().includes(q))
    })
  }, [items, search, publicOnly])

  const unpublish = async (row: AdminUserStrategy) => {
    if (!window.confirm(`Remove "${row.name}" from the public library? The owner keeps it privately.`)) return
    try {
      setBusyId(row.id)
      await adminApi.unpublishUserStrategy(row.id)
      toast.success("Strategy removed from the public library")
      await load()
    } catch (e: any) {
      toast.error(e?.message || "Unable to unpublish strategy")
    } finally {
      setBusyId(null)
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-foreground text-2xl font-semibold tracking-tight">Community Strategies</h1>
          <p className="text-muted-foreground text-sm">User-created strategies. Unpublish removes a strategy from the public library without deleting it or any reports.</p>
        </div>
        <Button onClick={() => void load()} variant="outline" className="rounded-xl border-border/60 bg-card/20 text-foreground hover:bg-card/40">
          <RefreshCw className="mr-2 h-4 w-4" />Refresh
        </Button>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <Input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search name, author, market..." className="max-w-sm rounded-xl" />
        <label className="flex items-center gap-2 text-sm text-muted-foreground">
          <input type="checkbox" checked={publicOnly} onChange={(e) => setPublicOnly(e.target.checked)} />
          Public only
        </label>
        <span className="text-xs text-muted-foreground">{visible.length} of {items.length}</span>
      </div>

      {error && <div className="rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">{error}</div>}

      <div className="overflow-x-auto rounded-xl border border-border/50 bg-card/30">
        <table className="w-full text-sm">
          <thead className="text-muted-foreground">
            <tr className="border-b border-border/50 text-left">
              <th className="px-3 py-3">Strategy</th>
              <th className="px-3 py-3">Author</th>
              <th className="px-3 py-3">Method</th>
              <th className="px-3 py-3">Market / TF</th>
              <th className="px-3 py-3">Visibility</th>
              <th className="px-3 py-3">Status</th>
              <th className="px-3 py-3">Updated</th>
              <th className="px-3 py-3 text-right">Action</th>
            </tr>
          </thead>
          <tbody>
            {loading ? (
              <tr><td colSpan={8} className="px-3 py-6 text-center text-muted-foreground">Loading...</td></tr>
            ) : visible.length === 0 ? (
              <tr><td colSpan={8} className="px-3 py-6 text-center text-muted-foreground">No strategies found</td></tr>
            ) : visible.map((row) => {
              const isPublic = String(row.visibility || "").toUpperCase() === "PUBLIC"
              return (
                <tr key={row.id} className="border-b border-border/30">
                  <td className="px-3 py-3 text-foreground">
                    <div className="font-medium">{row.name}</div>
                    {row.description && <div className="max-w-md truncate text-xs text-muted-foreground">{row.description}</div>}
                  </td>
                  <td className="px-3 py-3 text-foreground">{row.creatorName || "—"}</td>
                  <td className="px-3 py-3 text-foreground">{METHOD_LABEL[String(row.creationMethod)] || row.creationMethod || "—"}</td>
                  <td className="px-3 py-3 text-foreground">{[row.market, row.timeframe].filter(Boolean).join(" / ") || "—"}</td>
                  <td className="px-3 py-3"><Badge variant={isPublic ? "default" : "secondary"}>{isPublic ? "Public" : "Private"}</Badge></td>
                  <td className="px-3 py-3 text-foreground">{row.lifecycleStatus || "—"}</td>
                  <td className="px-3 py-3 text-muted-foreground">{row.updatedAt ? formatDateTimeIST(row.updatedAt) : "—"}</td>
                  <td className="px-3 py-3 text-right">
                    {isPublic ? (
                      <Button size="sm" variant="outline" disabled={busyId === row.id} onClick={() => void unpublish(row)}
                        className="rounded-xl border-rose-500/40 text-rose-200 hover:bg-rose-500/10">
                        {busyId === row.id ? "Removing..." : "Unpublish"}
                      </Button>
                    ) : <span className="text-xs text-muted-foreground">—</span>}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

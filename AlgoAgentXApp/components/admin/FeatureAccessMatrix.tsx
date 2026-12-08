"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Check, Loader2, RefreshCw, X } from "lucide-react";
import { toast } from "sonner";
import {
  adminApi,
  type FeatureKey,
  type GlobalAccessMode,
  type GlobalFeatureAccess,
  type PlanCode,
} from "@/lib/api/admin";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";

const MODE_LABEL: Record<GlobalAccessMode, string> = {
  disabled: "Disabled for everyone",
  selected: "Selected users only",
  everyone: "Enabled for everyone",
};
const FALLBACK_PLANS: PlanCode[] = ["FREE", "BASIC", "PRO", "PREMIUM", "ULTIMATE"];

function errorText(e: any, fallback: string) {
  const detail = e?.response?.data?.detail;
  if (typeof detail === "string") return detail;
  return detail?.message || e?.message || fallback;
}

/**
 * Central feature access matrix (AC-1): one row per gated feature with its global mode, which
 * plans include it (from the plans above) and how many users have an individual grant/block.
 * The backend enforces every column on the feature's APIs; this view only reads and sets modes.
 */
export function FeatureAccessMatrix() {
  const [data, setData] = useState<GlobalFeatureAccess | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState<FeatureKey | null>(null);

  const load = useCallback(async () => {
    try {
      setError(null);
      setData(await adminApi.getGlobalFeatureAccess());
    } catch (e: any) {
      setError(errorText(e, "Unable to load the feature matrix"));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const change = async (feature: FeatureKey, label: string, mode: GlobalAccessMode) => {
    const warning =
      mode === "disabled"
        ? `Disable ${label} for ALL users? Individual grants and paid plans will not keep access.`
        : mode === "everyone"
          ? `Enable ${label} for all users (except individually blocked users, and subject to their plan)?`
          : `Restrict ${label} to individually granted users only?`;
    if (!window.confirm(warning)) return;
    try {
      setSaving(feature);
      setData(await adminApi.updateGlobalFeatureAccess(feature, mode));
      toast.success(`${label}: ${MODE_LABEL[mode]}`);
    } catch (e: any) {
      toast.error(errorText(e, "Failed to update global access"));
    } finally {
      setSaving(null);
    }
  };

  const plans = data?.plan_codes?.length ? data.plan_codes : FALLBACK_PLANS;

  return (
    <Card className="border-border/60 bg-card/20">
      <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3">
        <div>
          <CardTitle>Feature Access Matrix</CardTitle>
          <CardDescription className="max-w-3xl">
            Access is decided in this order: platform kill switch → global mode → individual override (Admin → Users → Feature access) →
            plan. A global disable cannot be overridden by a plan or an individual grant; an individual grant never bypasses the plan.
          </CardDescription>
        </div>
        <Button variant="outline" onClick={() => void load()} className="rounded-xl border-border/60 bg-card/20">
          <RefreshCw className="mr-2 h-4 w-4" />Refresh
        </Button>
      </CardHeader>
      <CardContent>
        {error && <div className="mb-3 rounded-xl border border-rose-400/20 bg-rose-500/10 p-3 text-sm text-rose-200">{error}</div>}
        {!data && !error && (
          <div className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />Loading…</div>
        )}
        {data && (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Feature</TableHead>
                  <TableHead>Global mode</TableHead>
                  {plans.map((code) => (
                    <TableHead key={code} className="text-center">{code}</TableHead>
                  ))}
                  <TableHead className="text-center">Granted</TableHead>
                  <TableHead className="text-center">Blocked</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.features.map((f) => (
                  <TableRow key={f.key}>
                    <TableCell className="min-w-[200px]">
                      <div className="font-medium">{f.label}</div>
                      {f.description && <div className="text-xs text-muted-foreground">{f.description}</div>}
                      {f.operational === false && (
                        <Badge variant="destructive" className="mt-1">Server kill switch off</Badge>
                      )}
                    </TableCell>
                    <TableCell className="min-w-[200px]">
                      <div className="flex items-center gap-2">
                        <select
                          aria-label={`${f.label} global mode`}
                          className="rounded-lg border border-border/60 bg-background px-2 py-1 text-sm"
                          value={f.mode}
                          disabled={saving !== null}
                          onChange={(e) => void change(f.key, f.label, e.target.value as GlobalAccessMode)}
                        >
                          {(Object.keys(MODE_LABEL) as GlobalAccessMode[]).map((mode) => (
                            <option key={mode} value={mode}>{MODE_LABEL[mode]}</option>
                          ))}
                        </select>
                        {saving === f.key && <Loader2 className="h-4 w-4 animate-spin" />}
                      </div>
                    </TableCell>
                    {plans.map((code) => (
                      <TableCell key={code} className="text-center">
                        {f.plans == null ? (
                          <span className="text-xs text-muted-foreground" title="Not plan-gated by the matrix; plan limits (if any) apply inside the feature">All</span>
                        ) : f.plans[code] ? (
                          <Check className="mx-auto h-4 w-4 text-emerald-400" aria-label="Included" />
                        ) : (
                          <X className="mx-auto h-4 w-4 text-muted-foreground" aria-label="Not included" />
                        )}
                      </TableCell>
                    ))}
                    <TableCell className="text-center">{f.granted_users}</TableCell>
                    <TableCell className="text-center">{f.blocked_users}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            <p className="mt-3 text-xs text-muted-foreground">
              Plan columns come from the plans above (edit a plan to change them). Manage individual and temporary access in{" "}
              <Link href="/admin/users" className="underline underline-offset-2">Admin → Users</Link>.
            </p>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

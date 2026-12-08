"use client";

import React from "react";
import Link from "next/link";
import { Clock, Crown, LayoutDashboard, Lock, RefreshCw, Sparkles } from "lucide-react";
import { Button } from "@/components/ui/button";
import { LoadingSkeleton } from "@/components/ui/loading-skeleton";
import type { FeatureKey } from "@/lib/api/users";
import { useFeatureAccess } from "./FeatureAccessProvider";

const FEATURE_NAMES: Record<FeatureKey, string> = { brokers: "Brokers", live_trading: "Live Trading", alerts: "Alerts" };

const FEATURE_PITCH: Record<FeatureKey, string> = {
  brokers: "Connect broker accounts to sync positions and prepare strategies for execution.",
  alerts: "Create price and zone alerts delivered to Telegram and WhatsApp.",
  live_trading: "Deploy approved strategies to your connected broker with full safety controls.",
};

function titleCase(value?: string | null) {
  const v = String(value || "").trim().toLowerCase();
  return v ? v.charAt(0).toUpperCase() + v.slice(1) : "";
}

function Shell({ icon, title, children }: { icon: React.ReactNode; title: string; children: React.ReactNode }) {
  return (
    <div className="flex min-h-[60vh] items-center justify-center px-4">
      <div className="w-full max-w-xl rounded-3xl border border-white/10 bg-white/5 p-8 text-center text-white shadow-2xl shadow-black/30 backdrop-blur-xl sm:p-10">
        <div className="mx-auto mb-5 flex h-14 w-14 items-center justify-center rounded-2xl border border-white/10 bg-gradient-to-br from-purple-500/30 to-violet-500/30">
          {icon}
        </div>
        <h1 className="text-2xl font-bold sm:text-3xl">{title}</h1>
        {children}
      </div>
    </div>
  );
}

/** Plan includes the feature, but admin permission for this account is missing. */
export function AccessRestricted({ feature }: { feature?: FeatureKey }) {
  const name = feature ? FEATURE_NAMES[feature] : "This feature";
  return (
    <Shell icon={<Lock className="h-7 w-7 text-purple-200" />} title="Access Restricted">
      <p className="mt-3 text-sm leading-relaxed text-purple-100/85 sm:text-base">
        {name} is not available for your account right now. Access is managed by the AlgoAgentX team; please
        contact support if you need it.
      </p>
      <Button asChild className="mt-7 bg-gradient-to-r from-brand-purple to-brand-violet text-white">
        <Link href="/dashboard">
          <LayoutDashboard className="mr-2 h-4 w-4" />
          Back to Dashboard
        </Link>
      </Button>
    </Shell>
  );
}

/** The current plan does not include the feature. */
export function UpgradeRequired({ feature, requiredPlan, currentPlan }: { feature: FeatureKey; requiredPlan?: string; currentPlan?: string }) {
  const name = FEATURE_NAMES[feature];
  const required = titleCase(requiredPlan) || (feature === "live_trading" ? "Pro" : "Basic");
  return (
    <Shell icon={<Crown className="h-7 w-7 text-amber-200" />} title="Upgrade Required">
      <p className="mt-3 text-sm leading-relaxed text-purple-100/85 sm:text-base">
        {name} is available on the <span className="font-semibold text-white">{required}</span> plan and above
        {currentPlan ? <> (you are on <span className="font-semibold text-white">{titleCase(currentPlan)}</span>)</> : null}.
      </p>
      <p className="mt-2 text-sm text-purple-100/65">{FEATURE_PITCH[feature]}</p>
      <div className="mt-7 flex flex-col justify-center gap-3 sm:flex-row">
        <Button asChild className="bg-gradient-to-r from-brand-purple to-brand-violet text-white">
          <Link href="/pricing">
            <Sparkles className="mr-2 h-4 w-4" />
            View plans
          </Link>
        </Button>
        <Button asChild variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10">
          <Link href="/dashboard">Back to Dashboard</Link>
        </Button>
      </div>
    </Shell>
  );
}

/** Switched off platform-wide (maintenance / technical issue). */
export function TemporarilyUnavailable({ feature }: { feature: FeatureKey }) {
  return (
    <Shell icon={<Clock className="h-7 w-7 text-sky-200" />} title="Temporarily Unavailable">
      <p className="mt-3 text-sm leading-relaxed text-purple-100/85 sm:text-base">
        {FEATURE_NAMES[feature]} is temporarily unavailable on AlgoAgentX. Your existing data is safe; please check back later.
      </p>
      <Button asChild className="mt-7 bg-gradient-to-r from-brand-purple to-brand-violet text-white">
        <Link href="/dashboard">
          <LayoutDashboard className="mr-2 h-4 w-4" />
          Back to Dashboard
        </Link>
      </Button>
    </Shell>
  );
}

/** Shown above existing records when the plan no longer includes the feature. */
export function ReadOnlyPlanBanner({ feature, requiredPlan }: { feature: FeatureKey; requiredPlan?: string }) {
  return (
    <div className="mb-4 flex flex-col gap-3 rounded-2xl border border-amber-300/25 bg-amber-500/10 p-4 text-sm text-amber-50 sm:flex-row sm:items-center sm:justify-between">
      <span>
        Your plan no longer includes {FEATURE_NAMES[feature]}. Existing records stay viewable (and removable); new{" "}
        {feature === "live_trading" ? "deployments and starts" : "connections and changes"} need the {titleCase(requiredPlan) || "required"} plan.
      </span>
      <Button asChild size="sm" className="shrink-0 bg-gradient-to-r from-brand-purple to-brand-violet text-white">
        <Link href="/pricing">Upgrade</Link>
      </Button>
    </div>
  );
}

/**
 * Renders children only when the backend allows `feature` for the signed-in user (plan + global
 * mode + individual permission). Otherwise shows the matching state and mounts nothing, so
 * restricted pages never fire API calls. The API enforces the same rules server-side.
 */
export function FeatureGate({ feature, children }: { feature: FeatureKey; children: React.ReactNode }) {
  const access = useFeatureAccess();

  if (!access || access.status === "loading") {
    return (
      <div className="space-y-4 p-2">
        <LoadingSkeleton className="h-10 w-64 rounded-xl" />
        <LoadingSkeleton className="h-40 w-full rounded-3xl" />
      </div>
    );
  }

  if (access.status === "error") {
    return (
      <div className="flex min-h-[50vh] flex-col items-center justify-center gap-4 text-center text-purple-100">
        <p>We could not verify access to this feature. Please try again.</p>
        <Button variant="outline" className="border-white/15 bg-white/5 text-white hover:bg-white/10" onClick={() => void access.refresh()}>
          <RefreshCw className="mr-2 h-4 w-4" />
          Retry
        </Button>
      </div>
    );
  }

  if (access.isEnabled(feature)) return <>{children}</>;

  const state = access.stateOf(feature);
  if (!state) return <AccessRestricted feature={feature} />;
  if (state.state === "unavailable") return <TemporarilyUnavailable feature={feature} />;
  if (state.state === "upgrade_required") {
    if (state.read_only_access) {
      return (
        <>
          <ReadOnlyPlanBanner feature={feature} requiredPlan={state.required_plan} />
          {children}
        </>
      );
    }
    return <UpgradeRequired feature={feature} requiredPlan={state.required_plan} currentPlan={access.plan?.code} />;
  }
  return <AccessRestricted feature={feature} />;
}

"use client";

import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { userApi, type FeatureAccessMap, type FeatureAccessPayload, type FeatureAccessState, type FeatureKey } from "@/lib/api/users";

type Status = "loading" | "ready" | "error";

interface FeatureAccessContextValue {
  status: Status;
  features: FeatureAccessMap;
  states: FeatureAccessPayload["states"];
  plan: FeatureAccessPayload["plan"];
  isEnabled: (feature: FeatureKey) => boolean;
  /** Full decision for a feature, or null while loading / when the backend did not send it. */
  stateOf: (feature: FeatureKey) => FeatureAccessState | null;
  refresh: () => Promise<void>;
}

const ALL_DISABLED: FeatureAccessMap = { brokers: false, live_trading: false, alerts: false };

const FeatureAccessContext = createContext<FeatureAccessContextValue | null>(null);

const REFRESH_INTERVAL_MS = 60_000;
export const FEATURE_ACCESS_CHANGED_EVENT = "algoagentx:feature-access-changed";

/**
 * Loads the signed-in user's effective feature access from the backend (`/users/me/features`):
 * global mode (disabled / selected users / everyone) combined with the user's individual grant
 * or block. This only drives UX (menu visibility, restricted screens); the API itself enforces
 * the same rules and returns 403 when a feature is unavailable.
 * Fails closed: until the backend confirms a grant, the feature is treated as disabled.
 */
export function FeatureAccessProvider({ children }: { children: React.ReactNode }) {
  const [status, setStatus] = useState<Status>("loading");
  const [features, setFeatures] = useState<FeatureAccessMap>(ALL_DISABLED);
  const [states, setStates] = useState<FeatureAccessPayload["states"]>(undefined);
  const [plan, setPlan] = useState<FeatureAccessPayload["plan"]>(undefined);
  const mounted = useRef(true);

  const refresh = useCallback(async () => {
    try {
      const next = await userApi.getMyFeatureAccess();
      if (!mounted.current) return;
      setFeatures({ ...ALL_DISABLED, ...(next?.features || {}) });
      setStates(next?.states);
      setPlan(next?.plan);
      setStatus("ready");
    } catch {
      if (!mounted.current) return;
      setFeatures(ALL_DISABLED);
      setStates(undefined);
      setStatus((prev) => (prev === "ready" ? prev : "error"));
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    // Pick up admin changes without a re-login when the user returns to the tab.
    // Global mode changes affect many users at once, so also poll and react to API 403s.
    const onFocus = () => void refresh();
    window.addEventListener("focus", onFocus);
    window.addEventListener(FEATURE_ACCESS_CHANGED_EVENT, onFocus);
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh();
    }, REFRESH_INTERVAL_MS);
    return () => {
      mounted.current = false;
      window.removeEventListener("focus", onFocus);
      window.removeEventListener(FEATURE_ACCESS_CHANGED_EVENT, onFocus);
      window.clearInterval(timer);
    };
  }, [refresh]);

  const value = useMemo<FeatureAccessContextValue>(
    () => ({
      status,
      features,
      states,
      plan,
      isEnabled: (feature) => status === "ready" && features[feature] === true,
      stateOf: (feature) => (status === "ready" ? states?.[feature] ?? null : null),
      refresh,
    }),
    [status, features, states, plan, refresh],
  );

  return <FeatureAccessContext.Provider value={value}>{children}</FeatureAccessContext.Provider>;
}

/** Returns null outside the user workspace (e.g. admin console). */
export function useFeatureAccess() {
  return useContext(FeatureAccessContext);
}

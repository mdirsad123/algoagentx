import axiosInstance from "../axios";

export interface User {
  id: string;
  email: string;
  role: string;
  full_name?: string;
  fullname?: string;
  created_at?: string;
}

export type FeatureKey = "brokers" | "live_trading" | "alerts";
export type FeatureAccessMap = Record<FeatureKey, boolean>;

/**
 * Why a feature is (un)available, decided by the backend from all independent layers:
 * subscription plan, global feature mode and the user's individual permission.
 * - available: every check passes.
 * - upgrade_required: the current plan does not include it.
 * - access_restricted: the plan includes it but admin access is not enabled for the account.
 * - unavailable: switched off platform-wide (temporarily unavailable).
 */
export type FeatureAccessStateName = "available" | "upgrade_required" | "access_restricted" | "unavailable";

export interface FeatureAccessState {
  state: FeatureAccessStateName;
  available: boolean;
  admin_allowed: boolean;
  plan_allowed: boolean;
  required_plan: string;
  /** Plan no longer includes it, but the user's existing records stay viewable/removable. */
  read_only_access: boolean;
  message: string | null;
}

export interface FeatureAccessPayload {
  features: FeatureAccessMap;
  states?: Partial<Record<FeatureKey, FeatureAccessState>>;
  plan?: { code: string; billing_period: string; subscription_active: boolean; end_at: string | null };
}

export const userApi = {
  getCurrentUser: async (): Promise<User> => {
    const response = await axiosInstance.get("/api/v1/users/me");
    return response.data;
  },
  /** Feature grants of the authenticated user, from the backend (the token identifies the user). */
  getMyFeatures: async (): Promise<FeatureAccessMap> => {
    const response = await axiosInstance.get("/api/v1/users/me/features");
    return response.data?.data?.features;
  },
  /** Effective access plus the reason per feature (plan / admin / platform). */
  getMyFeatureAccess: async (): Promise<FeatureAccessPayload> => {
    const response = await axiosInstance.get("/api/v1/users/me/features");
    return response.data?.data;
  },
};

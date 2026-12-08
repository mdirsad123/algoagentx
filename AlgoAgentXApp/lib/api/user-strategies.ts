import { apiGet, apiPatch, apiPost } from "@/lib/axios";
import type {
  PublicUserStrategy,
  UserStrategy,
  UserStrategyCreatePayload,
  UserStrategyUpdatePayload,
  UserStrategyVerificationState,
} from "@/types/strategy-authoring";

/**
 * User-authored strategies (Phase C). Every call is authorised by the backend:
 * owner-only routes return 404 for strategies that are not yours, and the public
 * routes never include source code or builder settings.
 */
const BASE = "/api/v1/user-strategies";
const enc = encodeURIComponent;

/** Active custom strategies vs. the plan limit; the backend enforces it on create/duplicate/restore. */
export interface UserStrategyQuota {
  plan_code: string;
  active: number;
  limit: number;
  remaining: number;
  can_create: boolean;
  over_limit: boolean;
}

export const userStrategiesApi = {
  quota: () => apiGet<UserStrategyQuota>(`${BASE}/quota`),
  list: (includeArchived = false) =>
    apiGet<UserStrategy[]>(BASE, { params: includeArchived ? { include_archived: true } : undefined }),
  get: (id: string) => apiGet<UserStrategy>(`${BASE}/${enc(id)}`),
  create: (payload: UserStrategyCreatePayload) => apiPost<UserStrategy>(BASE, payload),
  update: (id: string, payload: UserStrategyUpdatePayload) => apiPatch<UserStrategy>(`${BASE}/${enc(id)}`, payload),
  duplicate: (id: string) => apiPost<UserStrategy>(`${BASE}/${enc(id)}/duplicate`),
  archive: (id: string) => apiPost<UserStrategy>(`${BASE}/${enc(id)}/archive`),
  restore: (id: string) => apiPost<UserStrategy>(`${BASE}/${enc(id)}/restore`),
  publish: (id: string) => apiPost<UserStrategy>(`${BASE}/${enc(id)}/publish`),
  unpublish: (id: string) => apiPost<UserStrategy>(`${BASE}/${enc(id)}/unpublish`),
  verify: (id: string) => apiPost<UserStrategy>(`${BASE}/${enc(id)}/verify`),
  verification: (id: string, history = false) =>
    apiGet<UserStrategyVerificationState>(`${BASE}/${enc(id)}/verification`, { params: history ? { history: true } : undefined }),
  listPublic: () => apiGet<PublicUserStrategy[]>(`${BASE}/public`),
};

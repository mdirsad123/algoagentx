import axios, { AxiosError, AxiosInstance, AxiosRequestConfig } from "axios";
import { API_TIMEOUT_MS } from "./api-timeouts";
import { getApiBaseUrl } from "./api-base";
import { clearAuthSession, csrfHeaders, hasSession } from "./auth/session";

type ApiEnvelope<T> = {
  success?: boolean;
  data?: T;
  message?: string;
};

const API_BASE_URL = getApiBaseUrl();

const SLOW_REQUEST_MESSAGE =
  "Request is still taking longer than expected. Please retry, or wait for backend to finish if this is a heavy report/backtest.";

/**
 * Sessions are HttpOnly cookies the page cannot read. This only tells whether the
 * browser appears signed in; the API stays the authority on every request.
 */
export const hasBrowserSession = (): boolean => hasSession();

const apiClient: AxiosInstance = axios.create({
  baseURL: API_BASE_URL,
  timeout: API_TIMEOUT_MS,
  // Send the HttpOnly session cookie; never a script-readable bearer token.
  withCredentials: true,
  headers: {
    "Content-Type": "application/json",
    Accept: "application/json",
  },
});

apiClient.interceptors.request.use((config) => {
  config.headers = config.headers || ({} as any);

  if (typeof FormData !== "undefined" && config.data instanceof FormData) {
    delete (config.headers as any)["Content-Type"];
    delete (config.headers as any)["content-type"];
  }

  Object.entries(csrfHeaders(config.method)).forEach(([key, value]) => {
    (config.headers as any)[key] = value;
  });

  return config;
});

apiClient.interceptors.response.use(
  (response) => response,
  (error: AxiosError<any>) => {
    const detail = error.response?.data?.detail;
    const isTimeoutError =
      error.code === "ECONNABORTED" ||
      String(error.message || "").toLowerCase().includes("timeout");

    let message = "Request failed";
    if (typeof detail === "string" && detail.trim()) {
      message = detail;
    } else if (Array.isArray(detail) && detail.length > 0) {
      const issues = detail
        .map((item: any) => {
          if (typeof item === "string") return item;
          if (item && typeof item === "object") return item.msg || item.message || JSON.stringify(item);
          return String(item);
        })
        .filter(Boolean)
        .join("; ");
      message = issues || error.message || "Request failed";
    } else if (detail && typeof detail === "object") {
      message = detail.message || detail.error || error.response?.data?.message || error.message || "Request failed";
    } else if (typeof error.response?.data?.message === "string" && error.response?.data?.message.trim()) {
      message = error.response.data.message;
    } else if (isTimeoutError) {
      message = SLOW_REQUEST_MESSAGE;
    } else if (!error.response && error.request) {
      // No response reached the page: API down, wrong API URL, or the API rejected this
      // site's origin (CORS). The browser hides the real reason, so name the target.
      message = `Cannot reach the API at ${API_BASE_URL}. Check that the backend is running and allows this site's origin (CORS).`;
    } else if (error.message) {
      message = error.message;
    }

    // A permission denial is not an expired session. Preserve authentication on
    // 403 so a settings validation/authorization failure cannot log users out.
    if (error.response?.status === 401) {
      const isPublicRequest = (error.config as AxiosRequestConfig & { auth?: boolean } | undefined)?.auth === false;
      if (typeof window !== "undefined" && !isPublicRequest) {
        const pathname = window.location.pathname;
        const path = pathname + window.location.search;
        const isPublicPage =
          pathname === "/" ||
          pathname === "/login" ||
          pathname === "/register" ||
          pathname.startsWith("/auth/");

        if (!isPublicPage) {
          clearAuthSession();
          const loginPath = pathname.startsWith("/admin") ? "/auth/admin-login" : "/auth/login";
          const target = `${loginPath}?redirect=${encodeURIComponent(path)}`;
          window.setTimeout(() => window.location.replace(target), 0);
        }
      }
      message = "Your session has expired. Please sign in again.";
    }

    // Privilege changes need a recent admin MFA: send the admin through password + OTP
    // again, then back to this page.
    if (
      error.response?.status === 403 &&
      detail && typeof detail === "object" && detail.code === "ADMIN_REAUTH_REQUIRED" &&
      typeof window !== "undefined"
    ) {
      const path = window.location.pathname + window.location.search;
      window.setTimeout(() => window.location.assign(`/auth/admin-login?reauth=1&redirect=${encodeURIComponent(path)}`), 1200);
    }

    // A gated feature was turned off (globally or for this user) while the page was open:
    // tell the feature-access provider to re-read permissions so navigation updates.
    if (
      error.response?.status === 403 &&
      detail && typeof detail === "object" && detail.code === "FEATURE_DISABLED" &&
      typeof window !== "undefined"
    ) {
      window.dispatchEvent(new CustomEvent("algoagentx:feature-access-changed"));
    }

    // The one 403 that DOES end the session: an admin deactivated this account. The API
    // rejects every request from it, so keep the user on the login page with the reason.
    if (
      error.response?.status === 403 &&
      detail && typeof detail === "object" && detail.code === "ACCOUNT_DEACTIVATED" &&
      typeof window !== "undefined" && !window.location.pathname.startsWith("/auth/")
    ) {
      clearAuthSession();
      window.setTimeout(() => window.location.replace("/auth/login?reason=deactivated"), 0);
    }

    error.message = message;
    return Promise.reject(error);
  }
);

const unwrapResponse = <T>(payload: ApiEnvelope<T> | T): T => {
  if (
    payload &&
    typeof payload === "object" &&
    "success" in (payload as Record<string, unknown>)
  ) {
    return ((payload as ApiEnvelope<T>).data ?? null) as T;
  }
  return payload as T;
};

export const apiGet = async <T>(
  url: string,
  config?: AxiosRequestConfig & { auth?: boolean }
): Promise<T> => {
  const response = await apiClient.get<ApiEnvelope<T> | T>(url, config);
  return unwrapResponse<T>(response.data);
};

export const apiPost = async <T>(
  url: string,
  body?: unknown,
  config?: AxiosRequestConfig & { auth?: boolean }
): Promise<T> => {
  const response = await apiClient.post<ApiEnvelope<T> | T>(url, body, config);
  return unwrapResponse<T>(response.data);
};

export const apiPatch = async <T>(
  url: string,
  body?: unknown,
  config?: AxiosRequestConfig & { auth?: boolean }
): Promise<T> => {
  const response = await apiClient.patch<ApiEnvelope<T> | T>(url, body, config);
  return unwrapResponse<T>(response.data);
};

export const apiDelete = async <T = unknown>(
  url: string,
  config?: AxiosRequestConfig & { auth?: boolean }
): Promise<T> => {
  const response = await apiClient.delete<ApiEnvelope<T> | T>(url, config);
  return unwrapResponse<T>(response.data);
};

export default apiClient;

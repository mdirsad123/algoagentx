// Single implementation lives in lib/auth/session.ts (HttpOnly cookie sessions).
export {
  setAuthSession,
  clearAuthSession,
  logout,
  hasSession,
  getCsrfToken,
  authFetch,
  type AuthUser as AuthSessionUser,
} from '@/lib/auth/session'

export function getProviderLabel(provider?: string | null, lastLoginProvider?: string | null) {
  const value = String(lastLoginProvider || provider || 'local').toLowerCase()
  return value === 'google' ? 'Google Account' : 'Local Account'
}

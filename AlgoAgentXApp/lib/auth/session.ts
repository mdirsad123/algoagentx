import { getApiBaseUrl } from '@/lib/api-base'

/**
 * Browser session handling.
 *
 * The session itself is an HttpOnly cookie (`aax_session`) set by the API: page script
 * can never read it. The page keeps only:
 *   - the CSRF token (cookie `aax_csrf`, mirrored in sessionStorage) to send back in the
 *     `X-CSRF-Token` header on state-changing requests;
 *   - display data (name, email, role) for the UI. It is NOT authorization: the API
 *     re-checks the session, role and MFA on every request, so editing these values
 *     changes nothing but what the UI shows.
 */
export type AuthUser = {
  id?: string
  email?: string
  role?: string
  fullname?: string | null
  full_name?: string | null
  name?: string | null
  avatar_url?: string | null
  auth_provider?: string | null
  email_verified?: boolean
}

export const CSRF_COOKIE_NAME = 'aax_csrf'
export const CSRF_HEADER_NAME = 'X-CSRF-Token'
const CSRF_STORAGE_KEY = 'aax_csrf_token'
const SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS', 'TRACE'])

const DISPLAY_COOKIE_NAMES = [
  'loggedinuserid',
  'loggedinusername',
  'loggedinuseremail',
  'loggedinuserfullname',
  'loggedinuserrole',
  'loggedinuserroleid',
  'loggedinuseravatar',
  'loggedinuserprovider',
]
// Pre-hardening builds kept the bearer token here; always scrub it.
const LEGACY_TOKEN_COOKIES = ['accessToken']
const LEGACY_TOKEN_STORAGE_KEYS = ['access_token', 'rememberMe']

const REMEMBER_ME_SECONDS = 60 * 60 * 24 * 30

function readCookie(name: string): string | null {
  if (typeof document === 'undefined') return null
  const match = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'))
  return match ? decodeURIComponent(match[1]) : null
}

function writeDisplayCookie(name: string, value: string, maxAge?: number) {
  if (typeof document === 'undefined') return
  const secure = window.location.protocol === 'https:' ? '; secure' : ''
  const age = maxAge ? `; max-age=${maxAge}` : ''
  document.cookie = `${name}=${encodeURIComponent(value || '')}; path=/${age}; samesite=lax${secure}`
}

function expireCookie(name: string) {
  if (typeof document === 'undefined') return
  document.cookie = `${name}=; path=/; max-age=0; samesite=lax`
  document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 UTC; path=/`
}

function scrubLegacyTokens() {
  if (typeof window === 'undefined') return
  LEGACY_TOKEN_STORAGE_KEYS.forEach((key) => window.localStorage.removeItem(key))
  LEGACY_TOKEN_COOKIES.forEach(expireCookie)
}

export function getCsrfToken(): string | null {
  if (typeof window === 'undefined') return null
  return readCookie(CSRF_COOKIE_NAME) || window.sessionStorage.getItem(CSRF_STORAGE_KEY)
}

/** True when the browser appears to hold a session. The API remains the authority. */
export function hasSession(): boolean {
  return Boolean(getCsrfToken())
}

/** Headers to add to a request: the CSRF token for state-changing methods. */
export function csrfHeaders(method?: string): Record<string, string> {
  const verb = String(method || 'GET').toUpperCase()
  if (SAFE_METHODS.has(verb)) return {}
  const token = getCsrfToken()
  return token ? { [CSRF_HEADER_NAME]: token } : {}
}

/** fetch() that sends the session cookie and the CSRF header. */
export function authFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers || {})
  Object.entries(csrfHeaders(init.method)).forEach(([key, value]) => headers.set(key, value))
  return fetch(input, { ...init, headers, credentials: 'include' })
}

export function getStoredUser(): AuthUser | null {
  if (typeof window === 'undefined') return null
  try {
    const raw = window.localStorage.getItem('currentUser')
    return raw ? (JSON.parse(raw) as AuthUser) : null
  } catch {
    return null
  }
}

export function setAuthSession(user: AuthUser, options: { csrfToken?: string | null; rememberMe?: boolean } = {}) {
  if (typeof window === 'undefined') return
  scrubLegacyTokens()
  const normalizedUser: AuthUser = {
    ...user,
    email: (user.email || '').trim().toLowerCase(),
    role: user.role === 'admin' ? 'admin' : 'user',
    fullname: user.fullname || user.full_name || user.name || '',
    full_name: user.full_name || user.fullname || user.name || '',
    auth_provider: user.auth_provider || 'local',
  }
  window.localStorage.setItem('currentUser', JSON.stringify(normalizedUser))
  if (options.csrfToken) window.sessionStorage.setItem(CSRF_STORAGE_KEY, options.csrfToken)

  const maxAge = options.rememberMe ? REMEMBER_ME_SECONDS : undefined
  writeDisplayCookie('loggedinuserid', normalizedUser.id || '', maxAge)
  writeDisplayCookie('loggedinusername', normalizedUser.email || '', maxAge)
  writeDisplayCookie('loggedinuseremail', normalizedUser.email || '', maxAge)
  writeDisplayCookie('loggedinuserfullname', normalizedUser.full_name || '', maxAge)
  writeDisplayCookie('loggedinuserrole', normalizedUser.role || 'user', maxAge)
  writeDisplayCookie('loggedinuserroleid', normalizedUser.role || 'user', maxAge)
  writeDisplayCookie('loggedinuseravatar', normalizedUser.avatar_url || '', maxAge)
  writeDisplayCookie('loggedinuserprovider', normalizedUser.auth_provider || 'local', maxAge)
}

/** Update the CSRF token after the API re-issued the session (e.g. password change). */
export function updateCsrfToken(csrfToken?: string | null) {
  if (typeof window === 'undefined' || !csrfToken) return
  window.sessionStorage.setItem(CSRF_STORAGE_KEY, csrfToken)
}

/** Forget local session data. Use logout() to also end the session on the server. */
export function clearAuthSession() {
  if (typeof window === 'undefined') return
  scrubLegacyTokens()
  window.localStorage.removeItem('currentUser')
  window.sessionStorage.removeItem(CSRF_STORAGE_KEY)
  DISPLAY_COOKIE_NAMES.forEach(expireCookie)
}

/** End the session on the server (revokes it and clears the HttpOnly cookie), then locally. */
export async function logout(): Promise<void> {
  try {
    await authFetch(`${getApiBaseUrl()}/api/v1/auth/logout`, { method: 'POST' })
  } catch {
    // Network failure: still forget the session locally.
  } finally {
    clearAuthSession()
  }
}

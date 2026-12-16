import { NextResponse } from 'next/server'
import type { NextRequest } from 'next/server'

/**
 * Navigation gate for workspace pages.
 *
 * This is a UX convenience only: the API authorizes every request itself (session
 * signature, session version, database role and admin MFA). The gate reads the HttpOnly
 * session cookie set by the API and never trusts display cookies such as the role
 * shown in the UI, so editing cookies or localStorage cannot open the admin workspace
 * in a way that returns data.
 */
const SESSION_COOKIE = 'aax_session'

const PUBLIC_PATHS = new Set([
  '/',
  '/auth/login',
  '/auth/signup',
  '/auth/admin-login',
  '/auth/forgotpassword',
  '/auth/forgot-password',
  '/auth/reset-password',
  '/auth/verify-email',
])

function isPublic(pathname: string) {
  if (PUBLIC_PATHS.has(pathname)) return true
  if (pathname.startsWith('/_next')) return true
  if (pathname.startsWith('/favicon')) return true
  if (pathname.startsWith('/public')) return true
  return false
}

type SessionClaims = { exp?: number; adm?: boolean }

function readClaims(token: string | undefined): SessionClaims | null {
  if (!token) return null
  try {
    const [, payload] = token.split('.')
    if (!payload) return null
    const normalized = payload.replace(/-/g, '+').replace(/_/g, '/')
    const padded = normalized.padEnd(normalized.length + ((4 - (normalized.length % 4)) % 4), '=')
    const claims = JSON.parse(atob(padded)) as SessionClaims
    if (!claims?.exp || claims.exp * 1000 <= Date.now()) return null
    return claims
  } catch {
    return null
  }
}

export function middleware(request: NextRequest) {
  const { pathname } = request.nextUrl
  if (isPublic(pathname)) return NextResponse.next()

  // Every page of the signed-in workspace. ('/backtest' does not cover '/backtest-report':
  // prefixes match whole path segments.)
  const protectedPrefixes = [
    '/dashboard', '/brokers', '/strategies', '/backtest', '/backtest-report', '/funded-backtest', '/funded-backtest-report',
    '/funded-history', '/backtest-history', '/reports', '/pricing', '/credits', '/billing', '/notifications',
    '/support-tickets', '/help', '/profile', '/myprofile', '/settings',
    '/live-trading', '/live-approval', '/broker', '/alerts', '/admin'
  ]
  const needsAuth = protectedPrefixes.some(p => pathname === p || pathname.startsWith(p + '/'))
  if (!needsAuth) return NextResponse.next()

  const claims = readClaims(request.cookies.get(SESSION_COOKIE)?.value)
  if (!claims) {
    const loginUrl = request.nextUrl.clone()
    loginUrl.pathname = pathname.startsWith('/admin') ? '/auth/admin-login' : '/auth/login'
    loginUrl.search = ''
    loginUrl.searchParams.set('redirect', pathname)
    return NextResponse.redirect(loginUrl)
  }

  // Only a session that completed admin MFA carries adm=true (signed by the API).
  const isAdminSession = claims.adm === true

  if (pathname.startsWith('/admin') && !isAdminSession) {
    const url = request.nextUrl.clone()
    url.pathname = '/dashboard'
    url.search = ''
    return NextResponse.redirect(url)
  }

  // Retired page: credit expense rules are managed from Admin Credits.
  if (pathname === '/admin/credit-rules' || pathname.startsWith('/admin/credit-rules/')) {
    const url = request.nextUrl.clone()
    url.pathname = '/admin/credits'
    url.search = '?rules=open'
    return NextResponse.redirect(url)
  }

  // Retired page: live safety settings now open as a dialog on Admin Live Trading.
  if (pathname === '/admin/live-settings' || pathname.startsWith('/admin/live-settings/')) {
    const url = request.nextUrl.clone()
    url.pathname = '/admin/live-trading'
    url.search = '?settings=open'
    return NextResponse.redirect(url)
  }

  // Keep admin users on admin workspace by default if they accidentally open user dashboard routes.
  if (isAdminSession && !pathname.startsWith('/admin')) {
    // Admins manage every user's Standard and Funded backtests in /admin/backtests (the user
    // history page only shows the signed-in account's own runs). Report pages stay reachable.
    if (pathname === '/backtest-history' || pathname.startsWith('/backtest-history/')) {
      const url = request.nextUrl.clone()
      url.pathname = '/admin/backtests'
      url.search = ''
      return NextResponse.redirect(url)
    }
    const userOnlyPrefixes = ['/dashboard', '/backtest', '/live-trading', '/profile', '/myprofile']
    if (userOnlyPrefixes.some(p => pathname === p || pathname.startsWith(p + '/'))) {
      const url = request.nextUrl.clone()
      url.pathname = '/admin/dashboard'
      url.search = ''
      return NextResponse.redirect(url)
    }
  }

  const response = NextResponse.next()
  // Signed-in pages are per-user: never keep them in shared or back/forward caches.
  response.headers.set('Cache-Control', 'no-store, max-age=0')
  return response
}

export const config = { matcher: ['/((?!api).*)'] }

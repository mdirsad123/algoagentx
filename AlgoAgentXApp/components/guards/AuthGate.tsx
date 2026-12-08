'use client'

import React, { useEffect, useMemo, useState } from 'react'
import { usePathname, useRouter } from 'next/navigation'
import { LoadingSkeleton } from '@/components/ui/loading-skeleton'
import { clearAuthSession } from '@/lib/auth/session'
import axiosInstance from '@/lib/axios'

type Props = {
  children: React.ReactNode
  requireAdmin?: boolean
}

type VerifiedSession = { role: 'admin' | 'user' }

// One server check shared by gates mounted in the same page load (re-checked after 30 s).
let cached: { at: number; promise: Promise<VerifiedSession | null> } | null = null

function verifySession(): Promise<VerifiedSession | null> {
  const now = Date.now()
  if (cached && now - cached.at < 30_000) return cached.promise
  const promise = axiosInstance
    .get('/api/v1/auth/me')
    .then((res) => ({ role: res.data?.user?.role === 'admin' ? 'admin' : 'user' }) as VerifiedSession)
    .catch(() => null)
  cached = { at: now, promise }
  return promise
}

/**
 * Client-side route gate. Roles come from the API (`/auth/me`), never from cookies or
 * localStorage, so editing those cannot unlock the admin workspace. The API enforces
 * authorization on every request regardless.
 */
export default function AuthGate({ children, requireAdmin = false }: Props) {
  const router = useRouter()
  const pathname = usePathname()
  const [ready, setReady] = useState(false)

  const loginRedirect = useMemo(() => {
    const target = pathname || (requireAdmin ? '/admin/dashboard' : '/dashboard')
    const loginPath = requireAdmin || target.startsWith('/admin') ? '/auth/admin-login' : '/auth/login'
    return `${loginPath}?redirect=${encodeURIComponent(target)}`
  }, [pathname, requireAdmin])

  useEffect(() => {
    let cancelled = false
    // The session cookie is HttpOnly, so only the API can say whether it is valid.
    verifySession().then((session) => {
      if (cancelled) return
      if (!session) {
        cached = null
        clearAuthSession()
        router.replace(loginRedirect)
        return
      }
      const isAdmin = session.role === 'admin'

      if (requireAdmin && !isAdmin) {
        router.replace('/dashboard')
        return
      }
      if (!requireAdmin && isAdmin && pathname && !pathname.startsWith('/admin')) {
        router.replace('/admin/dashboard')
        return
      }
      if (requireAdmin && pathname && !pathname.startsWith('/admin') && pathname !== '/auth/admin-login') {
        router.replace('/admin/dashboard')
        return
      }
      setReady(true)
    })
    return () => {
      cancelled = true
    }
  }, [loginRedirect, pathname, requireAdmin, router])

  if (!ready) {
    return (
      <div className="aax-app-bg flex min-h-screen items-center justify-center">
        <div className="space-y-4 text-center">
          <LoadingSkeleton className="mx-auto h-12 w-48 rounded" />
          <LoadingSkeleton className="mx-auto h-4 w-64 rounded" />
          <div className="flex justify-center">
            <LoadingSkeleton className="h-8 w-8 rounded-full animate-spin border-2 border-white/15 border-t-brand-violet" />
          </div>
        </div>
      </div>
    )
  }

  return <>{children}</>
}

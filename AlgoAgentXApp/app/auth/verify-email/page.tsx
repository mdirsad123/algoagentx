'use client'

import React, { useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { CheckCircle2, MailWarning } from 'lucide-react'
import axiosInstance from '@/lib/axios'
import AuthShell from '@/components/auth/AuthShell'
import { AlgoAgentXIcon } from '@/components/branding/AlgoAgentXLogo'

type State = 'verifying' | 'verified' | 'failed'

export default function VerifyEmailPage() {
  const [state, setState] = useState<State>('verifying')
  const [message, setMessage] = useState('')
  const started = useRef(false)

  useEffect(() => {
    if (started.current) return
    started.current = true
    const token = new URLSearchParams(window.location.search).get('token') || ''
    // Keep the one-time token out of browser history and Referer headers.
    window.history.replaceState(null, '', window.location.pathname)
    if (!token) {
      setState('failed')
      setMessage('This verification link is missing its token.')
      return
    }
    axiosInstance
      .post('/api/v1/auth/verify-email', { token })
      .then((res) => {
        setState('verified')
        setMessage(res.data?.message || 'Email verified. You can now sign in.')
      })
      .catch((error: any) => {
        const detail = error?.response?.data?.detail
        setState('failed')
        setMessage((typeof detail === 'string' && detail) || 'This verification link is invalid or has expired.')
      })
  }, [])

  return (
    <AuthShell>
      <div className="min-h-screen w-full flex items-center justify-center p-5 aax-auth-bg">
        <div className="w-full max-w-md rounded-3xl border border-white/[0.08] bg-navy-800/90 p-6 text-center shadow-elevated backdrop-blur-xl sm:p-8">
          <AlgoAgentXIcon alt="AlgoAgentX" size={48} className="mx-auto mb-4" />
          {state === 'verifying' && <p className="text-ink-secondary">Verifying your email…</p>}
          {state === 'verified' && (
            <>
              <CheckCircle2 className="mx-auto mb-3 h-10 w-10 text-emerald-300" />
              <h1 className="mb-2 text-2xl font-bold text-white">Email verified</h1>
              <p className="mb-6 text-sm text-ink-secondary">{message}</p>
              <Link href="/auth/login" className="inline-block rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet px-6 py-3 font-semibold text-white">Sign in</Link>
            </>
          )}
          {state === 'failed' && (
            <>
              <MailWarning className="mx-auto mb-3 h-10 w-10 text-amber-300" />
              <h1 className="mb-2 text-2xl font-bold text-white">Verification failed</h1>
              <p className="mb-6 text-sm text-ink-secondary">{message} Sign in to request a new verification email.</p>
              <Link href="/auth/login" className="inline-block rounded-xl border border-white/15 px-6 py-3 font-semibold text-white">Back to sign in</Link>
            </>
          )}
        </div>
      </div>
    </AuthShell>
  )
}

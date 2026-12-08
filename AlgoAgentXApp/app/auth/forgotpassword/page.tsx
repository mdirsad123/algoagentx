'use client'

import React, { useState } from 'react'
import { Mail, ArrowLeft } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import axiosInstance from '@/lib/axios'
import { useToast } from '@/components/shared/toast'
import AuthShell from '@/components/auth/AuthShell'
import { AlgoAgentXIcon } from '@/components/branding/AlgoAgentXLogo'

export default function ForgotPasswordPage() {
  const [email, setEmail] = useState('')
  const [loading, setLoading] = useState(false)
  const [message, setMessage] = useState('')
  const [devLink, setDevLink] = useState('')
  const { showToast } = useToast()

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    setLoading(true)
    setMessage('')
    setDevLink('')
    try {
      const res = await axiosInstance.post('/api/v1/auth/forgot-password', { email: email.trim().toLowerCase() })
      setMessage(res.data?.message || 'If this email exists, password reset instructions have been sent.')
      if (res.data?.dev_reset_link) setDevLink(res.data.dev_reset_link)
      showToast('Password reset request submitted.', 'success')
    } catch (error: any) {
      setMessage('If this email exists, password reset instructions have been sent.')
    } finally {
      setLoading(false)
    }
  }

  return (
    <AuthShell>
      <div className="min-h-screen w-full flex items-center justify-center p-5 aax-auth-bg">
        <div className="w-full max-w-md rounded-3xl border border-white/[0.08] bg-navy-800/90 p-6 shadow-elevated backdrop-blur-xl sm:p-8">
          <div className="mb-7 text-center">
            <AlgoAgentXIcon alt="AlgoAgentX" size={82} className="mx-auto mb-4 rounded-xl" />
            <h1 className="text-2xl font-bold text-white">Forgot Password</h1>
            <p className="mt-2 text-sm text-ink-secondary">Enter your email and we will send reset instructions.</p>
          </div>
          <form onSubmit={submit} className="space-y-5">
            <div>
              <label className="mb-2 block text-sm font-medium text-slate-200">Email Address</label>
              <div className="relative">
                <Mail className="pointer-events-none absolute left-4 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-muted" />
                <Input required type="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="your@email.com" className="h-12 w-full rounded-xl border-white/[0.12] bg-navy-950/60 pl-11 pr-4 text-white placeholder:text-ink-muted" />
              </div>
            </div>
            <Button disabled={loading} className="h-12 w-full rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet font-semibold text-white shadow-glow hover:brightness-110">{loading ? 'Sending…' : 'Send Reset Link'}</Button>
          </form>
          {message && <div className="mt-5 rounded-xl border border-emerald-400/25 bg-emerald-500/10 p-3 text-sm text-emerald-100">{message}</div>}
          {devLink && <a href={devLink} className="mt-3 block break-all rounded-xl border border-yellow-400/20 bg-yellow-500/10 p-3 text-xs text-yellow-100">Dev reset link: {devLink}</a>}
          <a href="/auth/login" className="mt-6 flex items-center justify-center gap-2 text-sm font-semibold text-violet-300 hover:text-white"><ArrowLeft size={16} /> Back to Login</a>
        </div>
      </div>
    </AuthShell>
  )
}

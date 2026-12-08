'use client'

import React, { useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import { Eye, EyeOff, Lock } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import axiosInstance from '@/lib/axios'
import { useToast } from '@/components/shared/toast'
import AuthShell from '@/components/auth/AuthShell'
import { AlgoAgentXIcon } from '@/components/branding/AlgoAgentXLogo'
import { newPasswordSchema } from '@/lib/auth/password-policy'

export default function ResetPasswordPage() {
  const router = useRouter()
  const { showToast } = useToast()

  const [token, setToken] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [showConfirm, setShowConfirm] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const searchParams = new URLSearchParams(window.location.search)
    setToken(searchParams.get('token') || '')
    // Keep the one-time token out of browser history and Referer headers.
    window.history.replaceState(null, '', window.location.pathname)
  }, [])

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    setError('')

    if (!token) return setError('Reset token is missing or invalid.')
    const policy = newPasswordSchema.safeParse(password)
    if (!policy.success) return setError(policy.error.issues[0]?.message || 'Password does not meet the requirements.')
    if (password !== confirm) return setError('Passwords do not match.')

    setLoading(true)

    try {
      await axiosInstance.post('/api/v1/auth/reset-password', {
        token,
        new_password: password,
      })

      showToast('Password reset successful. Please login.', 'success')
      router.push('/auth/login?reset=success')
    } catch (error: any) {
      setError(error?.response?.data?.detail || error?.message || 'Invalid or expired reset token.')
    } finally {
      setLoading(false)
    }
  }

  const inputClass =
    'h-12 w-full rounded-xl border-white/[0.12] bg-navy-950/60 pl-11 pr-12 text-white placeholder:text-ink-muted'

  return (
    <AuthShell>
      <div className="min-h-screen w-full flex items-center justify-center p-5 aax-auth-bg">
        <div className="w-full max-w-md rounded-3xl border border-white/[0.08] bg-navy-800/90 p-6 shadow-elevated backdrop-blur-xl sm:p-8">
          <div className="mb-7 text-center">
            <AlgoAgentXIcon alt="AlgoAgentX" size={82} className="mx-auto mb-4 rounded-xl" />

            <h1 className="text-2xl font-bold text-white">Reset Password</h1>
            <p className="mt-2 text-sm text-ink-secondary">
              Create a new secure password for your account.
            </p>
          </div>

          <form onSubmit={submit} className="space-y-5">
            <div>
              <label className="mb-2 block text-sm font-medium text-slate-200">
                New Password
              </label>

              <div className="relative">
                <Lock className="absolute left-4 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-muted" />

                <Input
                  type={showPassword ? 'text' : 'password'}
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                  placeholder="Minimum 8 characters"
                  className={inputClass}
                />

                <button
                  type="button"
                  onClick={() => setShowPassword(!showPassword)}
                  className="absolute right-4 top-1/2 -translate-y-1/2 text-violet-300"
                >
                  {showPassword ? <EyeOff size={18} /> : <Eye size={18} />}
                </button>
              </div>
            </div>

            <div>
              <label className="mb-2 block text-sm font-medium text-slate-200">
                Confirm Password
              </label>

              <div className="relative">
                <Lock className="absolute left-4 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-muted" />

                <Input
                  type={showConfirm ? 'text' : 'password'}
                  value={confirm}
                  onChange={(event) => setConfirm(event.target.value)}
                  placeholder="Confirm password"
                  className={inputClass}
                />

                <button
                  type="button"
                  onClick={() => setShowConfirm(!showConfirm)}
                  className="absolute right-4 top-1/2 -translate-y-1/2 text-violet-300"
                >
                  {showConfirm ? <EyeOff size={18} /> : <Eye size={18} />}
                </button>
              </div>
            </div>

            {error && (
              <div className="rounded-xl border border-red-400/20 bg-red-500/10 p-3 text-sm text-red-100">
                {error}
              </div>
            )}

            <Button
              disabled={loading}
              className="h-12 w-full rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet font-semibold text-white shadow-glow hover:brightness-110"
            >
              {loading ? 'Resetting…' : 'Reset Password'}
            </Button>
          </form>

          <a
            href="/auth/login"
            className="mt-6 block text-center text-sm font-semibold text-violet-300 hover:text-white"
          >
            Back to Login
          </a>
        </div>
      </div>
    </AuthShell>
  )
}
'use client'

import React, { useState } from 'react'
import { useRouter } from 'next/navigation'
import { Eye, EyeOff, Lock, Mail, Brain, Shield, TrendingUp, Info } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useForm } from 'react-hook-form'
import { z } from 'zod'
import { zodResolver } from '@hookform/resolvers/zod'
import axiosInstance from '@/lib/axios'
import { useToast } from '@/components/shared/toast'
import AuthShell from '@/components/auth/AuthShell'
import GoogleAuthButton from '@/components/auth/GoogleAuthButton'
import { setAuthSession } from '@/lib/auth/session'
import { ThreeDots } from 'react-loader-spinner'
import { AlgoAgentXIcon } from '@/components/branding/AlgoAgentXLogo'

const LoginSchema = z.object({
  email: z.string().email({ message: 'Please enter a valid email' }),
  password: z.string().min(6, { message: 'Password must be at least 6 characters' }),
})

type LoginFormValues = z.infer<typeof LoginSchema>

export default function LoginPage() {
  const router = useRouter()
  const [showPassword, setShowPassword] = useState(false)
  const [loading, setLoading] = useState(false)
  const [rememberMe, setRememberMe] = useState(false)
  const [unverifiedEmail, setUnverifiedEmail] = useState('')
  const [resending, setResending] = useState(false)
  const { showToast } = useToast()

  const form = useForm<LoginFormValues>({
    resolver: zodResolver(LoginSchema),
    defaultValues: { email: '', password: '' },
  })

  const onSubmit = async (values: LoginFormValues) => {
    try {
      setLoading(true)
      const response = await axiosInstance.post('/api/v1/auth/login', {
        email: values.email.trim().toLowerCase(),
        password: values.password,
        remember_me: rememberMe,
      })
      if (response.data?.requires_otp) {
        const otpSessionId = response.data?.otp_session_id
        if (!otpSessionId) {
          showToast('OTP session was not created. Please try again.', 'error')
          return
        }
        if (typeof window !== 'undefined') {
          window.sessionStorage.setItem('algoagentx_admin_otp_challenge', JSON.stringify({
            otp_session_id: otpSessionId,
            email: values.email.trim().toLowerCase(),
            remember_me: rememberMe,
            resend_cooldown_seconds: Number(response.data?.resend_cooldown_seconds || 60),
            created_at: Date.now(),
          }))
        }
        showToast(response.data?.message || 'OTP sent to admin email', 'success')
        router.push('/auth/admin-login?otp=1')
        return
      }

      // The session is an HttpOnly cookie set by the API; only display data is kept here.
      const { user, csrf_token } = response.data
      setAuthSession(user, { csrfToken: csrf_token, rememberMe })
      showToast('Login successful!', 'success')
      router.push(user.role === 'admin' ? '/admin/dashboard' : '/dashboard')
    } catch (error: any) {
      const detail = error?.response?.data?.detail
      if (detail && typeof detail === 'object' && detail.code === 'EMAIL_NOT_VERIFIED') {
        setUnverifiedEmail(values.email.trim().toLowerCase())
        showToast(detail.message || 'Please verify your email before signing in.', 'error')
        return
      }
      // error.message already carries the API's detail (string, object or 422 field list).
      showToast(error?.message || (typeof detail === 'string' && detail) || 'Invalid email or password', 'error')
    } finally {
      setLoading(false)
    }
  }

  const resendVerification = async () => {
    if (!unverifiedEmail) return
    try {
      setResending(true)
      const response = await axiosInstance.post('/api/v1/auth/resend-verification', { email: unverifiedEmail })
      showToast(response.data?.message || 'Verification email sent.', 'success')
    } catch (error: any) {
      showToast(error?.message || 'Could not send the verification email. Please try again later.', 'error')
    } finally {
      setResending(false)
    }
  }

  return (
    <AuthShell>
      <div className="min-h-screen w-full flex">
        <div className="hidden lg:flex lg:w-1/2 app-gradient-bg border-r border-white/[0.06] items-center justify-center p-12">
          <div className="text-center text-white">
            <div className="mb-8">
              <AlgoAgentXIcon alt="AlgoAgentX Logo" size={120} className="mx-auto mb-4 rounded-xl shadow-2xl" />
              <h1 className="text-3xl font-bold mb-2 gradient-text">AlgoAgentX</h1>
              <p className="text-ink-secondary text-lg">AI-Powered Trading Intelligence</p>
            </div>
            <div className="space-y-4 text-left max-w-sm">
              <div className="flex items-center gap-3"><Brain className="w-5 h-5 text-violet-300" /><span className="text-ink-secondary">Smart Algorithm Trading</span></div>
              <div className="flex items-center gap-3"><TrendingUp className="w-5 h-5 text-violet-300" /><span className="text-ink-secondary">Data-Driven Strategies</span></div>
              <div className="flex items-center gap-3"><Shield className="w-5 h-5 text-violet-300" /><span className="text-ink-secondary">Secure & Reliable</span></div>
            </div>
          </div>
        </div>

        <div className="w-full lg:w-1/2 flex items-center justify-center p-5 sm:p-8">
          <div className="w-full max-w-md rounded-3xl border border-white/[0.08] bg-navy-800/90 p-6 shadow-elevated backdrop-blur-xl sm:p-8">
            <div className="mb-6 flex items-center justify-center gap-2.5 lg:hidden">
              <AlgoAgentXIcon alt="" size={36} />
              <span className="text-lg font-bold tracking-tight text-white">AlgoAgentX</span>
            </div>
            <div className="mb-7 text-center">
              <h2 className="text-2xl font-bold text-white mb-2">Welcome Back</h2>
              <p className="text-sm text-ink-secondary">Sign in to your AlgoAgentX account</p>
            </div>

            {unverifiedEmail && (
              <div className="mb-5 rounded-xl border border-amber-300/30 bg-amber-500/10 p-4 text-sm text-amber-100">
                <p>Your email address is not verified yet. Open the link we emailed to <strong>{unverifiedEmail}</strong>, then sign in.</p>
                <button type="button" onClick={resendVerification} disabled={resending} className="mt-2 font-semibold text-amber-200 underline hover:text-white disabled:opacity-60">
                  {resending ? 'Sending…' : 'Resend verification email'}
                </button>
              </div>
            )}

            <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-5">
              <div>
                <label htmlFor="email" className="block text-sm font-medium text-slate-200 mb-2">Email Address</label>
                <div className="relative">
                  <Mail className="pointer-events-none absolute left-4 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-muted" />
                  <Input id="email" type="email" placeholder="your@email.com" className="h-12 w-full rounded-xl border-white/[0.12] bg-navy-950/60 pl-11 pr-4 text-white placeholder:text-ink-muted focus:border-brand-lavender/70 focus-visible:ring-brand-violet/30" {...form.register('email')} />
                </div>
                {form.formState.errors.email && <p className="mt-1 text-sm text-red-300">{form.formState.errors.email.message}</p>}
              </div>

              <div>
                <label htmlFor="password" className="block text-sm font-medium text-slate-200 mb-2">Password</label>
                <div className="relative">
                  <Lock className="pointer-events-none absolute left-4 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-muted" />
                  <Input id="password" type={showPassword ? 'text' : 'password'} placeholder="••••••••" className="h-12 w-full rounded-xl border-white/[0.12] bg-navy-950/60 pl-11 pr-12 text-white placeholder:text-ink-muted focus:border-brand-lavender/70 focus-visible:ring-brand-violet/30" {...form.register('password')} />
                  <button type="button" onClick={() => setShowPassword(!showPassword)} className="absolute right-4 top-1/2 -translate-y-1/2 text-violet-300 hover:text-white" aria-label="Toggle password visibility">
                    {showPassword ? <EyeOff size={18} /> : <Eye size={18} />}
                  </button>
                </div>
                {form.formState.errors.password && <p className="mt-1 text-sm text-red-300">{form.formState.errors.password.message}</p>}
              </div>

              <div className="flex items-center justify-between gap-3">
                <label className="group flex items-center gap-2 text-sm text-ink-secondary" title="Keep me signed in for longer on this device.">
                  <input id="remember-me" type="checkbox" checked={rememberMe} onChange={(e) => setRememberMe(e.target.checked)} className="h-4 w-4 rounded border-white/30 bg-navy-950 text-brand-violet focus:ring-brand-lavender" />
                  <span>Remember me</span>
                  <Info className="h-3.5 w-3.5 text-ink-muted" />
                </label>
                <a href="/auth/forgotpassword" className="text-sm font-medium text-violet-300 hover:text-white">Forgot password?</a>
              </div>

              <Button type="submit" disabled={loading} className="h-12 w-full rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet font-semibold text-white shadow-glow hover:brightness-110">
                {loading ? <ThreeDots color="#FFFFFF" height={20} width={40} /> : 'Sign In'}
              </Button>
            </form>

            <div className="my-6 flex items-center gap-3"><div className="h-px flex-1 bg-white/10" /><span className="text-[11px] font-semibold uppercase tracking-[0.2em] text-ink-muted">or continue with</span><div className="h-px flex-1 bg-white/10" /></div>
            <GoogleAuthButton rememberMe={rememberMe} />

            <div className="mt-7 text-center text-sm text-ink-secondary">Don't have an account? <a href="/auth/signup" className="font-semibold text-violet-300 hover:text-white">Sign up</a></div>
          </div>
        </div>
      </div>
    </AuthShell>
  )
}

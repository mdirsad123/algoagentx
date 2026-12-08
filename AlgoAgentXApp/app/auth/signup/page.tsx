'use client'

import React, { useState } from 'react'
import { useRouter } from 'next/navigation'
import { Eye, EyeOff, Lock, Mail, User, Phone, Brain, Shield, TrendingUp } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useForm } from 'react-hook-form'
import { z } from 'zod'
import { zodResolver } from '@hookform/resolvers/zod'
import { ThreeDots } from 'react-loader-spinner'
import axiosInstance from '@/lib/axios'
import { useToast } from '@/components/shared/toast'
import AuthShell from '@/components/auth/AuthShell'
import GoogleAuthButton from '@/components/auth/GoogleAuthButton'
import { AlgoAgentXIcon } from '@/components/branding/AlgoAgentXLogo'
import { newPasswordSchema } from '@/lib/auth/password-policy'

const SignupSchema = z.object({
  email: z.string().email({ message: 'Please enter a valid email' }),
  fullname: z.string().optional(),
  mobile: z.string().optional(),
  password: newPasswordSchema,
  confirmPassword: z.string().min(8, { message: 'Please confirm your password' }),
}).refine((data) => data.password === data.confirmPassword, { message: 'Passwords do not match', path: ['confirmPassword'] })

type SignupFormValues = z.infer<typeof SignupSchema>

function FieldIcon({ children }: { children: React.ReactNode }) {
  return <div className="pointer-events-none absolute left-4 top-1/2 -translate-y-1/2 text-ink-muted">{children}</div>
}

export default function SignupPage() {
  const router = useRouter()
  const [showPassword, setShowPassword] = useState(false)
  const [showConfirmPassword, setShowConfirmPassword] = useState(false)
  const [loading, setLoading] = useState(false)
  const { showToast } = useToast()
  const form = useForm<SignupFormValues>({ resolver: zodResolver(SignupSchema), defaultValues: { email: '', password: '', confirmPassword: '', fullname: '', mobile: '' } })

  const inputClass = 'h-12 w-full rounded-xl border-white/[0.12] bg-navy-950/60 pl-11 pr-4 text-white placeholder:text-ink-muted focus:border-brand-lavender/70 focus-visible:ring-brand-violet/30'

  const onSubmit = async (values: SignupFormValues) => {
    try {
      setLoading(true)
      const response = await axiosInstance.post('/api/v1/auth/signup', { email: values.email.trim().toLowerCase(), password: values.password, fullname: values.fullname, mobile: values.mobile })
      // No session yet. When the API requires email verification, the account must verify
      // before the first sign-in; otherwise the user can sign in straight away.
      const verificationRequired = response.data?.verification_required !== false
      showToast(
        response.data?.message || (verificationRequired ? 'Account created. Check your email to verify your address.' : 'Account created. You can now sign in.'),
        'success'
      )
      const devLink = response.data?.dev_verification_link
      if (verificationRequired && devLink && typeof window !== 'undefined') {
        window.location.assign(devLink)
        return
      }
      router.push(verificationRequired ? '/auth/login?verify=sent' : '/auth/login')
    } catch (error: any) {
      const detail = error?.response?.data?.detail
      showToast((typeof detail === 'string' && detail) || error?.message || 'An error occurred during signup', 'error')
    } finally {
      setLoading(false)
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
              <h2 className="text-2xl font-bold text-white mb-2">Create Your Account</h2>
              <p className="text-sm text-ink-secondary">Join AlgoAgentX and start trading smarter</p>
            </div>
            <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-4">
              <div><label className="block text-sm font-medium text-slate-200 mb-2">Full Name</label><div className="relative"><FieldIcon><User size={16} /></FieldIcon><Input placeholder="Your full name" className={inputClass} {...form.register('fullname')} /></div></div>
              <div><label className="block text-sm font-medium text-slate-200 mb-2">Mobile Number</label><div className="relative"><FieldIcon><Phone size={16} /></FieldIcon><Input placeholder="+91 98765 43210" className={inputClass} {...form.register('mobile')} /></div></div>
              <div><label className="block text-sm font-medium text-slate-200 mb-2">Email Address</label><div className="relative"><FieldIcon><Mail size={16} /></FieldIcon><Input type="email" placeholder="your@email.com" className={inputClass} {...form.register('email')} /></div>{form.formState.errors.email && <p className="mt-1 text-sm text-red-300">{form.formState.errors.email.message}</p>}</div>
              <div><label className="block text-sm font-medium text-slate-200 mb-2">Password</label><div className="relative"><FieldIcon><Lock size={16} /></FieldIcon><Input type={showPassword ? 'text' : 'password'} placeholder="Minimum 8 characters" className={`${inputClass} pr-12`} {...form.register('password')} /><button type="button" onClick={() => setShowPassword(!showPassword)} className="absolute right-4 top-1/2 -translate-y-1/2 text-violet-300 hover:text-white">{showPassword ? <EyeOff size={18} /> : <Eye size={18} />}</button></div>{form.formState.errors.password && <p className="mt-1 text-sm text-red-300">{form.formState.errors.password.message}</p>}</div>
              <div><label className="block text-sm font-medium text-slate-200 mb-2">Confirm Password</label><div className="relative"><FieldIcon><Lock size={16} /></FieldIcon><Input type={showConfirmPassword ? 'text' : 'password'} placeholder="Confirm password" className={`${inputClass} pr-12`} {...form.register('confirmPassword')} /><button type="button" onClick={() => setShowConfirmPassword(!showConfirmPassword)} className="absolute right-4 top-1/2 -translate-y-1/2 text-violet-300 hover:text-white">{showConfirmPassword ? <EyeOff size={18} /> : <Eye size={18} />}</button></div>{form.formState.errors.confirmPassword && <p className="mt-1 text-sm text-red-300">{form.formState.errors.confirmPassword.message}</p>}</div>
              <Button type="submit" disabled={loading} className="h-12 w-full rounded-xl bg-gradient-to-r from-brand-purple to-brand-violet font-semibold text-white shadow-glow hover:brightness-110">{loading ? <ThreeDots color="#FFFFFF" height={20} width={40} /> : 'Create Account'}</Button>
            </form>
            <div className="my-6 flex items-center gap-3"><div className="h-px flex-1 bg-white/10" /><span className="text-[11px] font-semibold uppercase tracking-[0.2em] text-ink-muted">or continue with</span><div className="h-px flex-1 bg-white/10" /></div>
            <GoogleAuthButton />
            <div className="mt-7 text-center text-sm text-ink-secondary">Already have an account? <a href="/auth/login" className="font-semibold text-violet-300 hover:text-white">Sign in</a></div>
          </div>
        </div>
      </div>
    </AuthShell>
  )
}

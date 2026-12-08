/** @type {import('next').NextConfig} */

const isDev = process.env.NODE_ENV !== 'production'

function originOf(value) {
  try {
    return value ? new URL(value).origin : ''
  } catch {
    return ''
  }
}

const apiOrigin = originOf(process.env.NEXT_PUBLIC_API_URL || process.env.NEXT_PUBLIC_API_SERVER || '')

// Third parties the app actually loads: Google Identity Services (sign-in) and Razorpay Checkout.
const GOOGLE = 'https://accounts.google.com'
const RAZORPAY = ['https://checkout.razorpay.com', 'https://api.razorpay.com', 'https://lumberjack.razorpay.com']

const csp = [
  "default-src 'self'",
  // Next.js injects inline bootstrap scripts; dev mode additionally needs eval for HMR.
  `script-src 'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ''} ${GOOGLE}/gsi/client https://checkout.razorpay.com`,
  `style-src 'self' 'unsafe-inline' ${GOOGLE}/gsi/style`,
  "img-src 'self' data: blob: https:",
  "font-src 'self' data:",
  `connect-src 'self' ${apiOrigin} ${GOOGLE}/gsi/ ${RAZORPAY.join(' ')}${isDev ? ' http://localhost:8000 http://127.0.0.1:8000 ws: wss:' : ''}`.replace(/\s+/g, ' '),
  `frame-src ${GOOGLE} ${RAZORPAY.join(' ')}`,
  "worker-src 'self' blob:",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join('; ')

const securityHeaders = [
  { key: 'Content-Security-Policy', value: csp },
  { key: 'Strict-Transport-Security', value: 'max-age=31536000; includeSubDomains' },
  { key: 'X-Frame-Options', value: 'DENY' },
  { key: 'X-Content-Type-Options', value: 'nosniff' },
  { key: 'Referrer-Policy', value: 'strict-origin-when-cross-origin' },
  { key: 'Permissions-Policy', value: 'camera=(), microphone=(), geolocation=(), payment=(self "https://checkout.razorpay.com")' },
  // Google sign-in popups need to talk back to this window.
  { key: 'Cross-Origin-Opener-Policy', value: 'same-origin-allow-popups' },
]

const nextConfig = {
  poweredByHeader: false,
  // Optional separate output dir (lets a verification build run beside another build).
  distDir: process.env.NEXT_DIST_DIR || '.next',
  eslint: {
    // The project does not ship a stable eslint config yet. Keep production build focused on compile + tsc.
    ignoreDuringBuilds: true,
  },
  typescript: {
    // tsc --noEmit is used as the production type gate. This avoids the Next checker hanging on duplicated legacy trees.
    ignoreBuildErrors: true,
  },
  async headers() {
    return [
      { source: '/:path*', headers: securityHeaders },
      {
        // One-time tokens arrive in these URLs: never cache the pages or leak the URL.
        source: '/auth/:path*',
        headers: [
          { key: 'Cache-Control', value: 'no-store, max-age=0' },
          { key: 'Referrer-Policy', value: 'no-referrer' },
        ],
      },
    ]
  },
}

export default nextConfig

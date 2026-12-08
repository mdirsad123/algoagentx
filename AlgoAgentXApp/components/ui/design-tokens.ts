// Design Tokens for AlgoAgentX
// This file contains all design tokens used throughout the application

export const colors = {
  // AlgoAgentX brand scale (purple -> lavender). 600 = primary purple #7C3AED.
  primary: {
    50: '#f5f3ff',
    100: '#ede9fe',
    200: '#ddd6fe',
    300: '#c4b5fd',
    400: '#a78bfa', // lavender
    500: '#8b5cf6', // secondary purple
    600: '#7c3aed', // primary purple
    700: '#6d28d9',
    800: '#5b21b6',
    900: '#4c1d95',
  },

  // Highlight accent used sparingly for gradients.
  highlight: '#c084fc',

  // Semantic Colors
  success: {
    50: '#f0fdf4',
    100: '#dcfce7',
    200: '#bbf7d0',
    300: '#86efac',
    400: '#4ade80',
    500: '#22c55e',
    600: '#16a34a',
    700: '#15803d',
    800: '#166534',
    900: '#14532d',
  },

  warning: {
    50: '#fffbeb',
    100: '#fef3c7',
    200: '#fde68a',
    300: '#fcd34d',
    400: '#fbbf24',
    500: '#f59e0b',
    600: '#d97706',
    700: '#b45309',
    800: '#92400e',
    900: '#78350f',
  },

  danger: {
    50: '#fef2f2',
    100: '#fee2e2',
    200: '#fecaca',
    300: '#fca5a5',
    400: '#f87171',
    500: '#ef4444',
    600: '#dc2626',
    700: '#b91c1c',
    800: '#991b1b',
    900: '#7f1d1d',
  },

  info: {
    50: '#eff6ff',
    100: '#dbeafe',
    200: '#bfdbfe',
    300: '#93c5fd',
    400: '#60a5fa',
    500: '#3b82f6',
    600: '#2563eb',
    700: '#1d4ed8',
    800: '#1e40af',
    900: '#1e3a8a',
  },

  // Navy neutral scale (surfaces) and text tones.
  neutral: {
    0: '#ffffff',
    5: '#f8fafc',
    10: '#f1f5f9',
    25: '#e2e8f0',
    50: '#f8fafc',
    100: '#f1f5f9',
    200: '#e2e8f0',
    300: '#aab3c5',
    400: '#8490a7',
    500: '#5d6884',
    600: '#26304d',
    700: '#1c2540',
    800: '#141b30',
    900: '#090d1b',
  },

  // Application surfaces (dark navy theme)
  dark: {
    background: '#090D1B',
    sidebar: '#0D1224',
    topbar: '#10162A',
    surface: '#141B30',
    'surface-2': '#1C2540',
    'surface-3': '#26304D',
    border: 'rgba(196, 181, 253, 0.12)',
    'border-strong': 'rgba(196, 181, 253, 0.22)',
    'text-primary': '#F8FAFC',
    'text-secondary': '#AAB3C5',
    'text-muted': '#8490A7',
    accent: '#7C3AED',
  },

  // Functional colors
  border: 'rgba(196, 181, 253, 0.12)',
  background: '#090D1B',
  foreground: '#F8FAFC',
  muted: '#8490A7',
  accent: '#1C2540',
  ring: '#A78BFA',
  input: 'rgba(196, 181, 253, 0.16)',
};

/** Ordered series palette for charts (recharts etc.). */
export const chartColors = {
  series: ['#A78BFA', '#38BDF8', '#34D399', '#FBBF24', '#F472B6', '#818CF8'],
  equity: '#A78BFA',
  equityFill: 'rgba(139, 92, 246, 0.22)',
  drawdown: '#FB7185',
  drawdownFill: 'rgba(244, 63, 94, 0.18)',
  profit: '#34D399',
  loss: '#F87171',
  grid: 'rgba(148, 163, 184, 0.12)',
  axis: '#8490A7',
  tooltipBg: '#1C2540',
  tooltipBorder: 'rgba(196, 181, 253, 0.22)',
};

export const spacing = {
  1: '4px',
  2: '8px',
  3: '12px',
  4: '16px',
  5: '20px',
  6: '24px',
  8: '32px',
  10: '40px',
  12: '48px',
  16: '64px',
  20: '80px',
  24: '96px',
  32: '128px',
  40: '160px',
  48: '192px',
  64: '256px',
};

export const borderRadius = {
  sm: '6px',
  md: '8px',
  lg: '12px',
  xl: '16px',
  '2xl': '20px',
  '3xl': '24px',
  full: '9999px',
};

export const shadows = {
  sm: '0 1px 2px 0 rgba(2, 6, 23, 0.4)',
  md: '0 6px 16px -8px rgba(2, 6, 23, 0.6)',
  lg: '0 12px 32px -12px rgba(2, 6, 23, 0.65)',
  xl: '0 24px 48px -16px rgba(2, 6, 23, 0.75)',
  '2xl': '0 32px 64px -20px rgba(2, 6, 23, 0.85)',
  glow: '0 8px 24px -8px rgba(124, 58, 237, 0.55)',
  inner: 'inset 0 2px 4px 0 rgba(0, 0, 0, 0.06)',
  none: 'none',
};

export const typography = {
  fontFamily: {
    sans: 'Inter, system-ui, -apple-system, Segoe UI, Roboto, Ubuntu, Cantarell, Noto Sans, sans-serif',
    mono: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace',
  },
  
  fontSize: {
    xs: ['12px', { lineHeight: '16px' }],
    sm: ['14px', { lineHeight: '20px' }],
    base: ['16px', { lineHeight: '24px' }],
    lg: ['18px', { lineHeight: '28px' }],
    xl: ['20px', { lineHeight: '28px' }],
    '2xl': ['24px', { lineHeight: '32px' }],
    '3xl': ['30px', { lineHeight: '36px' }],
    '4xl': ['36px', { lineHeight: '40px' }],
    '5xl': ['48px', { lineHeight: '1' }],
    '6xl': ['60px', { lineHeight: '1' }],
    '7xl': ['72px', { lineHeight: '1' }],
    '8xl': ['96px', { lineHeight: '1' }],
    '9xl': ['128px', { lineHeight: '1' }],
  },

  fontWeight: {
    light: '300',
    normal: '400',
    medium: '500',
    semibold: '600',
    bold: '700',
    extrabold: '800',
    black: '900',
  },

  letterSpacing: {
    tighter: '-0.05em',
    tight: '-0.025em',
    normal: '0',
    wide: '0.025em',
    wider: '0.05em',
    widest: '0.1em',
  },
};

export const transitions = {
  duration: {
    75: '75ms',
    100: '100ms',
    150: '150ms',
    200: '200ms',
    300: '300ms',
    500: '500ms',
    700: '700ms',
    1000: '1000ms',
  },

  ease: {
    linear: 'linear',
    in: 'cubic-bezier(0.4, 0, 1, 1)',
    out: 'cubic-bezier(0, 0, 0.2, 1)',
    'in-out': 'cubic-bezier(0.4, 0, 0.2, 1)',
  },
};

export const zIndex = {
  auto: 'auto',
  base: '0',
  docked: '10',
  dropdown: '1000',
  sticky: '1100',
  banner: '1200',
  overlay: '1300',
  modal: '1400',
  popover: '1500',
  skipLink: '1600',
  toast: '1700',
  tooltip: '1800',
};

// Utility functions for generating CSS-in-JS styles
export const getSpacing = (value: keyof typeof spacing) => spacing[value];
export const getBorderRadius = (value: keyof typeof borderRadius) => borderRadius[value];
export const getShadow = (value: keyof typeof shadows) => shadows[value];
export const getColor = (color: 'primary' | 'success' | 'warning' | 'danger' | 'info', shade: keyof typeof colors.primary) => colors[color][shade];

// CSS Custom Properties for Tailwind integration
export const cssCustomProperties = {
  '--primary-50': colors.primary[50],
  '--primary-100': colors.primary[100],
  '--primary-200': colors.primary[200],
  '--primary-300': colors.primary[300],
  '--primary-400': colors.primary[400],
  '--primary-500': colors.primary[500],
  '--primary-600': colors.primary[600],
  '--primary-700': colors.primary[700],
  '--primary-800': colors.primary[800],
  '--primary-900': colors.primary[900],

  '--success-50': colors.success[50],
  '--success-100': colors.success[100],
  '--success-200': colors.success[200],
  '--success-300': colors.success[300],
  '--success-400': colors.success[400],
  '--success-500': colors.success[500],
  '--success-600': colors.success[600],
  '--success-700': colors.success[700],
  '--success-800': colors.success[800],
  '--success-900': colors.success[900],

  '--warning-50': colors.warning[50],
  '--warning-100': colors.warning[100],
  '--warning-200': colors.warning[200],
  '--warning-300': colors.warning[300],
  '--warning-400': colors.warning[400],
  '--warning-500': colors.warning[500],
  '--warning-600': colors.warning[600],
  '--warning-700': colors.warning[700],
  '--warning-800': colors.warning[800],
  '--warning-900': colors.warning[900],

  '--danger-50': colors.danger[50],
  '--danger-100': colors.danger[100],
  '--danger-200': colors.danger[200],
  '--danger-300': colors.danger[300],
  '--danger-400': colors.danger[400],
  '--danger-500': colors.danger[500],
  '--danger-600': colors.danger[600],
  '--danger-700': colors.danger[700],
  '--danger-800': colors.danger[800],
  '--danger-900': colors.danger[900],

  '--neutral-0': colors.neutral[0],
  '--neutral-5': colors.neutral[5],
  '--neutral-10': colors.neutral[10],
  '--neutral-25': colors.neutral[25],
  '--neutral-50': colors.neutral[50],
  '--neutral-100': colors.neutral[100],
  '--neutral-200': colors.neutral[200],
  '--neutral-300': colors.neutral[300],
  '--neutral-400': colors.neutral[400],
  '--neutral-500': colors.neutral[500],
  '--neutral-600': colors.neutral[600],
  '--neutral-700': colors.neutral[700],
  '--neutral-800': colors.neutral[800],
  '--neutral-900': colors.neutral[900],
  // NOTE: functional theme variables (--border, --background, --ring ...) are owned by
  // app/globals.css and must not be overridden inline here.
};
"use client";

import Link from "next/link";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  ArrowRight,
  BarChart3,
  Check,
  ChevronDown,
  Clock,
  Coins,
  Database,
  FileBarChart,
  Layers,
  LineChart,
  Lock,
  Menu,
  PlayCircle,
  Settings2,
  ShieldCheck,
  SlidersHorizontal,
  Users,
  WalletCards,
  X,
} from "lucide-react";

import CouponAnnouncementBar from "@/components/common/CouponAnnouncementBar";
import { landingApi, type LandingStats } from "@/lib/api/landing";
import type { SubscriptionPlan, SubscriptionPlansGrouped } from "@/lib/api/subscriptions";
import { cn } from "@/lib/utils";
import {
  BacktestGallery,
  HeroBackdropLines,
  HeroMarketVisual,
  MarketCategoryCards,
  StrategyPreviewCards,
  useRevealOnScroll,
} from "@/components/landing/LandingVisuals";
import { AlgoAgentXIcon } from '@/components/branding/AlgoAgentXLogo'

/* -------------------------------------------------------------------------- */
/* Static content                                                             */
/* -------------------------------------------------------------------------- */

const NAV_ITEMS = [
  { label: "Features", href: "#features" },
  { label: "Markets", href: "#markets" },
  { label: "Backtesting", href: "#backtesting" },
  { label: "Pricing", href: "#pricing" },
  { label: "FAQ", href: "#faq" },
];

const FEATURES = [
  {
    icon: Layers,
    title: "Strategy Library",
    description: "Choose from published, admin-verified strategies or request a custom strategy built around your own rules.",
  },
  {
    icon: BarChart3,
    title: "Backtesting Engine",
    description: "Replay strategies on historical candles with configurable capital, risk per trade, stop-loss and reward-to-risk.",
  },
  {
    icon: LineChart,
    title: "Performance Analytics",
    description: "Net profit, win rate, profit factor, Sharpe, Sortino, expectancy and maximum drawdown for every run.",
  },
  {
    icon: FileBarChart,
    title: "Detailed Reports",
    description: "Equity curve, trade-by-trade history and a professional summary saved to your backtest history.",
  },
  {
    icon: Database,
    title: "Historical Market Data",
    description: "Curated, regularly synchronised candle data across the instruments and timeframes listed below.",
  },
  {
    icon: Coins,
    title: "Credits & Subscriptions",
    description: "Transparent credit-based usage. Start free, then add a monthly or yearly plan with included credits.",
  },
];

const STEPS = [
  { icon: Layers, title: "Select a strategy", description: "Pick a strategy from the library or one of your own approved strategies." },
  { icon: SlidersHorizontal, title: "Configure the backtest", description: "Set instrument, timeframe, date range, capital and risk parameters." },
  { icon: PlayCircle, title: "Run the test", description: "The engine processes historical candles and records every simulated trade." },
  { icon: BarChart3, title: "Analyze the results", description: "Review the report, equity curve, drawdown and trade log before deciding." },
];

const FAQS = [
  {
    q: "What is backtesting and why should I do it?",
    a: "Backtesting runs a strategy's rules against historical market data to show how it would have behaved. It helps you understand win rate, drawdown and risk before any capital is involved. Past performance does not guarantee future results.",
  },
  {
    q: "Which strategies can I backtest?",
    a: "Any strategy published in the strategy library, plus your own strategies once they have passed verification. You can also submit a custom strategy request from your dashboard.",
  },
  {
    q: "Which markets and timeframes are supported?",
    a: "The Supported Markets section lists the instruments and timeframes currently enabled for backtesting. The list is maintained by the platform team and reflects live configuration.",
  },
  {
    q: "How do credits work?",
    a: "Each backtest consumes credits based on its size, such as timeframe and date range. The exact cost is shown before you run a test. Subscription plans include credits, and top-ups are available from the Credits page.",
  },
  {
    q: "What is the difference between Free, Monthly and Yearly plans?",
    a: "The Free plan lets you explore the platform. Monthly and Yearly plans include more credits and higher limits. Current prices and included credits are shown in the Pricing section above.",
  },
  {
    q: "Is broker integration or live trading available to every account?",
    a: "No. Broker integration and live trading are restricted features, enabled only for eligible accounts that are individually authorized by an administrator. They are not part of standard plans.",
  },
];

/* -------------------------------------------------------------------------- */
/* Illustrative sample data (deterministic so server and client render match) */
/* -------------------------------------------------------------------------- */

function buildSampleEquity(points = 72) {
  let seed = 20240917;
  const rand = () => {
    seed = (seed * 1664525 + 1013904223) % 4294967296;
    return seed / 4294967296;
  };
  const series: number[] = [];
  let value = 100000;
  for (let i = 0; i < points; i += 1) {
    const drift = 0.0042;
    const shock = (rand() - 0.47) * 0.028;
    value = value * (1 + drift * 0.5 + shock);
    series.push(Math.round(value));
  }
  return series;
}

const SAMPLE_EQUITY = buildSampleEquity();
const SAMPLE_DRAWDOWN = (() => {
  let peak = SAMPLE_EQUITY[0];
  return SAMPLE_EQUITY.map((v) => {
    peak = Math.max(peak, v);
    return ((v - peak) / peak) * 100;
  });
})();
const SAMPLE_RETURN = ((SAMPLE_EQUITY[SAMPLE_EQUITY.length - 1] - SAMPLE_EQUITY[0]) / SAMPLE_EQUITY[0]) * 100;
const SAMPLE_MAX_DD = Math.min(...SAMPLE_DRAWDOWN);

const SAMPLE_TRADES = [
  { side: "BUY", entry: "1,942.10", exit: "1,951.85", pnl: "+487.50", win: true },
  { side: "SELL", entry: "1,958.40", exit: "1,962.10", pnl: "-185.00", win: false },
  { side: "BUY", entry: "1,949.75", exit: "1,963.20", pnl: "+672.50", win: true },
  { side: "SELL", entry: "1,971.30", exit: "1,960.05", pnl: "+562.50", win: true },
];

/* -------------------------------------------------------------------------- */
/* Helpers                                                                    */
/* -------------------------------------------------------------------------- */

const formatCount = (value: number) => new Intl.NumberFormat("en-US").format(value);

function planPrice(plan: SubscriptionPlan): string {
  const usd = Number(plan.price_usd || 0);
  const inr = Number(plan.price_inr || 0);
  if (usd <= 0 && inr <= 0) return "Free";
  if (usd > 0) {
    return new Intl.NumberFormat("en-US", {
      style: "currency",
      currency: "USD",
      maximumFractionDigits: usd % 1 === 0 ? 0 : 2,
    }).format(usd);
  }
  return new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 0 }).format(inr);
}

function planName(code: string) {
  const c = code.replace(/_/g, " ").toLowerCase();
  return c.charAt(0).toUpperCase() + c.slice(1);
}

function planHighlights(plan: SubscriptionPlan): string[] {
  const f = (plan.features || {}) as Record<string, unknown>;
  const num = (...keys: string[]) => {
    for (const k of keys) {
      const n = Number(f[k]);
      if (f[k] !== undefined && f[k] !== null && Number.isFinite(n)) return n;
    }
    return null;
  };
  const bool = (...keys: string[]) => keys.some((k) => f[k] === true);
  const out: string[] = [];
  const daily = num("daily_backtests", "backtests_per_day", "daily_backtest_limit");
  const unlimited = (n: number) => n < 0 || n >= 99999;
  if (daily !== null && daily !== 0) out.push(unlimited(daily) ? "Unlimited daily backtests" : `${formatCount(daily)} backtests per day`);
  const range = num("max_date_range_days", "date_range_days");
  if (range !== null && range !== 0) out.push(unlimited(range) ? "Unlimited history range per test" : `Up to ${formatCount(range)} days of history per test`);
  if (bool("export_results", "exports_enabled")) out.push("Export backtest results");
  if (bool("advanced_strategies", "advanced_strategy_access")) out.push("Advanced strategy access");
  if (bool("priority_support")) out.push("Priority support");
  return out.slice(0, 4);
}

function linePath(values: number[], width: number, height: number, pad = 4) {
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  return values
    .map((v, i) => {
      const x = (i / (values.length - 1)) * width;
      const y = pad + (1 - (v - min) / span) * (height - pad * 2);
      return `${i === 0 ? "M" : "L"}${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(" ");
}

/* -------------------------------------------------------------------------- */
/* Small presentational pieces                                                */
/* -------------------------------------------------------------------------- */

function Eyebrow({ children }: { children: ReactNode }) {
  return (
    <span className="inline-flex items-center rounded-full border border-violet-400/20 bg-violet-500/10 px-3 py-1 text-xs font-semibold uppercase tracking-wider text-violet-200">
      {children}
    </span>
  );
}

function SectionHeading({ eyebrow, title, description, center = false }: { eyebrow: string; title: string; description?: string; center?: boolean }) {
  return (
    <div className={cn("max-w-2xl", center && "mx-auto text-center")}>
      <Eyebrow>{eyebrow}</Eyebrow>
      <h2 className="mt-4 text-balance text-3xl font-bold tracking-tight text-white sm:text-4xl">{title}</h2>
      {description ? <p className="mt-4 text-base leading-7 text-ink-secondary">{description}</p> : null}
    </div>
  );
}

function SampleTag() {
  return (
    <span className="inline-flex items-center rounded-md border border-amber-300/25 bg-amber-300/10 px-2 py-0.5 text-[11px] font-medium text-amber-200">
      Illustrative sample data
    </span>
  );
}

function EquityChart({ height = 160, className }: { height?: number; className?: string }) {
  const w = 600;
  const path = linePath(SAMPLE_EQUITY, w, height);
  return (
    <svg viewBox={`0 0 ${w} ${height}`} preserveAspectRatio="none" className={cn("block w-full", className)} style={{ height }} role="img" aria-label="Illustrative equity curve">
      <defs>
        <linearGradient id="eq-fill" x1="0" x2="0" y1="0" y2="1">
          <stop offset="0%" stopColor="rgb(139 92 246)" stopOpacity="0.35" />
          <stop offset="100%" stopColor="rgb(139 92 246)" stopOpacity="0" />
        </linearGradient>
      </defs>
      {[0.25, 0.5, 0.75].map((t) => (
        <line key={t} x1="0" x2={w} y1={height * t} y2={height * t} stroke="rgba(148,163,184,0.12)" strokeDasharray="4 6" vectorEffect="non-scaling-stroke" />
      ))}
      <path d={`${path} L${w},${height} L0,${height} Z`} fill="url(#eq-fill)" />
      <path d={path} fill="none" stroke="rgb(167 139 250)" strokeWidth="2" vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
    </svg>
  );
}

function DrawdownChart({ height = 90 }: { height?: number }) {
  const w = 600;
  const min = Math.min(...SAMPLE_DRAWDOWN) || -1;
  const path = SAMPLE_DRAWDOWN.map((v, i) => {
    const x = (i / (SAMPLE_DRAWDOWN.length - 1)) * w;
    const y = (v / min) * (height - 4);
    return `${i === 0 ? "M" : "L"}${x.toFixed(2)},${y.toFixed(2)}`;
  }).join(" ");
  return (
    <svg viewBox={`0 0 ${w} ${height}`} preserveAspectRatio="none" className="block w-full" style={{ height }} role="img" aria-label="Illustrative drawdown chart">
      <line x1="0" x2={w} y1="0.5" y2="0.5" stroke="rgba(148,163,184,0.25)" vectorEffect="non-scaling-stroke" />
      <path d={`${path} L${w},0 L0,0 Z`} fill="rgba(244,63,94,0.18)" />
      <path d={path} fill="none" stroke="rgb(251 113 133)" strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

type BillingView = "MONTHLY" | "YEARLY";

export default function LandingPage() {
  const [menuOpen, setMenuOpen] = useState(false);
  const [stats, setStats] = useState<LandingStats | null>(null);
  const [plans, setPlans] = useState<SubscriptionPlansGrouped | null>(null);
  const [plansLoading, setPlansLoading] = useState(true);
  const [plansError, setPlansError] = useState(false);
  const [billing, setBilling] = useState<BillingView>("MONTHLY");

  useEffect(() => {
    let cancelled = false;
    landingApi
      .getStats()
      .then((data) => !cancelled && setStats(data))
      .catch(() => !cancelled && setStats(null));
    landingApi
      .getPlans()
      .then((data) => {
        if (cancelled) return;
        setPlans(data);
        setPlansError(false);
      })
      .catch(() => !cancelled && setPlansError(true))
      .finally(() => !cancelled && setPlansLoading(false));
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!menuOpen) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setMenuOpen(false);
    const onResize = () => window.innerWidth >= 1024 && setMenuOpen(false);
    window.addEventListener("keydown", onKey);
    window.addEventListener("resize", onResize);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", onResize);
    };
  }, [menuOpen]);

  // Only real, non-zero values are shown; unavailable (null) metrics are hidden.
  const statItems = useMemo(() => {
    if (!stats) return [];
    const items: Array<{ label: string; value: number; icon: typeof Users }> = [];
    if (stats.completed_backtests) items.push({ label: "Completed backtests", value: stats.completed_backtests, icon: BarChart3 });
    if (stats.library_strategies) items.push({ label: "Strategies in library", value: stats.library_strategies, icon: Layers });
    if (stats.instruments.length) items.push({ label: "Instruments supported", value: stats.instruments.length, icon: LineChart });
    if (stats.timeframes.length) items.push({ label: "Timeframes available", value: stats.timeframes.length, icon: Clock });
    // User count is only a meaningful public figure once it is substantial.
    if (stats.total_users && stats.total_users >= 100) items.push({ label: "Registered traders", value: stats.total_users, icon: Users });
    return items.length >= 2 ? items.slice(0, 4) : [];
  }, [stats]);

  const instrumentGroups = useMemo(() => {
    const groups = new Map<string, LandingStats["instruments"]>();
    for (const inst of stats?.instruments || []) {
      const key = (inst.asset_class || "Other")
        .replace(/_/g, " ")
        .toLowerCase()
        .replace(/\b\w/g, (c) => c.toUpperCase());
      groups.set(key, [...(groups.get(key) || []), inst]);
    }
    return Array.from(groups.entries());
  }, [stats]);

  // Hero labels come from the real backtest instrument / timeframe configuration only.
  const configuredSymbols = useMemo(() => (stats?.instruments || []).map((i) => i.symbol).filter(Boolean), [stats]);
  const configuredTimeframes = useMemo(() => (stats?.timeframes || []).map((t) => t.label || t.code).filter(Boolean) as string[], [stats]);
  const heroSymbol = useMemo(() => {
    const preferred = ["XAUUSD", "NAS100", "BTCUSD"].find((s) => configuredSymbols.includes(s));
    return preferred || configuredSymbols[0] || "Sample instrument";
  }, [configuredSymbols]);
  const heroTimeframe = useMemo(() => {
    const tf = (stats?.timeframes || []).find((t) => /^(15m|m15)$/i.test(t.code));
    return tf ? tf.label || tf.code : configuredTimeframes[0] || "Sample timeframe";
  }, [stats, configuredTimeframes]);
  const revealRef = useRevealOnScroll<HTMLElement>();

  const freePlans = useMemo(() => (plans?.free || []).slice(0, 1), [plans]);
  const paidPlans = useMemo(() => {
    const list = (billing === "MONTHLY" ? plans?.monthly : plans?.yearly) || [];
    return list.filter((p) => p.code !== "FREE");
  }, [plans, billing]);
  const hasYearly = (plans?.yearly || []).some((p) => p.code !== "FREE");
  const visiblePlans = [...freePlans, ...paidPlans];
  const featuredKey = paidPlans.length ? paidPlans[Math.min(1, paidPlans.length - 1)].plan_key : null;

  return (
    <div className="min-h-screen overflow-x-hidden bg-navy-950 text-slate-200 antialiased">
      {/* Background */}
      <div aria-hidden className="pointer-events-none fixed inset-0 -z-0">
        <div className="absolute inset-x-0 top-0 h-[720px] bg-[radial-gradient(60%_55%_at_50%_0%,rgba(124,58,237,0.22),transparent_70%)]" />
        <div className="absolute inset-0 bg-[linear-gradient(rgba(148,163,184,0.05)_1px,transparent_1px),linear-gradient(90deg,rgba(148,163,184,0.05)_1px,transparent_1px)] bg-[size:64px_64px] [mask-image:radial-gradient(ellipse_at_top,black_20%,transparent_70%)]" />
      </div>

      {/* Header: sticky (not fixed) so the announcement bar never overlaps content */}
      <header className="sticky top-0 z-50 border-b border-white/[0.06] bg-navy-950/85 backdrop-blur-xl">
        <CouponAnnouncementBar />
        <div className="mx-auto flex h-16 max-w-7xl items-center justify-between gap-4 px-4 sm:px-6 lg:px-8">
          <Link href="/" className="flex shrink-0 items-center gap-2.5" aria-label="AlgoAgentX home">
            <AlgoAgentXIcon alt="" size={36} className="h-9 w-9 shadow-lg shadow-violet-900/40" />
            <span className="text-base font-bold tracking-tight text-white sm:text-lg">AlgoAgentX</span>
          </Link>

          <nav className="hidden items-center gap-8 text-sm font-medium text-ink-secondary lg:flex" aria-label="Main">
            {NAV_ITEMS.map((item) => (
              <a key={item.href} href={item.href} className="transition-colors hover:text-white">
                {item.label}
              </a>
            ))}
          </nav>

          <div className="flex items-center gap-2">
            <Link href="/login" className="hidden h-10 items-center rounded-lg px-4 text-sm font-medium text-slate-300 transition-colors hover:bg-white/5 hover:text-white sm:inline-flex">
              Sign In
            </Link>
            <Link href="/register" className="hidden h-10 items-center rounded-lg bg-brand-purple px-4 text-sm font-semibold text-white shadow-sm transition-colors hover:bg-brand-violet sm:inline-flex">
              Get Started
            </Link>
            <button
              type="button"
              onClick={() => setMenuOpen((v) => !v)}
              className="inline-flex h-10 w-10 items-center justify-center rounded-lg border border-white/10 text-slate-200 transition-colors hover:bg-white/5 lg:hidden"
              aria-expanded={menuOpen}
              aria-controls="mobile-menu"
              aria-label={menuOpen ? "Close menu" : "Open menu"}
            >
              {menuOpen ? <X className="h-5 w-5" /> : <Menu className="h-5 w-5" />}
            </button>
          </div>
        </div>

        {menuOpen ? (
          <div id="mobile-menu" className="border-t border-white/[0.06] bg-navy-950 lg:hidden">
            <nav className="mx-auto flex max-w-7xl flex-col px-4 py-3 sm:px-6" aria-label="Mobile">
              {NAV_ITEMS.map((item) => (
                <a key={item.href} href={item.href} onClick={() => setMenuOpen(false)} className="rounded-lg px-3 py-3 text-base font-medium text-slate-300 hover:bg-white/5 hover:text-white">
                  {item.label}
                </a>
              ))}
              <div className="mt-3 grid grid-cols-2 gap-2 border-t border-white/[0.06] pt-4">
                <Link href="/login" className="inline-flex h-11 items-center justify-center rounded-lg border border-white/10 text-sm font-medium text-white hover:bg-white/5">
                  Sign In
                </Link>
                <Link href="/register" className="inline-flex h-11 items-center justify-center rounded-lg bg-brand-purple text-sm font-semibold text-white hover:bg-brand-violet">
                  Get Started
                </Link>
              </div>
            </nav>
          </div>
        ) : null}
      </header>

      <main ref={revealRef} className="relative z-10">
        {/* Hero */}
        <HeroBackdropLines />
        <section className="relative mx-auto grid max-w-7xl items-center gap-12 px-4 pb-16 pt-14 sm:px-6 sm:pt-20 lg:grid-cols-[1fr_1.05fr] lg:gap-10 lg:px-8 lg:pb-24 lg:pt-24">
          <div className="min-w-0">
            <Eyebrow>Strategy research &amp; backtesting</Eyebrow>
            <h1 className="mt-5 text-balance text-[2.1rem] font-bold leading-[1.1] tracking-tight text-white min-[400px]:text-4xl sm:text-5xl lg:text-[3.5rem]">
              Test Your Trading Strategies{" "}
              <span className="bg-gradient-to-r from-brand-lavender to-brand-highlight bg-clip-text text-transparent">Before Risking Capital.</span>
            </h1>
            <p className="mt-6 max-w-xl text-base leading-7 text-ink-secondary sm:text-lg sm:leading-8">
              AlgoAgentX lets you backtest proven and custom strategies on historical market data, then study the equity curve, drawdown and every trade, so your decisions are based on evidence, not hope.
            </p>
            <div className="mt-8 flex flex-col gap-3 min-[430px]:flex-row">
              <Link href="/register" className="inline-flex h-12 items-center justify-center rounded-lg bg-brand-purple px-6 text-sm font-semibold text-white shadow-lg shadow-glow transition-colors hover:bg-brand-violet">
                Start Backtesting Free <ArrowRight className="ml-2 h-4 w-4" />
              </Link>
              <a href="#backtesting" className="inline-flex h-12 items-center justify-center rounded-lg border border-white/10 bg-white/[0.03] px-6 text-sm font-semibold text-white transition-colors hover:bg-white/[0.07]">
                See a Sample Report
              </a>
            </div>
            <ul className="mt-8 flex flex-wrap gap-x-6 gap-y-2 text-sm text-ink-secondary">
              {["Free plan available", "No broker required", "Transparent credit pricing"].map((t) => (
                <li key={t} className="flex items-center gap-2">
                  <Check className="h-4 w-4 text-emerald-400" /> {t}
                </li>
              ))}
            </ul>
          </div>

          {/* Product preview: decorative, labelled illustrative */}
          <div className="min-w-0 lg:pl-4">
            <HeroMarketVisual symbol={heroSymbol} timeframe={heroTimeframe} symbols={configuredSymbols.slice(0, 16)} />
          </div>
        </section>

        {/* Platform statistics (only verified, available values) */}
        {statItems.length > 0 ? (
          <section aria-label="Platform statistics" className="border-y border-white/[0.06] bg-white/[0.015]">
            <div className={cn("mx-auto grid max-w-7xl grid-cols-2 gap-px px-4 sm:px-6 lg:px-8", statItems.length >= 4 ? "lg:grid-cols-4" : statItems.length === 3 ? "lg:grid-cols-3" : "")}>
              {statItems.map((s) => {
                const Icon = s.icon;
                return (
                  <div key={s.label} className="flex flex-col items-center px-2 py-8 text-center sm:py-10">
                    <Icon className="h-5 w-5 text-violet-300" />
                    <p className="mt-3 text-2xl font-bold tabular-nums text-white sm:text-3xl">{formatCount(s.value)}</p>
                    <p className="mt-1 text-xs text-ink-secondary sm:text-sm">{s.label}</p>
                  </div>
                );
              })}
            </div>
          </section>
        ) : null}

        {/* Features */}
        <section id="features" className="mx-auto max-w-7xl scroll-mt-28 px-4 py-20 sm:px-6 lg:px-8 lg:py-28">
          <SectionHeading
            eyebrow="Features"
            title="Everything you need to research a strategy properly."
            description="A focused toolkit for testing ideas on historical data and understanding exactly how they perform."
          />
          <div className="mt-12 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {FEATURES.map((f) => {
              const Icon = f.icon;
              return (
                <div key={f.title} className="aax-reveal group rounded-2xl border border-white/[0.08] bg-navy-800/60 p-6 transition-colors duration-200 hover:border-brand-lavender/30 hover:bg-navy-700/60">
                  <div className="inline-flex h-10 w-10 items-center justify-center rounded-lg bg-violet-500/10 text-violet-300 ring-1 ring-inset ring-violet-400/20">
                    <Icon className="h-5 w-5" />
                  </div>
                  <h3 className="mt-5 text-base font-semibold text-white">{f.title}</h3>
                  <p className="mt-2 text-sm leading-6 text-ink-secondary">{f.description}</p>
                </div>
              );
            })}
          </div>
        </section>

        {/* Strategy library preview */}
        <section id="strategies" aria-labelledby="strategies-heading" className="mx-auto max-w-7xl scroll-mt-28 px-4 pb-20 sm:px-6 lg:px-8 lg:pb-28">
          <div className="flex flex-col gap-4 md:flex-row md:items-end md:justify-between">
            <SectionHeading
              eyebrow="Strategy library"
              title="Start from a structured strategy, then make it yours."
              description={
                stats?.library_strategies
                  ? `${formatCount(stats.library_strategies)} published strategies are available in the library after sign-in. The cards below are example layouts only.`
                  : "Published strategies are available in the library after sign-in. The cards below are example layouts only."
              }
            />
            <SampleTag />
          </div>
          <div className="mt-10">
            <StrategyPreviewCards symbols={configuredSymbols} timeframes={configuredTimeframes} />
          </div>
        </section>

        {/* How it works */}
        <section aria-labelledby="how-heading" className="border-y border-white/[0.06] bg-white/[0.015]">
          <div className="mx-auto max-w-7xl px-4 py-20 sm:px-6 lg:px-8 lg:py-24">
            <div className="max-w-2xl">
              <Eyebrow>How it works</Eyebrow>
              <h2 id="how-heading" className="mt-4 text-3xl font-bold tracking-tight text-white sm:text-4xl">From idea to evidence in four steps.</h2>
            </div>
            <ol className="mt-12 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
              {STEPS.map((s, i) => {
                const Icon = s.icon;
                return (
                  <li key={s.title} className="relative rounded-xl border border-white/[0.07] bg-navy-800/70 p-6">
                    <div className="flex items-center justify-between">
                      <span className="flex h-10 w-10 items-center justify-center rounded-lg bg-brand-purple text-white">
                        <Icon className="h-5 w-5" />
                      </span>
                      <span className="text-sm font-semibold tabular-nums text-ink-muted">0{i + 1}</span>
                    </div>
                    <h3 className="mt-5 font-semibold text-white">{s.title}</h3>
                    <p className="mt-2 text-sm leading-6 text-ink-secondary">{s.description}</p>
                  </li>
                );
              })}
            </ol>
          </div>
        </section>

        {/* Backtesting preview */}
        <section id="backtesting" className="mx-auto max-w-7xl scroll-mt-28 px-4 py-20 sm:px-6 lg:px-8 lg:py-28">
          <div className="flex flex-col gap-4 md:flex-row md:items-end md:justify-between">
            <SectionHeading
              eyebrow="Backtesting reports"
              title="See exactly how a strategy behaved."
              description="Every completed backtest produces a full report. The example below uses illustrative sample data to show the layout."
            />
            <SampleTag />
          </div>

          <div className="mt-10 grid gap-4 lg:grid-cols-3">
            <div className="min-w-0 rounded-xl border border-white/[0.07] bg-white/[0.025] p-5 lg:col-span-2">
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <h3 className="text-sm font-semibold text-white">Equity curve</h3>
                <p className="text-xs tabular-nums text-ink-muted">
                  $100,000 → ${formatCount(SAMPLE_EQUITY[SAMPLE_EQUITY.length - 1])}
                </p>
              </div>
              <div className="mt-4">
                <EquityChart height={220} />
              </div>
              <h3 className="mt-6 text-sm font-semibold text-white">Drawdown</h3>
              <div className="mt-3">
                <DrawdownChart height={80} />
              </div>
            </div>

            <div className="grid min-w-0 gap-4">
              <div className="rounded-xl border border-white/[0.07] bg-white/[0.025] p-5">
                <h3 className="text-sm font-semibold text-white">Performance summary</h3>
                <dl className="mt-4 grid grid-cols-2 gap-x-4 gap-y-3 text-sm">
                  {[
                    ["Net return", `+${SAMPLE_RETURN.toFixed(1)}%`],
                    ["Max drawdown", `${SAMPLE_MAX_DD.toFixed(1)}%`],
                    ["Total trades", "124"],
                    ["Win rate", "58.3%"],
                    ["Profit factor", "1.74"],
                    ["Sharpe ratio", "1.38"],
                    ["Avg win", "$512"],
                    ["Avg loss", "-$298"],
                  ].map(([k, v]) => (
                    <div key={k} className="min-w-0">
                      <dt className="text-xs text-ink-muted">{k}</dt>
                      <dd className="font-semibold tabular-nums text-white">{v}</dd>
                    </div>
                  ))}
                </dl>
              </div>
              <div className="min-w-0 rounded-xl border border-white/[0.07] bg-white/[0.025] p-5">
                <h3 className="text-sm font-semibold text-white">Trade log</h3>
                <div className="mt-3 overflow-x-auto">
                  <table className="w-full min-w-[230px] text-left text-[11px] sm:text-xs">
                    <thead className="text-ink-muted">
                      <tr>
                        <th className="pb-2 font-medium">Side</th>
                        <th className="pb-2 font-medium">Entry</th>
                        <th className="pb-2 font-medium">Exit</th>
                        <th className="pb-2 text-right font-medium">P&amp;L</th>
                      </tr>
                    </thead>
                    <tbody className="tabular-nums">
                      {SAMPLE_TRADES.map((t, i) => (
                        <tr key={i} className="border-t border-white/[0.05]">
                          <td className={cn("py-2 font-medium", t.side === "BUY" ? "text-emerald-400" : "text-rose-400")}>{t.side}</td>
                          <td className="py-2 text-slate-300">{t.entry}</td>
                          <td className="py-2 text-slate-300">{t.exit}</td>
                          <td className={cn("py-2 text-right font-medium", t.win ? "text-emerald-400" : "text-rose-400")}>{t.pnl}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          </div>
        </section>

        {/* Backtest gallery (illustrative) */}
        <section aria-label="Backtest report gallery" className="mx-auto max-w-7xl px-4 pb-20 sm:px-6 lg:px-8 lg:pb-28">
          <BacktestGallery />
        </section>

        {/* Supported markets (from live configuration only) */}
        {instrumentGroups.length > 0 || (stats?.timeframes.length ?? 0) > 0 ? (
          <section id="markets" className="border-y border-white/[0.06] bg-white/[0.015] scroll-mt-28">
            <div className="mx-auto max-w-7xl px-4 py-20 sm:px-6 lg:px-8 lg:py-24">
              <SectionHeading
                eyebrow="Supported markets"
                title="Instruments and timeframes available for backtesting."
                description="This list reflects the platform's current market configuration."
              />
              {instrumentGroups.length > 0 ? (
                <div className="mt-10">
                  <MarketCategoryCards groups={instrumentGroups} />
                </div>
              ) : null}
              {stats && stats.timeframes.length > 0 ? (
                <div className="aax-reveal mt-4 flex flex-col gap-3 rounded-2xl border border-white/[0.08] bg-navy-800/60 p-5 sm:flex-row sm:items-center">
                  <h3 className="shrink-0 text-sm font-semibold text-white sm:w-32">Timeframes</h3>
                  <ul className="flex flex-wrap gap-2">
                    {stats.timeframes.map((tf) => (
                      <li key={tf.code} className="rounded-md border border-violet-400/20 bg-violet-500/10 px-2.5 py-1 text-sm font-medium text-violet-200">
                        {tf.label || tf.code}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </div>
          </section>
        ) : null}

        {/* Advanced features: restricted */}
        <section id="advanced" className="mx-auto max-w-7xl scroll-mt-28 px-4 py-20 sm:px-6 lg:px-8 lg:py-24">
          <div className="overflow-hidden rounded-2xl border border-white/[0.08] bg-gradient-to-br from-violet-950/40 via-navy-800/70 to-navy-800/70">
            <div className="grid gap-8 p-6 sm:p-10 lg:grid-cols-[1fr_1.1fr] lg:items-center">
              <div>
                <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-300/25 bg-amber-300/10 px-3 py-1 text-xs font-semibold text-amber-200">
                  <Lock className="h-3.5 w-3.5" /> Restricted access
                </span>
                <h2 className="mt-4 text-2xl font-bold tracking-tight text-white sm:text-3xl">Advanced features for authorized accounts.</h2>
                <p className="mt-4 text-sm leading-7 text-ink-secondary sm:text-base">
                  AlgoAgentX also includes broker integration and live trading capabilities. These are not part of standard plans: they are enabled only for eligible accounts that an administrator has individually authorized.
                </p>
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                {[
                  { icon: WalletCards, title: "Broker Integration", text: "Connect a supported broker account to the platform, available on approval only." },
                  { icon: Settings2, title: "Live Trading", text: "Run approved strategies with risk controls and approval gates, for authorized accounts only." },
                ].map((item) => {
                  const Icon = item.icon;
                  return (
                    <div key={item.title} className="rounded-xl border border-white/[0.07] bg-white/[0.03] p-5">
                      <div className="flex items-center justify-between">
                        <Icon className="h-5 w-5 text-violet-300" />
                        <span className="text-[11px] font-medium text-ink-muted">Admin authorization required</span>
                      </div>
                      <h3 className="mt-4 font-semibold text-white">{item.title}</h3>
                      <p className="mt-1.5 text-sm leading-6 text-ink-secondary">{item.text}</p>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>
        </section>

        {/* Pricing */}
        <section id="pricing" className="border-y border-white/[0.06] bg-white/[0.015] scroll-mt-28">
          <div className="mx-auto max-w-7xl px-4 py-20 sm:px-6 lg:px-8 lg:py-28">
            <SectionHeading center eyebrow="Pricing" title="Start free. Upgrade when you need more." description="Every plan includes credits for running backtests." />

            <div className="mt-8 flex justify-center">
              <div role="tablist" aria-label="Billing period" className="inline-flex rounded-lg border border-white/10 bg-white/[0.03] p-1">
                {(["MONTHLY", "YEARLY"] as BillingView[]).map((period) => (
                  <button
                    key={period}
                    type="button"
                    role="tab"
                    aria-selected={billing === period}
                    onClick={() => setBilling(period)}
                    disabled={period === "YEARLY" && !plansLoading && !hasYearly}
                    className={cn(
                      "h-10 min-w-[104px] rounded-md px-4 text-sm font-semibold transition-colors disabled:cursor-not-allowed disabled:opacity-40",
                      billing === period ? "bg-brand-purple text-white shadow-sm" : "text-ink-secondary hover:text-white",
                    )}
                  >
                    {period === "MONTHLY" ? "Monthly" : "Yearly"}
                  </button>
                ))}
              </div>
            </div>

            <div className={cn("mx-auto mt-10 grid gap-4 sm:grid-cols-2", visiblePlans.length >= 4 ? "max-w-7xl lg:grid-cols-4" : "max-w-6xl lg:grid-cols-3")}>
              {plansLoading ? (
                [0, 1, 2].map((i) => <div key={i} className="h-80 animate-pulse rounded-xl border border-white/[0.07] bg-white/[0.03]" />)
              ) : plansError || visiblePlans.length === 0 ? (
                <div className="col-span-full rounded-xl border border-white/[0.07] bg-white/[0.025] p-8 text-center">
                  <p className="text-slate-300">{plansError ? "Pricing is temporarily unavailable." : "No plans are available for this billing period."}</p>
                  <Link href="/register" className="mt-5 inline-flex h-11 items-center rounded-lg bg-brand-purple px-5 text-sm font-semibold text-white hover:bg-brand-violet">
                    Create a free account
                  </Link>
                </div>
              ) : (
                visiblePlans.map((plan) => {
                  const isFree = plan.code === "FREE";
                  const featured = plan.plan_key === featuredKey;
                  const highlights = planHighlights(plan);
                  const period = String(plan.billing_period || "").toUpperCase();
                  return (
                    <div
                      key={plan.plan_key || plan.id}
                      className={cn(
                        "relative flex flex-col rounded-xl border p-6 sm:p-7",
                        featured ? "border-violet-500/50 bg-violet-500/[0.07] shadow-xl shadow-black/40" : "border-white/[0.08] bg-navy-800/70",
                      )}
                    >
                      <h3 className="text-lg font-semibold text-white">{planName(plan.code)}</h3>
                      <div className="mt-4 flex items-baseline gap-1">
                        <span className="text-4xl font-bold tracking-tight tabular-nums text-white">{planPrice(plan)}</span>
                        {!isFree ? <span className="text-sm text-ink-secondary">{period === "YEARLY" ? "/year" : "/month"}</span> : null}
                      </div>
                      <ul className="mt-6 flex-1 space-y-3 text-sm">
                        <li className="flex gap-2.5 text-slate-200">
                          <Check className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400" />
                          <span>
                            <strong className="font-semibold text-white">{formatCount(Number(plan.included_credits || 0))}</strong> included credits
                          </span>
                        </li>
                        {highlights.map((h) => (
                          <li key={h} className="flex gap-2.5 text-slate-300">
                            <Check className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400" />
                            <span>{h}</span>
                          </li>
                        ))}
                      </ul>
                      <Link
                        href="/register"
                        className={cn(
                          "mt-7 inline-flex h-11 items-center justify-center rounded-lg text-sm font-semibold transition-colors",
                          featured ? "bg-brand-purple text-white hover:bg-brand-violet" : "border border-white/10 bg-white/[0.04] text-white hover:bg-white/[0.08]",
                        )}
                      >
                        {isFree ? "Start for free" : `Choose ${planName(plan.code)}`}
                      </Link>
                    </div>
                  );
                })
              )}
            </div>
            <p className="mt-8 text-center text-sm text-ink-muted">
              Already have an account?{" "}
              <Link href="/pricing" className="font-medium text-violet-300 hover:text-violet-200">
                Manage your plan
              </Link>{" "}
              or{" "}
              <Link href="/credits" className="font-medium text-violet-300 hover:text-violet-200">
                buy credits
              </Link>
              .
            </p>
          </div>
        </section>

        {/* FAQ */}
        <section id="faq" className="mx-auto max-w-3xl scroll-mt-28 px-4 py-20 sm:px-6 lg:py-28">
          <SectionHeading center eyebrow="FAQ" title="Frequently asked questions" />
          <div className="mt-10 divide-y divide-white/[0.07] rounded-xl border border-white/[0.07] bg-white/[0.02]">
            {FAQS.map((f) => (
              <details key={f.q} className="group px-5 sm:px-6">
                <summary className="flex cursor-pointer list-none items-center justify-between gap-4 py-5 text-left font-medium text-white [&::-webkit-details-marker]:hidden">
                  <span>{f.q}</span>
                  <ChevronDown className="h-4 w-4 shrink-0 text-ink-secondary transition-transform duration-200 group-open:rotate-180" />
                </summary>
                <p className="pb-5 text-sm leading-7 text-ink-secondary">{f.a}</p>
              </details>
            ))}
          </div>
        </section>

        {/* Final CTA */}
        <section className="mx-auto max-w-7xl px-4 pb-20 sm:px-6 lg:px-8">
          <div className="rounded-2xl border border-violet-400/20 bg-gradient-to-br from-violet-600/20 via-brand-violet/10 to-transparent px-6 py-12 text-center sm:px-12">
            <h2 className="text-balance text-2xl font-bold tracking-tight text-white sm:text-3xl">Validate your next strategy with data.</h2>
            <p className="mx-auto mt-3 max-w-xl text-ink-secondary">Create a free account and run your first backtest in minutes.</p>
            <div className="mt-7 flex flex-col justify-center gap-3 min-[430px]:flex-row">
              <Link href="/register" className="inline-flex h-12 items-center justify-center rounded-lg bg-brand-purple px-6 text-sm font-semibold text-white hover:bg-brand-violet">
                Get Started Free <ArrowRight className="ml-2 h-4 w-4" />
              </Link>
              <Link href="/login" className="inline-flex h-12 items-center justify-center rounded-lg border border-white/10 px-6 text-sm font-semibold text-white hover:bg-white/5">
                Sign In
              </Link>
            </div>
          </div>
        </section>

        {/* Risk disclosure & privacy */}
        <section id="legal" className="mx-auto max-w-7xl scroll-mt-28 px-4 pb-16 sm:px-6 lg:px-8">
          <div className="grid gap-4 md:grid-cols-2">
            <div className="flex gap-3 rounded-xl border border-amber-300/15 bg-amber-300/[0.04] p-5">
              <ShieldCheck className="h-5 w-5 shrink-0 text-amber-300" />
              <div>
                <h3 id="risk" className="text-sm font-semibold text-amber-100">Risk disclosure</h3>
                <p className="mt-1.5 text-xs leading-6 text-ink-secondary">
                  AlgoAgentX is a strategy research and backtesting platform, not investment advice. Backtest results are hypothetical and do not guarantee future performance. Trading involves substantial risk of loss; you are solely responsible for your trading decisions.
                </p>
              </div>
            </div>
            <div className="flex gap-3 rounded-xl border border-white/[0.07] bg-white/[0.02] p-5">
              <Lock className="h-5 w-5 shrink-0 text-violet-300" />
              <div>
                <h3 id="privacy" className="text-sm font-semibold text-white">Privacy</h3>
                <p className="mt-1.5 text-xs leading-6 text-ink-secondary">
                  Public pages show aggregate platform figures only. Your strategies, backtests, credentials and billing details are private to your account. For data or privacy requests, contact us through a support ticket.
                </p>
              </div>
            </div>
          </div>
        </section>
      </main>

      {/* Footer */}
      <footer className="relative z-10 border-t border-white/[0.06] bg-navy-900">
        <div className="mx-auto grid max-w-7xl gap-10 px-4 py-12 sm:grid-cols-2 sm:px-6 lg:grid-cols-[1.4fr_1fr_1fr_1fr] lg:px-8">
          <div>
            <div className="flex items-center gap-2.5">
              <AlgoAgentXIcon alt="" size={32} className="h-8 w-8" />
              <span className="font-bold text-white">AlgoAgentX</span>
            </div>
            <p className="mt-4 max-w-xs text-sm leading-6 text-ink-muted">Strategy research and backtesting for traders who want evidence before risking capital.</p>
          </div>
          {[
            {
              title: "Product",
              links: [
                { label: "Features", href: "#features" },
                { label: "Backtesting", href: "#backtesting" },
                { label: "Pricing", href: "#pricing" },
                { label: "FAQ", href: "#faq" },
              ],
            },
            {
              title: "Account",
              links: [
                { label: "Sign In", href: "/login" },
                { label: "Create Account", href: "/register" },
                { label: "Forgot Password", href: "/auth/forgot-password" },
                { label: "Support", href: "/support-tickets" },
              ],
            },
            {
              title: "Legal",
              links: [
                { label: "Risk Disclosure", href: "#legal" },
                { label: "Privacy", href: "#legal" },
              ],
            },
          ].map((col) => (
            <div key={col.title}>
              <p className="text-sm font-semibold text-white">{col.title}</p>
              <ul className="mt-4 space-y-2.5 text-sm">
                {col.links.map((l) => (
                  <li key={l.label}>
                    {l.href.startsWith("#") ? (
                      <a href={l.href} className="text-ink-muted transition-colors hover:text-white">{l.label}</a>
                    ) : (
                      <Link href={l.href} className="text-ink-muted transition-colors hover:text-white">{l.label}</Link>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
        <div className="border-t border-white/[0.06] px-4 py-6 text-center text-xs text-ink-muted">
          © {new Date().getFullYear()} AlgoAgentX. All rights reserved.
        </div>
      </footer>
    </div>
  );
}

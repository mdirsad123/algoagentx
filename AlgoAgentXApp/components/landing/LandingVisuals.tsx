"use client";

/**
 * Decorative landing-page visuals.
 *
 * Every number rendered here is ILLUSTRATIVE SAMPLE DATA generated from a fixed seed so
 * server and client renders match. Nothing here is a live market feed, a trading signal
 * or a real backtest result, and each visual is labelled accordingly. Instrument symbols
 * and market categories are passed in from the public landing-stats API (real platform
 * configuration) and are shown without prices.
 */

import { useEffect, useMemo, useRef, type ReactNode } from "react";
import { Bitcoin, CandlestickChart, Coins, DollarSign, Gem, Landmark, LineChart, type LucideIcon } from "lucide-react";
import { cn } from "@/lib/utils";

/* -------------------------------------------------------------------------- */
/* Deterministic sample generators                                            */
/* -------------------------------------------------------------------------- */

function seeded(seed: number) {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) % 4294967296;
    return s / 4294967296;
  };
}

type Candle = { o: number; h: number; l: number; c: number };

function buildCandles(count: number, seed = 7341): Candle[] {
  const rand = seeded(seed);
  const out: Candle[] = [];
  let price = 100;
  for (let i = 0; i < count; i += 1) {
    const o = price;
    const move = (rand() - 0.42) * 3.2;
    const c = Math.max(60, o + move);
    const h = Math.max(o, c) + rand() * 1.6;
    const l = Math.min(o, c) - rand() * 1.6;
    out.push({ o, h, l, c });
    price = c;
  }
  return out;
}

function movingAverage(values: number[], window: number) {
  return values.map((_, i) => {
    const start = Math.max(0, i - window + 1);
    const slice = values.slice(start, i + 1);
    return slice.reduce((a, b) => a + b, 0) / slice.length;
  });
}

const HERO_CANDLES = buildCandles(34);
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const SAMPLE_MONTHLY = (() => {
  const rand = seeded(9917);
  return MONTHS.map(() => Number(((rand() - 0.32) * 7).toFixed(1)));
})();
const SAMPLE_DISTRIBUTION = [
  { bin: "≤-2R", n: 4 },
  { bin: "-1R", n: 31 },
  { bin: "0R", n: 9 },
  { bin: "+1R", n: 22 },
  { bin: "+2R", n: 34 },
  { bin: "+3R", n: 14 },
  { bin: "≥4R", n: 6 },
];

/* -------------------------------------------------------------------------- */
/* Shared helpers                                                             */
/* -------------------------------------------------------------------------- */

export function IllustrativeTag({ className, children = "Illustrative sample data" }: { className?: string; children?: ReactNode }) {
  return (
    <span className={cn("inline-flex items-center rounded-md border border-amber-300/25 bg-amber-300/10 px-2 py-0.5 text-[11px] font-medium text-amber-200", className)}>
      {children}
    </span>
  );
}

/** Adds `.is-visible` to every `.aax-reveal` descendant as it scrolls into view. */
export function useRevealOnScroll<T extends HTMLElement>() {
  const ref = useRef<T | null>(null);
  useEffect(() => {
    const root = ref.current;
    if (!root) return;
    const targets = Array.from(root.querySelectorAll<HTMLElement>(".aax-reveal:not(.is-visible)"));
    if (!targets.length) return;
    if (typeof IntersectionObserver === "undefined" || window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
      targets.forEach((el) => el.classList.add("is-visible"));
      return;
    }
    const io = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            entry.target.classList.add("is-visible");
            io.unobserve(entry.target);
          }
        });
      },
      { rootMargin: "0px 0px -8% 0px", threshold: 0.08 },
    );
    targets.forEach((el) => io.observe(el));
    return () => io.disconnect();
  });
  return ref;
}

function pathFrom(values: number[], w: number, h: number, pad = 6) {
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  return values
    .map((v, i) => `${i === 0 ? "M" : "L"}${((i / (values.length - 1)) * w).toFixed(1)},${(pad + (1 - (v - min) / span) * (h - pad * 2)).toFixed(1)}`)
    .join(" ");
}

/* -------------------------------------------------------------------------- */
/* Hero: candlestick chart with floating report cards                         */
/* -------------------------------------------------------------------------- */

function CandlestickSvg() {
  const w = 640;
  const h = 300;
  const padY = 18;
  const candles = HERO_CANDLES;
  const lo = Math.min(...candles.map((c) => c.l));
  const hi = Math.max(...candles.map((c) => c.h));
  const y = (v: number) => padY + (1 - (v - lo) / (hi - lo)) * (h - padY * 2);
  const step = w / candles.length;
  const bodyW = Math.max(4, step * 0.56);
  const ma = movingAverage(candles.map((c) => c.c), 6);
  const maPath = ma.map((v, i) => `${i === 0 ? "M" : "L"}${(i * step + step / 2).toFixed(1)},${y(v).toFixed(1)}`).join(" ");

  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="block h-full w-full" preserveAspectRatio="none" role="img" aria-label="Illustrative candlestick chart with a moving average">
      <defs>
        <linearGradient id="aax-ma-stroke" x1="0" x2="1" y1="0" y2="0">
          <stop offset="0%" stopColor="#8B5CF6" />
          <stop offset="100%" stopColor="#C084FC" />
        </linearGradient>
        <linearGradient id="aax-ma-fill" x1="0" x2="0" y1="0" y2="1">
          <stop offset="0%" stopColor="#8B5CF6" stopOpacity="0.22" />
          <stop offset="100%" stopColor="#8B5CF6" stopOpacity="0" />
        </linearGradient>
      </defs>
      {[0.2, 0.4, 0.6, 0.8].map((t) => (
        <line key={t} x1="0" x2={w} y1={h * t} y2={h * t} stroke="rgba(148,163,184,0.10)" strokeDasharray="3 6" vectorEffect="non-scaling-stroke" />
      ))}
      <path d={`${maPath} L${w - step / 2},${h} L${step / 2},${h} Z`} fill="url(#aax-ma-fill)" />
      {candles.map((c, i) => {
        const up = c.c >= c.o;
        const cx = i * step + step / 2;
        const top = y(Math.max(c.o, c.c));
        const bottom = y(Math.min(c.o, c.c));
        const color = up ? "#34D399" : "#F87171";
        return (
          <g key={i} className="aax-candle" style={{ animationDelay: `${i * 45}ms` }}>
            <line x1={cx} x2={cx} y1={y(c.h)} y2={y(c.l)} stroke={color} strokeOpacity="0.75" strokeWidth="1.2" vectorEffect="non-scaling-stroke" />
            <rect x={cx - bodyW / 2} y={top} width={bodyW} height={Math.max(1.5, bottom - top)} rx="1.5" fill={color} fillOpacity={up ? 0.85 : 0.75} />
          </g>
        );
      })}
      <path d={maPath} fill="none" stroke="url(#aax-ma-stroke)" strokeWidth="2.2" strokeLinejoin="round" vectorEffect="non-scaling-stroke" className="aax-draw" style={{ ["--aax-dash" as string]: 1400 }} />
    </svg>
  );
}

function Sparkline({ values, className, stroke = "#A78BFA" }: { values: number[]; className?: string; stroke?: string }) {
  const w = 120;
  const h = 36;
  return (
    <svg viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" className={cn("block", className)} aria-hidden>
      <path d={pathFrom(values, w, h, 3)} fill="none" stroke={stroke} strokeWidth="2" vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
    </svg>
  );
}

export function HeroMarketVisual({ symbol, timeframe, symbols }: { symbol: string; timeframe: string; symbols: string[] }) {
  const equity = useMemo(() => {
    const rand = seeded(4421);
    let v = 100;
    return Array.from({ length: 28 }, () => (v = v * (1 + (rand() - 0.4) * 0.03)));
  }, []);

  return (
    <div className="relative mx-auto w-full max-w-[640px]">
      {/* glow */}
      <div aria-hidden className="pointer-events-none absolute -inset-6 rounded-[2rem] bg-[radial-gradient(60%_60%_at_50%_40%,rgba(124,58,237,0.28),transparent_70%)] blur-2xl" />

      <div className="relative rounded-2xl border border-white/[0.08] bg-gradient-to-b from-navy-700/70 to-navy-800/80 p-1.5 shadow-elevated">
        <div className="rounded-xl border border-white/[0.06] bg-navy-900/90 p-4 sm:p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-2.5">
              <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-brand-violet/15 text-violet-200 ring-1 ring-inset ring-brand-lavender/20">
                <CandlestickChart className="h-4 w-4" />
              </span>
              <div className="min-w-0">
                <p className="truncate text-sm font-semibold text-white">
                  {symbol} <span className="text-ink-muted">· {timeframe}</span>
                </p>
                <p className="text-[11px] text-ink-muted">Strategy replay preview</p>
              </div>
            </div>
            <IllustrativeTag>Illustrative sample data · not a live feed</IllustrativeTag>
          </div>

          <div className="mt-4 h-[190px] sm:h-[240px]">
            <CandlestickSvg />
          </div>

          {symbols.length > 1 ? (
            <div className="relative mt-3 overflow-hidden [mask-image:linear-gradient(90deg,transparent,black_12%,black_88%,transparent)]" aria-label="Instruments configured for backtesting">
              <div className="aax-pan flex w-max gap-2">
                {[...symbols, ...symbols].map((s, i) => (
                  <span key={`${s}-${i}`} aria-hidden={i >= symbols.length} className="rounded-md border border-white/[0.08] bg-white/[0.03] px-2 py-0.5 text-[11px] font-medium tracking-wide text-ink-secondary">
                    {s}
                  </span>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      </div>

      {/* Floating report cards (hidden on the smallest screens to avoid overlap) */}
      <div className="aax-float pointer-events-none absolute -left-4 top-16 hidden w-44 rounded-xl border border-white/[0.1] bg-navy-700/95 p-3 shadow-elevated backdrop-blur md:block lg:-left-10">
        <p className="text-[10px] font-semibold uppercase tracking-wider text-ink-muted">Backtest report</p>
        <div className="mt-2 grid grid-cols-2 gap-2">
          <div>
            <p className="text-[10px] text-ink-muted">Win rate</p>
            <p className="text-sm font-semibold tabular-nums text-white">58.3%</p>
          </div>
          <div>
            <p className="text-[10px] text-ink-muted">Profit factor</p>
            <p className="text-sm font-semibold tabular-nums text-white">1.74</p>
          </div>
        </div>
        <p className="mt-2 text-[9px] text-amber-200/80">Sample data</p>
      </div>

      <div className="aax-float-delayed pointer-events-none absolute -right-3 bottom-10 hidden w-48 rounded-xl border border-white/[0.1] bg-navy-700/95 p-3 shadow-elevated backdrop-blur md:block lg:-right-8">
        <div className="flex items-center justify-between">
          <p className="text-[10px] font-semibold uppercase tracking-wider text-ink-muted">Equity curve</p>
          <span className="text-[11px] font-semibold tabular-nums text-emerald-300">+18.6%</span>
        </div>
        <Sparkline values={equity} className="mt-2 h-9 w-full" />
        <p className="mt-1 text-[9px] text-amber-200/80">Sample data</p>
      </div>
    </div>
  );
}

/** Slow, low-opacity chart lines drifting behind the hero. Transform-only animation. */
export function HeroBackdropLines() {
  const lines = useMemo(() => {
    return [0, 1, 2].map((k) => {
      const rand = seeded(1200 + k * 77);
      let v = 50;
      const vals = Array.from({ length: 40 }, () => (v = Math.min(90, Math.max(10, v + (rand() - 0.48) * 9))));
      return pathFrom([...vals, ...vals], 2400, 400, 20);
    });
  }, []);
  return (
    <div aria-hidden className="pointer-events-none absolute inset-x-0 top-0 h-[560px] overflow-hidden opacity-60 [mask-image:linear-gradient(180deg,black,transparent)]">
      <svg viewBox="0 0 2400 400" preserveAspectRatio="none" className="aax-pan h-full w-[200%]">
        {lines.map((d, i) => (
          <path key={i} d={d} fill="none" stroke={["rgba(139,92,246,0.18)", "rgba(167,139,250,0.12)", "rgba(192,132,252,0.10)"][i]} strokeWidth="1.5" vectorEffect="non-scaling-stroke" transform={`translate(0 ${i * 40})`} />
        ))}
      </svg>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Market categories (real configuration, no prices)                          */
/* -------------------------------------------------------------------------- */

const CATEGORY_META: Array<{ match: RegExp; label: string; icon: LucideIcon; tint: string }> = [
  { match: /forex|fx|currenc/i, label: "Forex", icon: DollarSign, tint: "from-sky-500/20" },
  { match: /indic|index/i, label: "Indices", icon: Landmark, tint: "from-violet-500/25" },
  { match: /commod|metal|energy|gold/i, label: "Commodities", icon: Gem, tint: "from-amber-500/20" },
  { match: /crypto/i, label: "Crypto", icon: Bitcoin, tint: "from-purple-500/25" },
  { match: /stock|equit|share/i, label: "Stocks", icon: LineChart, tint: "from-emerald-500/20" },
];

export function categoryMeta(group: string) {
  return CATEGORY_META.find((c) => c.match.test(group)) || { label: group, icon: Coins, tint: "from-white/10" };
}

export function MarketCategoryCards({ groups }: { groups: Array<[string, Array<{ symbol: string; name?: string | null }>]> }) {
  return (
    <div className={cn("grid gap-4 sm:grid-cols-2", groups.length >= 4 ? "lg:grid-cols-4" : groups.length === 3 ? "lg:grid-cols-3" : "")}>
      {groups.map(([group, items], idx) => {
        const meta = categoryMeta(group);
        const Icon = meta.icon;
        const wave = (() => {
          const rand = seeded(500 + idx * 31);
          let v = 50;
          return Array.from({ length: 24 }, () => (v = v + (rand() - 0.45) * 8));
        })();
        return (
          <div
            key={group}
            className={cn("aax-reveal group relative overflow-hidden rounded-2xl border border-white/[0.08] bg-gradient-to-br to-navy-800/90 p-5 transition-colors hover:border-brand-lavender/30", meta.tint)}
            style={{ transitionDelay: `${idx * 70}ms` }}
          >
            <Sparkline values={wave} stroke="rgba(167,139,250,0.35)" className="pointer-events-none absolute inset-x-0 bottom-0 h-16 w-full opacity-70 transition-opacity group-hover:opacity-100" />
            <div className="relative">
              <div className="flex items-center justify-between">
                <span className="flex h-10 w-10 items-center justify-center rounded-xl bg-white/[0.06] text-violet-200 ring-1 ring-inset ring-white/10">
                  <Icon className="h-5 w-5" />
                </span>
                <span className="text-xs font-medium tabular-nums text-ink-muted">
                  {items.length} {items.length === 1 ? "instrument" : "instruments"}
                </span>
              </div>
              <h3 className="mt-4 text-sm font-bold uppercase tracking-[0.14em] text-white">{meta.label}</h3>
              <ul className="mt-3 flex flex-wrap gap-1.5 pb-8">
                {items.slice(0, 8).map((inst) => (
                  <li key={inst.symbol} title={inst.name || undefined} className="rounded-md border border-white/[0.08] bg-navy-950/50 px-2 py-0.5 text-xs font-medium text-slate-200">
                    {inst.symbol}
                  </li>
                ))}
                {items.length > 8 ? <li className="px-1 py-0.5 text-xs text-ink-muted">+{items.length - 8} more</li> : null}
              </ul>
            </div>
          </div>
        );
      })}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Backtest gallery                                                           */
/* -------------------------------------------------------------------------- */

function GalleryCard({ title, children, className, delay = 0 }: { title: string; children: ReactNode; className?: string; delay?: number }) {
  return (
    <div className={cn("aax-reveal min-w-0 rounded-2xl border border-white/[0.08] bg-navy-800/80 p-5 shadow-card transition-colors hover:border-brand-lavender/25", className)} style={{ transitionDelay: `${delay}ms` }}>
      <h3 className="text-sm font-semibold text-white">{title}</h3>
      <div className="mt-4">{children}</div>
    </div>
  );
}

function Donut({ pct, label }: { pct: number; label: string }) {
  const r = 34;
  const c = 2 * Math.PI * r;
  return (
    <div className="flex items-center gap-4">
      <svg viewBox="0 0 88 88" className="h-24 w-24 shrink-0 -rotate-90" aria-hidden>
        <circle cx="44" cy="44" r={r} fill="none" stroke="rgba(255,255,255,0.08)" strokeWidth="9" />
        <circle cx="44" cy="44" r={r} fill="none" stroke="url(#aax-donut)" strokeWidth="9" strokeLinecap="round" strokeDasharray={`${(pct / 100) * c} ${c}`} />
        <defs>
          <linearGradient id="aax-donut" x1="0" x2="1" y1="0" y2="1">
            <stop offset="0%" stopColor="#7C3AED" />
            <stop offset="100%" stopColor="#C084FC" />
          </linearGradient>
        </defs>
      </svg>
      <div>
        <p className="text-2xl font-bold tabular-nums text-white">{pct.toFixed(1)}%</p>
        <p className="text-xs text-ink-muted">{label}</p>
      </div>
    </div>
  );
}

export function BacktestGallery() {
  const maxN = Math.max(...SAMPLE_DISTRIBUTION.map((d) => d.n));
  const maxAbs = Math.max(...SAMPLE_MONTHLY.map((m) => Math.abs(m)));
  return (
    <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
      <GalleryCard title="Win rate & profit factor">
        <Donut pct={58.3} label="Winning trades (124 total)" />
        <div className="mt-5">
          <div className="flex items-center justify-between text-xs">
            <span className="text-ink-muted">Profit factor</span>
            <span className="font-semibold tabular-nums text-white">1.74</span>
          </div>
          <div className="mt-2 h-2 overflow-hidden rounded-full bg-white/[0.06]">
            <div className="h-full rounded-full bg-gradient-to-r from-brand-purple to-brand-highlight" style={{ width: `${(1.74 / 3) * 100}%` }} />
          </div>
          <div className="mt-1 flex justify-between text-[10px] text-ink-muted">
            <span>0</span>
            <span>3.0</span>
          </div>
        </div>
      </GalleryCard>

      <GalleryCard title="Trade distribution (R-multiple)" delay={80}>
        <div className="flex h-36 items-end gap-1.5" role="img" aria-label="Illustrative histogram of trade outcomes">
          {SAMPLE_DISTRIBUTION.map((d) => {
            const negative = d.bin.includes("-");
            return (
              <div key={d.bin} className="flex h-full min-w-0 flex-1 flex-col items-center justify-end gap-1.5">
                <span className="text-[10px] tabular-nums text-ink-muted">{d.n}</span>
                <div
                  className={cn("w-full rounded-t-md transition-[height] duration-700", negative ? "bg-rose-400/70" : d.bin === "0R" ? "bg-slate-400/50" : "bg-gradient-to-t from-brand-purple to-brand-lavender")}
                  style={{ height: `${(d.n / maxN) * 100}%` }}
                />
              </div>
            );
          })}
        </div>
        <div className="mt-2 flex gap-1.5">
          {SAMPLE_DISTRIBUTION.map((d) => (
            <span key={d.bin} className="flex-1 text-center text-[10px] text-ink-muted">{d.bin}</span>
          ))}
        </div>
      </GalleryCard>

      <GalleryCard title="Monthly performance" className="md:col-span-2 lg:col-span-1" delay={160}>
        <div className="grid grid-cols-4 gap-1.5 sm:grid-cols-6 lg:grid-cols-4" role="img" aria-label="Illustrative monthly returns heatmap">
          {SAMPLE_MONTHLY.map((v, i) => {
            const a = 0.15 + (Math.abs(v) / maxAbs) * 0.55;
            return (
              <div
                key={MONTHS[i]}
                className="rounded-lg border border-white/[0.06] px-1.5 py-2 text-center"
                style={{ background: v >= 0 ? `rgba(52,211,153,${a * 0.6})` : `rgba(248,113,113,${a * 0.6})` }}
              >
                <p className="text-[10px] text-slate-200/80">{MONTHS[i]}</p>
                <p className="text-xs font-semibold tabular-nums text-white">{v > 0 ? "+" : ""}{v.toFixed(1)}%</p>
              </div>
            );
          })}
        </div>
      </GalleryCard>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Strategy library preview                                                   */
/* -------------------------------------------------------------------------- */

const STRATEGY_TEMPLATES = [
  { name: "Trend-following template", style: "Moving-average trend", tags: ["Trend", "Swing"], seed: 31 },
  { name: "Breakout template", style: "Range breakout with ATR stop", tags: ["Breakout", "Intraday"], seed: 47 },
  { name: "Mean-reversion template", style: "Oversold / overbought fades", tags: ["Reversion", "Intraday"], seed: 83 },
];

export function StrategyPreviewCards({ symbols, timeframes }: { symbols: string[]; timeframes: string[] }) {
  return (
    <div className="grid gap-4 md:grid-cols-3">
      {STRATEGY_TEMPLATES.map((t, i) => {
        const rand = seeded(t.seed);
        let v = 100;
        const vals = Array.from({ length: 30 }, () => (v = v * (1 + (rand() - 0.42) * 0.03)));
        const sym = symbols.length ? symbols[i % symbols.length] : null;
        const tf = timeframes.length ? timeframes[(i + 1) % timeframes.length] : null;
        return (
          <article key={t.name} className="aax-reveal group rounded-2xl border border-white/[0.08] bg-navy-800/80 p-5 shadow-card transition-colors hover:border-brand-lavender/30 hover:bg-navy-700/70" style={{ transitionDelay: `${i * 80}ms` }}>
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <h3 className="truncate text-base font-semibold text-white">{t.name}</h3>
                <p className="mt-1 text-sm text-ink-secondary">{t.style}</p>
              </div>
              <span className="shrink-0 rounded-full border border-white/10 bg-white/[0.05] px-2 py-0.5 text-[10px] font-semibold text-ink-secondary">Example</span>
            </div>
            <div className="mt-4 rounded-xl border border-white/[0.06] bg-navy-950/50 p-3">
              <Sparkline values={vals} className="h-12 w-full" />
              <p className="mt-1 text-[10px] text-amber-200/80">Illustrative equity shape</p>
            </div>
            <div className="mt-4 flex flex-wrap gap-1.5">
              {t.tags.map((tag) => (
                <span key={tag} className="rounded-md bg-brand-violet/15 px-2 py-0.5 text-[11px] font-medium text-violet-200">{tag}</span>
              ))}
              {sym ? <span className="rounded-md border border-white/[0.08] px-2 py-0.5 text-[11px] text-ink-secondary">{sym}</span> : null}
              {tf ? <span className="rounded-md border border-white/[0.08] px-2 py-0.5 text-[11px] text-ink-secondary">{tf}</span> : null}
            </div>
          </article>
        );
      })}
    </div>
  );
}

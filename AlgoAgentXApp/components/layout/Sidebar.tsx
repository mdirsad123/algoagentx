"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { Dispatch, SetStateAction, useEffect, useMemo, useState } from "react";
import {
  BarChart3,
  BookOpen,
  Gauge,
  LineChart,
  BellRing,
  ChevronLeft,
  ChevronRight,
  X,
  CreditCard,
  Database,
  MapPinned,
  FileText,
  Headset,
  History,
  Home,
  Layers,
  PlayCircle,
  Settings,
  Shield,
  ShieldCheck,
  Sparkles,
  TrendingUp,
  Activity,
  User,
  Users,
  Wallet,
  BadgeDollarSign,
  TicketPercent,
  Lock,
  Cpu,
  ServerCog,
  WalletCards,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { useFeatureAccess } from "@/components/feature-access/FeatureAccessProvider";
import type { FeatureKey } from "@/lib/api/users";
import { AlgoAgentXIcon } from '@/components/branding/AlgoAgentXLogo'

// User workspace navigation, grouped like the Admin console. Profile/Settings live in the pinned footer.
// "Subscription" is the plans page (/pricing); there is no separate user payments page.
const userMenuSections: { title: string; items: { icon: any; label: string; href: string; feature?: FeatureKey }[] }[] = [
  {
    title: "Overview",
    items: [{ icon: Home, label: "Dashboard", href: "/dashboard" }],
  },
  {
    title: "Trading",
    items: [
      { icon: Layers, label: "Brokers", href: "/brokers", feature: "brokers" },
      { icon: Activity, label: "Live Trading", href: "/live-trading", feature: "live_trading" },
      { icon: BellRing, label: "Alerts", href: "/alerts", feature: "alerts" },
    ],
  },
  {
    title: "Strategy & Research",
    items: [
      { icon: BarChart3, label: "Strategies", href: "/strategies" },
      { icon: PlayCircle, label: "Backtest", href: "/backtest" },
      { icon: History, label: "Backtest History", href: "/backtest-history" },
      { icon: FileText, label: "Reports", href: "/reports" },
    ],
  },
  {
    title: "Account & Billing",
    items: [
      { icon: Wallet, label: "Credits", href: "/credits" },
      { icon: CreditCard, label: "Subscription", href: "/pricing" },
    ],
  },
  {
    title: "Support",
    items: [
      { icon: Headset, label: "Support Tickets", href: "/support-tickets" },
      { icon: BookOpen, label: "User Guide", href: "/help" },
    ],
  },
];

type NavItem = { icon: any; label: string; href: string; feature?: FeatureKey };
type NavSection = { title: string; items: NavItem[] };

// Admin navigation grouped by business workflow. Profile/Settings live in the pinned footer.
const adminMenuSections: NavSection[] = [
  {
    title: "Overview",
    items: [{ icon: Home, label: "Dashboard", href: "/admin/dashboard" }],
  },
  {
    title: "Users & Business",
    items: [
      { icon: Users, label: "Users", href: "/admin/users" },
      { icon: CreditCard, label: "Subscriptions", href: "/admin/subscriptions" },
      { icon: BadgeDollarSign, label: "Pricing", href: "/admin/pricing" },
      { icon: TicketPercent, label: "Coupons", href: "/admin/coupons" },
      { icon: FileText, label: "Orders", href: "/admin/orders" },
      { icon: Wallet, label: "Payments", href: "/admin/payments" },
      { icon: BarChart3, label: "Credits", href: "/admin/credits" },
    ],
  },
  {
    title: "Trading & Market",
    items: [
      { icon: Database, label: "Market Data", href: "/admin/market-data" },
      { icon: MapPinned, label: "Market Master", href: "/admin/market-master" },
      { icon: Layers, label: "Strategies", href: "/admin/strategy-requests" },
      { icon: ShieldCheck, label: "Community Strategies", href: "/admin/community-strategies" },
      { icon: TrendingUp, label: "Backtests", href: "/admin/backtests" },
      { icon: Layers, label: "Brokers", href: "/admin/brokers" },
      { icon: WalletCards, label: "Funded Profiles", href: "/admin/funded-profiles" },
      { icon: Activity, label: "Live Trading", href: "/admin/live-trading" },
    ],
  },
  {
    title: "AI & Knowledge",
    items: [
      { icon: Sparkles, label: "AI Settings", href: "/admin/ai-settings" },
      { icon: Cpu, label: "AI Control Center", href: "/admin/ai-control-center" },
      { icon: BookOpen, label: "Knowledge Base", href: "/admin/knowledge-base" },
      { icon: Gauge, label: "AI Quality", href: "/admin/ai-quality" },
    ],
  },
  {
    title: "Support & Operations",
    items: [
      { icon: Shield, label: "Support Tickets", href: "/admin/support-tickets" },
      { icon: LineChart, label: "Support Analytics", href: "/admin/support-analytics" },
      { icon: ServerCog, label: "Platform Operations", href: "/admin/platform-operations" },
    ],
  },
];


function getCookie(name: string): string | null {
  if (typeof document === "undefined") return null;
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

function SidebarItem({
  icon: Icon,
  label,
  href,
  isActive,
  isCollapsed,
  onNavigate,
  locked = false,
}: {
  icon: any;
  label: string;
  href: string;
  isActive: boolean;
  isCollapsed: boolean;
  onNavigate?: () => void;
  /** Shown with a lock: the feature exists but the current plan needs an upgrade. */
  locked?: boolean;
}) {
  return (
    <Link
      href={href}
      onClick={onNavigate}
      title={isCollapsed ? label : undefined}
      aria-current={isActive ? "page" : undefined}
      className={[
        "group relative flex min-h-[44px] items-center gap-3 rounded-xl px-2 py-1.5 text-sm font-medium transition-colors duration-200 sm:px-2.5",
        isCollapsed ? "justify-center" : "justify-start",
        isActive
          ? "bg-gradient-to-r from-brand-purple/25 via-brand-violet/10 to-transparent text-white ring-1 ring-inset ring-brand-lavender/20"
          : "text-ink-secondary hover:bg-white/[0.05] hover:text-white",
      ].join(" ")}
    >
      <span
        className={[
          "flex h-8 w-8 shrink-0 items-center justify-center rounded-lg transition-colors duration-200",
          isActive
            ? "bg-gradient-to-br from-brand-purple to-brand-violet text-white shadow-glow"
            : "text-ink-muted group-hover:bg-white/[0.06] group-hover:text-brand-lavender",
        ].join(" ")}
      >
        <Icon className="h-[18px] w-[18px]" />
      </span>
      {isActive && !isCollapsed && (
        <span aria-hidden className="absolute -left-2 top-1/2 h-5 w-1 -translate-y-1/2 rounded-r-full bg-brand-lavender sm:-left-3" />
      )}
      {!isCollapsed && <span className="truncate">{label}</span>}
      {!isCollapsed && locked && (
        <span className="ml-auto flex items-center gap-1 rounded-md bg-amber-400/10 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-200">
          <Lock className="h-3 w-3" aria-hidden />
          Upgrade
        </span>
      )}
    </Link>
  );
}

export default function Sidebar({
  isCollapsed: controlledCollapsed,
  setIsCollapsed: controlledSetCollapsed,
  isCompactViewport: controlledCompactViewport,
  isMobileOpen = false,
  onMobileClose,
}: {
  isCollapsed?: boolean;
  setIsCollapsed?: Dispatch<SetStateAction<boolean>>;
  isCompactViewport?: boolean;
  isMobileOpen?: boolean;
  onMobileClose?: () => void;
} = {}) {
  const pathname = usePathname();
  const featureAccess = useFeatureAccess();
  const [role, setRole] = useState<string>("");
  const [internalCollapsed, setInternalCollapsed] = useState(false);
  const [internalCompactViewport, setInternalCompactViewport] = useState(false);
  const [localMobileOpen, setLocalMobileOpen] = useState(isMobileOpen);

  useEffect(() => {
    setLocalMobileOpen(isMobileOpen);
  }, [isMobileOpen]);

  const closeMobileSidebar = () => {
    setLocalMobileOpen(false);
    onMobileClose?.();
  };

  const isControlled = typeof controlledCollapsed === "boolean" && typeof controlledSetCollapsed === "function";
  const isCollapsed = isControlled ? controlledCollapsed! : internalCollapsed;
  const setIsCollapsed = isControlled ? controlledSetCollapsed! : setInternalCollapsed;
  const isCompactViewport = typeof controlledCompactViewport === "boolean" ? controlledCompactViewport : internalCompactViewport;

  useEffect(() => {
    const syncRole = () => {
      const cookieRole =
        getCookie("loggedinuserroleid") || getCookie("loggedinuserrole") || "";
      const storedUser =
        typeof window !== "undefined"
          ? localStorage.getItem("currentUser")
          : null;
      let nextRole = cookieRole;
      if (!nextRole && storedUser) {
        try {
          nextRole = JSON.parse(storedUser)?.role || "";
        } catch {}
      }
      setRole(String(nextRole || "").toLowerCase());
    };

    syncRole();
    window.addEventListener("storage", syncRole);
    return () => {
      window.removeEventListener("storage", syncRole);
    };
  }, []);

  useEffect(() => {
    const syncViewport = () => {
      const compact = window.innerWidth < 1024;
      setInternalCompactViewport(compact);
      if (compact && !isControlled) {
        setInternalCollapsed(true);
      }
    };

    syncViewport();
    window.addEventListener("resize", syncViewport);
    return () => window.removeEventListener("resize", syncViewport);
  }, [isControlled]);

  useEffect(() => {
    if (typeof document === "undefined") return;
    document.documentElement.dataset.sidebarCollapsed = String(isCollapsed);
    document.documentElement.dataset.sidebarCompact = String(isCompactViewport);
  }, [isCollapsed, isCompactViewport]);

  const displayCollapsed = isCompactViewport ? false : isCollapsed;
  const isAdminSection = pathname.startsWith("/admin");
  const isAdminUser = role === "admin" || role === "1";
  // Gated items appear only once the backend confirms the grant (fail closed while loading).
  // Items the plan does not include (but an admin has not restricted) stay visible with a lock,
  // so users can see the feature exists; the page itself shows Upgrade Required.
  const isLockedForPlan = (feature?: FeatureKey) =>
    Boolean(feature && featureAccess?.isEnabled(feature) !== true && featureAccess?.stateOf(feature)?.state === "upgrade_required");
  const isAdminNav = isAdminSection || isAdminUser;
  const menuSections: NavSection[] = isAdminNav
    ? adminMenuSections
    : userMenuSections
        .map((section) => ({
          ...section,
          items: section.items.filter(
            (item) => !item.feature || featureAccess?.isEnabled(item.feature) === true || isLockedForPlan(item.feature),
          ),
        }))
        .filter((section) => section.items.length > 0);
  const brandSubtitle =
    isAdminSection || isAdminUser ? "Admin Console" : "Trading Workspace";

  const getIsActive = (href: string) => pathname === href || pathname.startsWith(`${href}/`);

  const footerLinks = useMemo(() => {
    if (isAdminSection || isAdminUser) {
      return [
        { icon: User, label: "Profile", href: "/admin/profile" },
        { icon: Settings, label: "Settings", href: "/admin/settings" },
      ];
    }
    return [
      { icon: User, label: "Profile", href: "/profile" },
      { icon: Settings, label: "Settings", href: "/settings" },
    ];
  }, [isAdminSection, isAdminUser]);

  return (
    <aside
      className={[
        "fixed inset-y-0 left-0 z-50 flex h-[100dvh] min-h-0 flex-col overflow-hidden border-r border-white/[0.06] bg-navy-900 text-white shadow-2xl shadow-black/40 transition-all duration-300 sidebar-scroll",
        isCompactViewport
          ? `w-72 max-w-[84vw] ${localMobileOpen ? "translate-x-0" : "-translate-x-full pointer-events-none"}`
          : displayCollapsed
            ? "w-24 translate-x-0"
            : "w-64 translate-x-0",
      ].join(" ")}
    >
      <div
        className={[
          "sticky top-0 z-10 flex h-16 shrink-0 items-center border-b border-white/[0.06] bg-navy-900/95 px-3 backdrop-blur-xl sm:h-[72px] sm:px-4",
          displayCollapsed ? "justify-center" : "justify-between",
        ].join(" ")}
      >
        {!displayCollapsed && (
          <div className="flex items-center gap-3 overflow-hidden">
            <AlgoAgentXIcon size={40} className="h-9 w-9 rounded-xl ring-1 ring-white/10 sm:h-10 sm:w-10" />
            <div className="min-w-0">
              <div className="truncate text-lg font-bold tracking-tight text-white">
                AlgoAgent<span className="bg-gradient-to-r from-brand-lavender to-brand-highlight bg-clip-text text-transparent">X</span>
              </div>
              <div className="truncate text-xs font-medium text-ink-muted">
                {brandSubtitle}
              </div>
            </div>
          </div>
        )}
        {displayCollapsed && (
          <AlgoAgentXIcon size={40} className="h-9 w-9 rounded-xl ring-1 ring-white/10 sm:h-10 sm:w-10" />
        )}
        {isCompactViewport ? (
          <button
            type="button"
            aria-label="Close sidebar"
            title="Close sidebar"
            className="relative z-20 inline-flex h-10 w-10 shrink-0 touch-manipulation items-center justify-center rounded-xl border border-white/10 bg-white/[0.05] text-white transition hover:bg-white/10 active:scale-95"
            onClick={(event) => {
              event.preventDefault();
              event.stopPropagation();
              closeMobileSidebar();
            }}
            onPointerDown={(event) => {
              event.preventDefault();
              event.stopPropagation();
              closeMobileSidebar();
            }}
            onTouchStart={(event) => {
              event.preventDefault();
              event.stopPropagation();
              closeMobileSidebar();
            }}
          >
            <X className="h-5 w-5" />
          </button>
        ) : (
          <Button
            variant="ghost"
            size="sm"
            aria-label={displayCollapsed ? "Expand sidebar" : "Collapse sidebar"}
            className="h-8 w-8 rounded-lg border border-white/10 bg-white/[0.04] p-0 text-ink-secondary hover:bg-white/10 hover:text-white"
            onClick={() => setIsCollapsed((v) => !v)}
          >
            {displayCollapsed ? (
              <ChevronRight className="h-4 w-4" />
            ) : (
              <ChevronLeft className="h-4 w-4" />
            )}
          </Button>
        )}
      </div>

      <nav aria-label="Primary" className="sidebar-scroll min-h-0 flex-1 overflow-y-auto overflow-x-hidden overscroll-contain px-2 py-3 sm:px-3 sm:py-4">
        {menuSections.map((section, index) => (
          <div key={section.title || "main"} className={index > 0 ? "mt-3" : undefined}>
            {section.title &&
              (displayCollapsed ? (
                index > 0 && <div aria-hidden className="mx-3 mb-3 border-t border-white/[0.06]" />
              ) : (
                <div className="px-2.5 pb-1.5 pt-1 text-[10px] font-semibold uppercase tracking-[0.14em] text-ink-muted/70">
                  {section.title}
                </div>
              ))}
            <div className="space-y-1" role="group" aria-label={section.title || undefined}>
              {section.items.map((item) => (
                <SidebarItem
                  key={item.href}
                  icon={item.icon}
                  label={item.label}
                  href={item.href}
                  isActive={getIsActive(item.href)}
                  isCollapsed={displayCollapsed}
                  onNavigate={isCompactViewport ? closeMobileSidebar : undefined}
                  locked={!isAdminNav && isLockedForPlan(item.feature)}
                />
              ))}
            </div>
          </div>
        ))}
      </nav>

      <div className="shrink-0 space-y-1 border-t border-white/[0.06] bg-navy-900 px-2 py-3 sm:px-3">
        {footerLinks.map((item) => (
          <SidebarItem
            key={item.href}
            icon={item.icon}
            label={item.label}
            href={item.href}
            isActive={getIsActive(item.href)}
            isCollapsed={displayCollapsed}
            onNavigate={isCompactViewport ? closeMobileSidebar : undefined}
          />
        ))}
      </div>
    </aside>
  );
}

"use client";

import { logout } from "@/lib/auth/session";
import { ChevronDown, LogOut, Menu, Settings, User as UserIcon } from "lucide-react";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import NotificationBell from "@/components/layout/NotificationBell";

interface TopbarProps {
  pageTitle?: string;
  onMenuClick?: () => void;
  showMenuButton?: boolean;
}

function getCookie(name: string): string | null {
  if (typeof document === "undefined") return null;
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

export default function Topbar({ pageTitle, onMenuClick, showMenuButton = false }: TopbarProps) {
  const pathname = usePathname();
  const router = useRouter();
  const [isUserOpen, setIsUserOpen] = useState(false);
  const [profile, setProfile] = useState({
    name: "User",
    email: "",
    role: pathname.startsWith("/admin") ? "admin" : "user",
    authProvider: "local",
    avatarUrl: "",
  });
  const userRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const syncProfile = () => {
      const storedUser = typeof window !== "undefined" ? localStorage.getItem("currentUser") : null;
      let nextProfile: any = null;
      if (storedUser) {
        try {
          nextProfile = JSON.parse(storedUser);
        } catch {}
      }

      const email = nextProfile?.email || getCookie("loggedinuseremail") || getCookie("loggedinusername") || "";
      const name =
        nextProfile?.full_name ||
        nextProfile?.fullname ||
        getCookie("loggedinuserfullname") ||
        email?.split("@")[0] ||
        (pathname.startsWith("/admin") ? "Admin User" : "User");
      const role = String(nextProfile?.role || getCookie("loggedinuserroleid") || getCookie("loggedinuserrole") || (pathname.startsWith("/admin") ? "admin" : "user")).toLowerCase();
      const authProvider = String(nextProfile?.auth_provider || "local").toLowerCase();
      const avatarUrl = nextProfile?.avatar_url || "";
      setProfile({ name, email, role, authProvider, avatarUrl });
    };

    syncProfile();
    window.addEventListener("storage", syncProfile);
    const handleClickOutside = (event: MouseEvent) => {
      if (userRef.current && !userRef.current.contains(event.target as Node)) {
        setIsUserOpen(false);
      }
    };
    document.addEventListener("mousedown", handleClickOutside);
    return () => {
      window.removeEventListener("storage", syncProfile);
      document.removeEventListener("mousedown", handleClickOutside);
    };
  }, [pathname]);

  const title = useMemo(() => {
    if (pageTitle) return pageTitle;
    // Skip id segments (UUIDs, numbers) so /backtest-report/<id> reads "Backtest Report".
    const isId = (s: string) => /^\d+$/.test(s) || /^[0-9a-f-]{16,}$/i.test(s) || (/\d/.test(s) && s.length >= 12);
    const segments = pathname.split("/").filter(Boolean).filter((s) => !isId(s));
    const segment = segments.pop() || "dashboard";
    const known: Record<string, string> = {
      myprofile: "My Profile",
      "ai-jobs": "AI Jobs",
      "funded-backtest": "Funded Backtest",
      "funded-history": "Funded History",
      "backtest-history": "Backtest History",
      "market-master": "Market Master",
      admin: "Admin",
      new: segments.length ? `New ${segments[segments.length - 1].replace(/s$/, "").replace(/-/g, " ")}` : "New",
    };
    if (known[segment]) return known[segment].replace(/\b\w/g, (c) => c.toUpperCase());
    return segment
      .split("-")
      .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
      .join(" ");
  }, [pageTitle, pathname]);

  const isAdmin = pathname.startsWith("/admin") || profile.role === "admin" || profile.role === "1";
  const profileHref = isAdmin ? "/admin/profile" : "/profile";
  const settingsHref = isAdmin ? "/admin/settings" : "/settings";
  const avatar = profile.name.charAt(0).toUpperCase();

  const handleLogout = async () => {
    // Revokes the session on the server and clears the HttpOnly cookie.
    await logout();
    router.push(isAdmin ? "/auth/admin-login" : "/auth/login");
  };
  return (
    <header className="sticky top-0 z-30 shrink-0 border-b border-white/[0.06] bg-navy-850/90 backdrop-blur-xl">
      <div className="flex h-16 min-w-0 items-center justify-between gap-2 px-3 sm:h-[72px] sm:gap-3 sm:px-6 lg:px-8">
        {showMenuButton && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label="Open sidebar"
            onClick={onMenuClick}
            className="h-10 w-10 shrink-0 rounded-xl border border-white/10 bg-white/[0.04] p-0 text-white hover:bg-white/10 hover:text-white lg:hidden"
          >
            <Menu className="h-5 w-5" />
          </Button>
        )}
        <div className="flex min-w-0 flex-1 items-center">
          <h1 className="truncate text-base font-semibold leading-tight tracking-tight text-white sm:text-lg lg:text-xl">{title}</h1>
        </div>

        <div className="flex shrink-0 items-center gap-2 sm:gap-3">
          <NotificationBell />

          <div className="relative" ref={userRef}>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setIsUserOpen((v) => !v)}
              aria-haspopup="menu"
              aria-expanded={isUserOpen}
              aria-label="Open account menu"
              className="h-10 gap-2 rounded-xl border border-white/10 bg-white/[0.04] px-1 text-white hover:bg-white/[0.08] hover:text-white sm:h-11 sm:gap-2.5 sm:pl-1 sm:pr-3"
            >
              <div className="flex h-8 w-8 shrink-0 items-center justify-center overflow-hidden rounded-lg bg-gradient-to-br from-brand-purple to-brand-highlight text-sm font-semibold text-white sm:h-9 sm:w-9">
                {profile.avatarUrl ? <img src={profile.avatarUrl} alt="Profile" className="h-full w-full object-cover" /> : avatar}
              </div>
              <div className="hidden text-left leading-tight md:block">
                <div className="max-w-[160px] truncate text-sm font-semibold text-white">{profile.name}</div>
                <div className="text-[11px] font-medium uppercase tracking-wider text-ink-muted">{isAdmin ? "Admin" : "User"}</div>
              </div>
              <ChevronDown className={`hidden h-4 w-4 text-ink-muted transition-transform sm:block ${isUserOpen ? "rotate-180" : ""}`} />
            </Button>

            {isUserOpen && (
              <div role="menu" className="absolute right-0 z-50 mt-2 w-[min(18rem,calc(100vw-24px))] overflow-hidden rounded-2xl border border-white/10 bg-navy-700 shadow-elevated sm:w-72">
                <div className="border-b border-white/[0.08] p-4">
                  <div className="text-sm font-semibold text-white">{profile.name}</div>
                  <div className="truncate text-xs text-ink-secondary">{profile.email || "No email available"}</div>
                  <div className="mt-2 inline-flex rounded-full border border-brand-lavender/25 bg-brand-violet/15 px-2 py-0.5 text-[11px] font-semibold text-violet-200">
                    {profile.authProvider.includes("google") ? "Google Account" : "Local Account"}
                  </div>
                </div>
                <div className="p-2">
                  <button onClick={() => { setIsUserOpen(false); router.push(profileHref); }} role="menuitem" className="flex w-full items-center gap-3 rounded-lg px-3 py-2.5 text-sm text-slate-100 hover:bg-white/[0.06]">
                    <UserIcon className="h-4 w-4" /> Profile
                  </button>
                  <button onClick={() => { setIsUserOpen(false); router.push(settingsHref); }} role="menuitem" className="flex w-full items-center gap-3 rounded-lg px-3 py-2.5 text-sm text-slate-100 hover:bg-white/[0.06]">
                    <Settings className="h-4 w-4" /> Settings
                  </button>
                  <button onClick={handleLogout} role="menuitem" className="flex w-full items-center gap-3 rounded-lg px-3 py-2.5 text-sm text-rose-300 hover:bg-rose-500/10">
                    <LogOut className="h-4 w-4" /> Sign out
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </header>
  );
}

/**
 * In-app User Guide (/help). Article text lives in public/user-guide/<slug>.md, an exact copy of
 * AlgoAgentXAPI/docs/user-guide/<slug>.md. The API indexes the same files for the Support AI Assistant
 * (knowledge/manifest.json, url "/help/<slug>"), and its citations link to "/help/<slug>#<anchor>",
 * so guideSectionAnchor() must stay identical to _slug() in app/services/ai/support/knowledge_base.py.
 */

export type GuideCategory = "getting-started" | "research" | "account" | "help" | "restricted";

export interface GuideArticle {
  slug: string;
  title: string;
  summary: string;
  category: GuideCategory;
  /** Extra words for the search box (title and summary are always searched). */
  keywords: string[];
  /** Shown as a banner: the feature needs a plan and/or administrator approval. */
  access?: string;
}

export const GUIDE_CATEGORIES: Array<{ key: GuideCategory; title: string; description: string }> = [
  { key: "getting-started", title: "Getting Started", description: "Your account and the basics." },
  { key: "research", title: "Strategy & Research", description: "Strategies, backtests and reports." },
  { key: "account", title: "Account & Billing", description: "Credits, plans, profile and settings." },
  { key: "help", title: "Help & Notifications", description: "Support and updates." },
  {
    key: "restricted",
    title: "Restricted Features",
    description: "Enabled only for eligible accounts authorized by an administrator.",
  },
];

const RESTRICTED =
  "Restricted feature: enabled only for eligible accounts that an administrator has authorized. It is not part of standard plans.";

export const GUIDE_ARTICLES: GuideArticle[] = [
  { slug: "getting-started", title: "Getting Started with AlgoAgentX", summary: "What AlgoAgentX does, the four steps from idea to evidence, and where to find each page.", category: "getting-started", keywords: ["overview", "basics", "sidebar", "free plan", "risk"] },
  { slug: "account-sign-in", title: "Sign Up, Log In and Reset Your Password", summary: "Create an account, verify your email, sign in and reset a forgotten password.", category: "getting-started", keywords: ["register", "login", "verify email", "forgot password", "google"] },
  { slug: "dashboard", title: "Dashboard", summary: "Credits, plan, backtest results and recent activity on one page.", category: "getting-started", keywords: ["overview", "quick actions", "best backtest"] },
  { slug: "strategies", title: "Strategies", summary: "Templates, community strategies, and building and verifying your own.", category: "research", keywords: ["template", "indicator builder", "python", "upload", "verify", "publish"] },
  { slug: "strategy-requests", title: "Request a Strategy", summary: "Ask our team to build a strategy from your rules and track its status.", category: "research", keywords: ["request", "clarification", "refinement", "v2", "screenshots"] },
  { slug: "run-a-backtest", title: "Run a Backtest", summary: "Choose a strategy, market and dates, preview the credit cost and run.", category: "research", keywords: ["backtest studio", "preview", "credits", "trading costs", "filters", "date range"] },
  { slug: "backtest-report", title: "Read a Backtest Report", summary: "Metrics, drawdown, equity curve, single trades and exports.", category: "research", keywords: ["drawdown", "profit factor", "sharpe", "expectancy", "pdf", "excel", "csv", "ai analysis"] },
  { slug: "backtest-history", title: "Backtest History", summary: "Compare every run with filters and summary statistics.", category: "research", keywords: ["archive", "filter", "rerun", "export"] },
  { slug: "funded-backtest", title: "Funded (Prop-Firm) Backtest", summary: "Simulate a strategy under funded-account rules and challenge phases.", category: "research", keywords: ["prop firm", "challenge", "phase", "daily drawdown", "funded"] },
  { slug: "reports", title: "Reports", summary: "Year-to-date research summary, downloads, activity and billing history.", category: "research", keywords: ["ytd", "pdf", "excel", "export all csv", "activity"] },
  { slug: "credits-and-plans", title: "Credits and Plans", summary: "How credits pay for backtests, plans, top-ups and checkout.", category: "account", keywords: ["wallet", "subscription", "top up", "pricing", "coupon", "payment", "checkout"] },
  { slug: "profile-and-settings", title: "Profile and Settings", summary: "Update your details, change your password and choose notifications.", category: "account", keywords: ["password", "email notifications", "preferences", "sign out"] },
  { slug: "notifications", title: "Notifications", summary: "In-app updates about support, trading, billing and the system.", category: "help", keywords: ["bell", "unread", "mark read"] },
  { slug: "support", title: "Support: AI Assistant and Tickets", summary: "Get an instant answer or contact the support team.", category: "help", keywords: ["help", "ticket", "assistant", "contact"] },
  { slug: "alerts", title: "Real-Time Price Alerts", summary: "Telegram or WhatsApp alerts when price crosses a level or enters a zone.", category: "restricted", keywords: ["telegram", "whatsapp", "price alert", "zone"], access: "Alerts must be included in your plan and need a connected broker account for live prices. Broker connection is enabled only for accounts an administrator has authorized." },
  { slug: "brokers", title: "Brokers (Approved Accounts Only)", summary: "Connect, test and manage broker accounts.", category: "restricted", keywords: ["mt5", "metatrader", "ctrader", "upstox", "crypto", "api key", "agent token"], access: RESTRICTED },
  { slug: "live-trading", title: "Live Trading Deployments (Approved Accounts Only)", summary: "Run a verified strategy on a connected broker account in DEMO or approved LIVE mode.", category: "restricted", keywords: ["deployment", "demo", "live", "dry test"], access: RESTRICTED },
];

export function findGuideArticle(slug: string): GuideArticle | undefined {
  return GUIDE_ARTICLES.find((article) => article.slug === slug);
}

/** Previous and next article in reading order, for the links at the bottom of an article. */
export function guideNeighbours(slug: string): { previous?: GuideArticle; next?: GuideArticle } {
  const index = GUIDE_ARTICLES.findIndex((article) => article.slug === slug);
  if (index < 0) return {};
  return { previous: GUIDE_ARTICLES[index - 1], next: GUIDE_ARTICLES[index + 1] };
}

/** Same rule as the API's knowledge_base._slug(): lowercase, runs of other characters become "-". */
export function guideSectionAnchor(heading: string): string {
  return heading.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 60) || "section";
}

export function searchGuide(query: string, articles: GuideArticle[] = GUIDE_ARTICLES): GuideArticle[] {
  const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!terms.length) return articles;
  return articles.filter((article) => {
    const haystack = [article.title, article.summary, ...article.keywords].join(" ").toLowerCase();
    return terms.every((term) => haystack.includes(term));
  });
}

/** Removes the leading "# Title" line; the page header already shows the title. */
export function stripGuideTitle(markdown: string): string {
  return markdown.replace(/^﻿?\s*#\s+[^\n]*\n/, "");
}

export const guideArticleUrl = (slug: string) => `/user-guide/${slug}.md`;

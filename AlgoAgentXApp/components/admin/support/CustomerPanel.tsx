"use client";

import { ReactNode, useCallback, useEffect, useState } from "react";
import { AlertCircle, BadgeCheck, CreditCard, History, Loader2, Mail, RefreshCcw, ShieldAlert, UserRound } from "lucide-react";

import { supportApi, AdminCustomerContext } from "@/lib/api/support";
import { categoryLabel, cx, errorMessage, formatDate, labelize, relativeTime, StatusPill } from "./shared";

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex items-start justify-between gap-3 py-1.5 text-xs">
      <span className="shrink-0 text-purple-100/50">{label}</span>
      <span className="min-w-0 break-words text-right text-purple-50/90">{children}</span>
    </div>
  );
}

function Section({ icon, title, children }: { icon: ReactNode; title: string; children: ReactNode }) {
  return (
    <section className="rounded-2xl border border-white/10 bg-white/[0.04] p-3.5">
      <h4 className="mb-1.5 flex items-center gap-2 text-[11px] font-semibold uppercase tracking-wide text-purple-100/60">
        {icon}
        {title}
      </h4>
      {children}
    </section>
  );
}

/**
 * Read-only customer context for the selected ticket. The API only returns
 * support-relevant fields (no passwords, phone numbers, broker credentials or API keys);
 * broker and live-trading data are counts only.
 */
export function CustomerPanel({ ticketId, onOpenTicket }: { ticketId: string; onOpenTicket?: (ticketId: string) => void }) {
  const [data, setData] = useState<AdminCustomerContext | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setData(await supportApi.adminCustomerContext(ticketId));
    } catch (err) {
      setError(errorMessage(err, "Unable to load customer details"));
    } finally {
      setLoading(false);
    }
  }, [ticketId]);

  useEffect(() => {
    setData(null);
    load();
  }, [load]);

  if (loading && !data) {
    return (
      <div className="space-y-3">
        {Array.from({ length: 3 }).map((_, index) => (
          <div key={index} className="h-28 animate-pulse rounded-2xl border border-white/10 bg-white/5" />
        ))}
      </div>
    );
  }

  if (error && !data) {
    return (
      <div className="rounded-2xl border border-rose-300/20 bg-rose-500/10 p-4 text-center text-xs text-rose-100">
        <AlertCircle className="mx-auto mb-2 h-6 w-6" />
        <p>{error}</p>
        <button type="button" onClick={load} className="mt-3 inline-flex items-center gap-1.5 rounded-lg bg-white/10 px-3 py-1.5 font-medium text-white hover:bg-white/15">
          <RefreshCcw className="h-3.5 w-3.5" /> Retry
        </button>
      </div>
    );
  }

  if (!data) return null;
  const { customer, plan, tickets, references } = data;

  return (
    <div className="space-y-3">
      <Section icon={<UserRound className="h-3.5 w-3.5" />} title="Customer">
        <div className="mb-2 flex items-center gap-3">
          <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-gradient-to-br from-brand-purple to-brand-violet text-sm font-bold text-white">
            {(customer.name || customer.email || "?").slice(0, 1).toUpperCase()}
          </div>
          <div className="min-w-0">
            <p className="truncate text-sm font-semibold text-white">{customer.name || "—"}</p>
            <p className="flex items-center gap-1 truncate text-xs text-purple-100/65">
              <Mail className="h-3 w-3 shrink-0" />
              <span className="truncate">{customer.email}</span>
            </p>
          </div>
        </div>
        <Row label="Email verified">
          {customer.email_verified ? (
            <span className="inline-flex items-center gap-1 text-emerald-300"><BadgeCheck className="h-3.5 w-3.5" /> Yes</span>
          ) : (
            <span className="text-amber-300">No</span>
          )}
        </Row>
        {customer.is_active === false && (
          <Row label="Account">
            <span className="inline-flex items-center gap-1 text-rose-300"><ShieldAlert className="h-3.5 w-3.5" /> Disabled</span>
          </Row>
        )}
        <Row label="Sign-in">{labelize(customer.auth_provider || "email")}</Row>
        <Row label="Member since">{customer.created_at ? formatDate(customer.created_at) : "—"}</Row>
        <Row label="Last login">{customer.last_login_at ? relativeTime(customer.last_login_at) : "—"}</Row>
      </Section>

      <Section icon={<CreditCard className="h-3.5 w-3.5" />} title="Plan">
        {plan ? (
          <>
            <Row label="Plan">{labelize(plan.plan_code)}</Row>
            <Row label="Billing">{labelize(plan.billing_period)}</Row>
            <Row label="Subscription">
              <span className={plan.subscription_active ? "text-emerald-300" : "text-amber-300"}>{labelize(plan.subscription_status)}</span>
            </Row>
            {plan.end_at && <Row label="Renews / ends">{formatDate(plan.end_at)}</Row>}
            <Row label="Support level">{labelize(plan.support_level)}</Row>
          </>
        ) : (
          <p className="py-1 text-xs text-purple-100/55">Plan details unavailable.</p>
        )}
      </Section>

      <Section icon={<History className="h-3.5 w-3.5" />} title="Support history">
        <Row label="Tickets">{tickets.total}</Row>
        <Row label="Open">{tickets.open}</Row>
        {references.broker_connections !== null && <Row label="Broker connections">{references.broker_connections}</Row>}
        {references.live_deployments !== null && <Row label="Live deployments">{references.live_deployments}</Row>}
        {tickets.recent.length > 0 && (
          <div className="mt-2 space-y-1.5 border-t border-white/10 pt-2">
            {tickets.recent.map((ticket) => (
              <button
                key={ticket.id}
                type="button"
                onClick={() => onOpenTicket?.(ticket.id)}
                disabled={!onOpenTicket}
                className={cx("w-full rounded-xl border border-white/10 bg-white/[0.03] px-2.5 py-2 text-left transition", onOpenTicket && "hover:bg-white/10")}
              >
                <p className="truncate text-xs font-medium text-white">{ticket.subject}</p>
                <div className="mt-1 flex items-center justify-between gap-2 text-[10px] text-purple-100/50">
                  <span className="truncate">{categoryLabel(ticket.category)} · {relativeTime(ticket.updated_at || ticket.created_at)}</span>
                  <StatusPill status={ticket.status} />
                </div>
              </button>
            ))}
          </div>
        )}
      </Section>

      <p className="flex items-center gap-1.5 px-1 text-[10px] text-purple-100/40">
        {loading && <Loader2 className="h-3 w-3 animate-spin" />}
        Credentials, payment details and broker secrets are never shown here.
      </p>
    </div>
  );
}

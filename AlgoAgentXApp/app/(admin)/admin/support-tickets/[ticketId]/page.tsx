import { redirect } from "next/navigation";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * Legacy link target: admin notifications and emails sent before the deep-link change pointed
 * at /admin/support-tickets/{id}. The admin Support Tickets page opens a ticket from ?ticket={id}.
 */
export default function LegacyAdminSupportTicketRedirect({ params }: { params: { ticketId: string } }) {
  const id = decodeURIComponent(params.ticketId || "");
  redirect(UUID_RE.test(id) ? `/admin/support-tickets?ticket=${id}` : "/admin/support-tickets");
}

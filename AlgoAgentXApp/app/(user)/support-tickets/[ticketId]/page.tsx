import { redirect } from "next/navigation";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * Legacy link target: notifications and emails sent before the deep-link change pointed at
 * /support-tickets/{id}. The Support page opens a ticket from ?ticket={id}.
 */
export default function LegacySupportTicketRedirect({ params }: { params: { ticketId: string } }) {
  const id = decodeURIComponent(params.ticketId || "");
  redirect(UUID_RE.test(id) ? `/support-tickets?ticket=${id}` : "/support-tickets");
}

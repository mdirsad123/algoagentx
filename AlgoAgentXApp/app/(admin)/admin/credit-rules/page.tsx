import { redirect } from "next/navigation";

// Credit expense rules are now managed from Admin Credits ("Manage Credit Rules").
// The middleware redirects this URL on the server; this is a fallback for client navigation.
export default function AdminCreditRulesRedirect() {
  redirect("/admin/credits?rules=open");
}

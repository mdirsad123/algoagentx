import { redirect } from "next/navigation";

/** The old, outdated broker page. Brokers are managed at /brokers. */
export default function BrokerRedirectPage() {
  redirect("/brokers");
}

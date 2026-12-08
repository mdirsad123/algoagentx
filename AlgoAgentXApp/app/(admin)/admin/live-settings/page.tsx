import { redirect } from "next/navigation";

// Live safety settings now live in the "Safety Settings" dialog on Admin Live Trading.
// Keep this URL working for bookmarks and old links.
export default function AdminLiveSettingsRedirect() {
  redirect("/admin/live-trading?settings=open");
}

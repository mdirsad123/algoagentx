import { FeatureGate } from "@/components/feature-access/FeatureGate";

export default function LiveApprovalLayout({ children }: { children: React.ReactNode }) {
  return <FeatureGate feature="live_trading">{children}</FeatureGate>;
}

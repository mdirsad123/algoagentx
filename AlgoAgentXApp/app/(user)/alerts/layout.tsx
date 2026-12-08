import { FeatureGate } from "@/components/feature-access/FeatureGate";

export default function AlertsLayout({ children }: { children: React.ReactNode }) {
  return <FeatureGate feature="alerts">{children}</FeatureGate>;
}

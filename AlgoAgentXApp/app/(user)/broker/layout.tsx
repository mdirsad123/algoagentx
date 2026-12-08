import { FeatureGate } from "@/components/feature-access/FeatureGate";

export default function BrokerLayout({ children }: { children: React.ReactNode }) {
  return <FeatureGate feature="brokers">{children}</FeatureGate>;
}

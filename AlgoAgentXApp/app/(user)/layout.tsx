import AppShell from '@/components/layout/AppShell'
import AuthGate from '@/components/guards/AuthGate'
import { FeatureAccessProvider } from '@/components/feature-access/FeatureAccessProvider'

export default function UserLayout({ children }: { children: React.ReactNode }) {
  return (
    <AuthGate>
      <FeatureAccessProvider>
        <AppShell>{children}</AppShell>
      </FeatureAccessProvider>
    </AuthGate>
  )
}

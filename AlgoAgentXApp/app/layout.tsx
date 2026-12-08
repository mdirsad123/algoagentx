import type { Metadata, Viewport } from "next";
import "./globals.css";
import Providers from "./providers";
import { Toaster } from "sonner";
import { cn } from "../lib/utils";
import { ToastProvider } from "../components/shared/toast";


export const metadata: Metadata = {
  title: "AlgoAgentX - AI Trading Intelligence",
  description: "AI-Powered Trading Intelligence Platform",
  applicationName: "AlgoAgentX",
  icons: {
    icon: [{ url: "/icon.svg", type: "image/svg+xml" }],
    apple: [{ url: "/brand/algoagentx-icon.svg", type: "image/svg+xml" }],
  },
};

export const viewport: Viewport = {
  themeColor: "#090D1B",
  colorScheme: "dark",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" className="dark" suppressHydrationWarning>
      <body
        className={cn("font-sans", {})}
      >
        <ToastProvider>
          <Providers>
            {children}
          </Providers>
          <Toaster richColors theme="dark" />
        </ToastProvider>
      </body>
    </html>
  );
}

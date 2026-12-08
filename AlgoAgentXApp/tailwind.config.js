/**
 * AlgoAgentX design system: Tailwind bindings.
 *
 * Semantic colours (background, card, primary, muted-foreground, ...) resolve to the
 * CSS custom properties declared in app/globals.css, so every shadcn-style class
 * (bg-card, text-muted-foreground, border-border, bg-popover, ring-ring ...) follows
 * one palette. `brand` and `navy` expose the raw palette for explicit use; keep
 * components/ui/design-tokens.ts in sync with these values.
 */
const withAlpha = (name) => `hsl(var(--${name}) / <alpha-value>)`;

module.exports = {
  // The app is dark-only: <html class="dark"> enables every dark: variant.
  darkMode: "class",
  content: [
    "./app/**/*.{js,ts,jsx,tsx,mdx}",
    "./components/**/*.{js,ts,jsx,tsx,mdx}",
    "./contexts/**/*.{js,ts,jsx,tsx,mdx}",
    "./features/**/*.{js,ts,jsx,tsx,mdx}",
    "./hooks/**/*.{js,ts,jsx,tsx,mdx}",
    "./lib/**/*.{js,ts,jsx,tsx,mdx}",
    "./stores/**/*.{js,ts,jsx,tsx,mdx}",
    "./types/**/*.{js,ts,jsx,tsx,mdx}",
    "./pages/**/*.{js,ts,jsx,tsx,mdx}",
  ],
  theme: {
    extend: {
      colors: {
        background: withAlpha("background"),
        foreground: withAlpha("foreground"),
        card: { DEFAULT: withAlpha("card"), foreground: withAlpha("card-foreground") },
        popover: { DEFAULT: withAlpha("popover"), foreground: withAlpha("popover-foreground") },
        primary: { DEFAULT: withAlpha("primary"), foreground: withAlpha("primary-foreground") },
        secondary: { DEFAULT: withAlpha("secondary"), foreground: withAlpha("secondary-foreground") },
        muted: { DEFAULT: withAlpha("muted"), foreground: withAlpha("muted-foreground") },
        accent: { DEFAULT: withAlpha("accent"), foreground: withAlpha("accent-foreground") },
        destructive: { DEFAULT: withAlpha("destructive"), foreground: withAlpha("destructive-foreground") },
        success: { DEFAULT: withAlpha("success"), foreground: withAlpha("success-foreground") },
        warning: { DEFAULT: withAlpha("warning"), foreground: withAlpha("warning-foreground") },
        info: { DEFAULT: withAlpha("info"), foreground: withAlpha("info-foreground") },
        border: withAlpha("border"),
        input: withAlpha("input"),
        ring: withAlpha("ring"),
        brand: {
          purple: "#7C3AED",
          violet: "#8B5CF6",
          lavender: "#A78BFA",
          highlight: "#C084FC",
        },
        navy: {
          950: "#090D1B",
          900: "#0D1224",
          850: "#10162A",
          800: "#141B30",
          700: "#1C2540",
          600: "#26304D",
        },
        ink: {
          primary: "#F8FAFC",
          secondary: "#AAB3C5",
          muted: "#8490A7",
        },
      },
      fontFamily: {
        sans: [
          "Inter",
          "ui-sans-serif",
          "system-ui",
          "-apple-system",
          "Segoe UI",
          "Roboto",
          "Helvetica Neue",
          "Arial",
          "sans-serif",
        ],
      },
      boxShadow: {
        card: "0 1px 0 0 rgba(255,255,255,0.04) inset, 0 12px 32px -12px rgba(2,6,23,0.65)",
        elevated: "0 1px 0 0 rgba(255,255,255,0.05) inset, 0 24px 48px -16px rgba(2,6,23,0.75)",
        glow: "0 8px 24px -8px rgba(124,58,237,0.55)",
      },
      backgroundImage: {
        "brand-gradient": "linear-gradient(135deg, #7C3AED 0%, #8B5CF6 55%, #A78BFA 100%)",
      },
    },
  },
  plugins: [],
};

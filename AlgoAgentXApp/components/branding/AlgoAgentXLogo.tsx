import React from "react";

export const ALGOAGENTX_ICON_SRC = "/brand/algoagentx-icon.svg";
export const ALGOAGENTX_ICON_MONO_SRC = "/brand/algoagentx-icon-mono.svg";

type LogoSize = "sm" | "md" | "lg" | "xl" | number;

interface AlgoAgentXLogoProps {
  /** icon = icon only, wordmark = text only, full = icon + wordmark, compact = sidebar-sized icon + wordmark (+ optional subtitle) */
  variant?: "icon" | "wordmark" | "full" | "compact";
  /** Preset size or exact icon size in px. */
  size?: LogoSize;
  /** Applied to the icon. */
  className?: string;
  /** Applied to the wordmark text. */
  wordmarkClassName?: string;
  /** Applied to the wrapper of full/compact variants. */
  containerClassName?: string;
  /** Optional line under the wordmark (compact variant). */
  subtitle?: React.ReactNode;
  subtitleClassName?: string;
  /** Use the monochrome icon. */
  mono?: boolean;
  alt?: string;
}

const presetPx: Record<Exclude<LogoSize, number>, number> = {
  sm: 24,
  md: 32,
  lg: 40,
  xl: 56,
};

const textSize: Record<Exclude<LogoSize, number>, string> = {
  sm: "text-sm",
  md: "text-base",
  lg: "text-lg",
  xl: "text-2xl",
};

export function AlgoAgentXIcon({
  size = "md",
  className = "",
  mono = false,
  alt = "AlgoAgentX",
}: Pick<AlgoAgentXLogoProps, "size" | "className" | "mono" | "alt">) {
  const px = typeof size === "number" ? size : presetPx[size];
  return (
    // eslint-disable-next-line @next/next/no-img-element
    <img
      src={mono ? ALGOAGENTX_ICON_MONO_SRC : ALGOAGENTX_ICON_SRC}
      alt={alt}
      width={px}
      height={px}
      draggable={false}
      style={mono ? undefined : { borderRadius: "21.875%" }}
      className={`shrink-0 select-none ${className}`}
    />
  );
}

export function AlgoAgentXLogo({
  variant = "full",
  size = "md",
  className = "",
  wordmarkClassName = "",
  containerClassName = "",
  subtitle,
  subtitleClassName = "",
  mono = false,
  alt,
}: AlgoAgentXLogoProps) {
  const text = typeof size === "number" ? "text-base" : textSize[size];

  const icon = (
    <AlgoAgentXIcon
      size={size}
      className={className}
      mono={mono}
      alt={alt ?? (variant === "icon" ? "AlgoAgentX" : "")}
    />
  );

  const wordmark = (
    <span className={`font-semibold tracking-tight text-white ${text} ${wordmarkClassName}`}>
      AlgoAgentX
    </span>
  );

  switch (variant) {
    case "icon":
      return icon;
    case "wordmark":
      return wordmark;
    case "compact":
      return (
        <div className={`flex min-w-0 items-center gap-3 ${containerClassName}`}>
          {icon}
          <div className="min-w-0">
            <div className={`truncate font-bold text-white ${wordmarkClassName}`}>AlgoAgentX</div>
            {subtitle ? <div className={`truncate ${subtitleClassName}`}>{subtitle}</div> : null}
          </div>
        </div>
      );
    case "full":
    default:
      return (
        <div className={`flex items-center gap-3 ${containerClassName}`}>
          {icon}
          {wordmark}
        </div>
      );
  }
}

export default AlgoAgentXLogo;

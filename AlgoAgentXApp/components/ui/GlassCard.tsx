import React from "react";
import { cn } from "@/lib/utils";

interface GlassCardProps {
  children?: React.ReactNode;
  className?: string;
  hoverEffect?: boolean;
  depth?: 1 | 2 | 3 | 4 | 5;
  floating?: boolean;
}

export const GlassCard: React.FC<GlassCardProps> = ({
  children,
  className = "",
  hoverEffect = true,
  depth = 1,
  floating = false,
}) => {
  return (
    <div
      className={cn(
        "glass-card rounded-2xl",
        hoverEffect && "hover:border-white/[0.16]",
        floating && "float-glass",
        `depth-${depth}`,
        className
      )}
    >
      {children}
    </div>
  );
};

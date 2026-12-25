import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/cn";

export const badgeVariants = cva(
  "inline-flex items-center gap-1 whitespace-nowrap rounded border px-1.5 py-0.5 text-[11px] font-semibold leading-tight",
  {
    variants: {
      tone: {
        neutral: "border-line bg-subtle text-ink-subtle",
        ok: "border-ok-border bg-ok-bg text-ok-text",
        warn: "border-warn-border bg-warn-bg text-warn-text",
        danger: "border-danger-border bg-danger-bg text-danger-text-strong",
        pill: "border-transparent bg-subtle text-ink-muted text-xs font-medium px-2 py-0.5",
      },
    },
    defaultVariants: {
      tone: "neutral",
    },
  },
);

export interface BadgeProps
  extends React.HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof badgeVariants> {}

export function Badge({ className, tone, ...props }: BadgeProps) {
  return <span className={cn(badgeVariants({ tone }), className)} {...props} />;
}

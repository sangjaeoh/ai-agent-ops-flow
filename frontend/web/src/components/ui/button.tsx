import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/cn";

export const buttonVariants = cva(
  "inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-lg border border-transparent font-medium transition-colors cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed text-[13px]",
  {
    variants: {
      variant: {
        primary: "bg-ink text-white hover:bg-ink-hover",
        secondary: "bg-surface text-ink border-line hover:bg-subtle hover:border-line-strong",
        ghost: "bg-transparent text-ink-muted hover:bg-subtle hover:text-ink",
        "danger-outline":
          "bg-surface text-danger-text border-danger-border hover:bg-danger-bg hover:border-danger-dot hover:text-danger-text-strong",
        "danger-solid": "bg-danger-solid text-white hover:bg-danger-solid-hover",
      },
      size: {
        default: "min-h-8 px-3 py-1.5",
        xs: "min-h-[30px] px-2.5 py-1 text-xs rounded-md",
        "icon-sm": "h-[30px] w-[30px] p-0 rounded-md",
      },
    },
    defaultVariants: {
      variant: "secondary",
      size: "default",
    },
  },
);

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, type = "button", ...props }, ref) => (
    <button
      ref={ref}
      type={type}
      className={cn(buttonVariants({ variant, size }), className)}
      {...props}
    />
  ),
);
Button.displayName = "Button";

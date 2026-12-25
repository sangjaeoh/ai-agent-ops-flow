import * as React from "react";
import { cn } from "@/lib/cn";

export interface SelectProps extends React.SelectHTMLAttributes<HTMLSelectElement> {
  compact?: boolean;
}

export const Select = React.forwardRef<HTMLSelectElement, SelectProps>(
  ({ className, compact = false, ...props }, ref) => (
    <select
      ref={ref}
      className={cn(
        "border border-line bg-surface text-ink transition-colors focus:border-ink aria-[invalid=true]:border-danger-dot cursor-pointer disabled:opacity-55 disabled:cursor-not-allowed",
        compact
          ? "h-[30px] rounded-md px-2 text-xs text-ink-secondary whitespace-nowrap flex-none"
          : "h-[38px] w-full rounded-lg px-2.5 text-sm",
        className,
      )}
      {...props}
    />
  ),
);
Select.displayName = "Select";

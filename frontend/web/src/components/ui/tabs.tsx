"use client";

import * as React from "react";
import { cn } from "@/lib/cn";

export interface TabOption<T extends string> {
  value: T;
  label: string;
  count?: number;
  dotTone?: "warn" | "danger" | "ok" | null;
}

export interface HairlineTabsProps<T extends string> {
  ariaLabel: string;
  options: readonly TabOption<T>[];
  value: T;
  onChange: (next: T) => void;
  className?: string;
}

export function HairlineTabs<T extends string>({
  ariaLabel,
  options,
  value,
  onChange,
  className,
}: HairlineTabsProps<T>) {
  return (
    <div
      role="group"
      aria-label={ariaLabel}
      className={cn("inline-flex items-stretch self-stretch gap-3.5 flex-none", className)}
    >
      {options.map((opt) => {
        const active = opt.value === value;
        return (
          <button
            key={opt.value}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(opt.value)}
            className={cn(
              "inline-flex items-center gap-1.5 border-b-2 -mb-px px-0.5 py-1.5 text-[13px] whitespace-nowrap cursor-pointer transition-colors",
              active
                ? "border-ink font-semibold text-ink"
                : "border-transparent font-medium text-ink-subtle hover:text-ink",
            )}
          >
            {opt.dotTone ? (
              <span
                aria-hidden="true"
                className={cn(
                  "dot",
                  opt.dotTone === "warn" && "dot-warn",
                  opt.dotTone === "danger" && "dot-danger",
                  opt.dotTone === "ok" && "dot-ok",
                )}
              />
            ) : null}
            <span>{opt.label}</span>
            {typeof opt.count === "number" ? (
              <span className="num-tabular text-xs">{opt.count}</span>
            ) : null}
          </button>
        );
      })}
    </div>
  );
}

export interface SegmentedSwitchProps<T extends string> {
  ariaLabel: string;
  options: readonly { value: T; label: string }[];
  value: T;
  onChange: (next: T) => void;
  className?: string;
}

export function SegmentedSwitch<T extends string>({
  ariaLabel,
  options,
  value,
  onChange,
  className,
}: SegmentedSwitchProps<T>) {
  return (
    <div
      role="group"
      aria-label={ariaLabel}
      className={cn(
        "inline-flex items-stretch h-[30px] p-0.5 rounded-md bg-subtle border border-line-subtle",
        className,
      )}
    >
      {options.map((opt) => {
        const active = opt.value === value;
        return (
          <button
            key={opt.value}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(opt.value)}
            className={cn(
              "inline-flex items-center h-full px-2.5 rounded-[4px] text-xs whitespace-nowrap cursor-pointer transition-colors",
              active
                ? "bg-surface text-ink font-semibold shadow-xs"
                : "bg-transparent text-ink-subtle font-medium hover:text-ink",
            )}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}

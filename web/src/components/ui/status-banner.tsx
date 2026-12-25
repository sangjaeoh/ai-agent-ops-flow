"use client";

import * as React from "react";
import { Button, type ButtonProps } from "@/components/ui/button";
import { cn } from "@/lib/cn";

export type BannerTone = "error" | "warn" | "ok" | "neutral";

export interface BannerAction {
  label: string;
  variant?: ButtonProps["variant"];
  onClick: () => void;
}

export interface StatusBannerProps {
  tone: BannerTone;
  message: string;
  actions?: readonly BannerAction[];
  onDismiss?: () => void;
  className?: string;
}

const TONE_CLASS: Record<BannerTone, string> = {
  error: "bg-danger-bg border-danger-border text-danger-text-strong",
  warn: "bg-warn-bg border-warn-border text-warn-text",
  ok: "bg-ok-bg border-ok-border text-ok-text",
  neutral: "bg-recessed border-line text-ink-secondary",
};

const DOT_CLASS: Record<BannerTone, string> = {
  error: "dot dot-danger",
  warn: "dot dot-warn",
  ok: "dot dot-ok",
  neutral: "dot",
};

export function StatusBanner({
  tone,
  message,
  actions,
  onDismiss,
  className,
}: StatusBannerProps) {
  if (!message) {
    return null;
  }

  return (
    <div
      role={tone === "error" || tone === "warn" ? "alert" : "status"}
      aria-live={tone === "error" || tone === "warn" ? "assertive" : "polite"}
      className={cn(
        "flex items-center justify-between gap-3 flex-wrap rounded-lg border px-3 py-2 text-[13px]",
        TONE_CLASS[tone],
        className,
      )}
    >
      <div className="inline-flex items-center gap-2 min-w-0">
        <span className={DOT_CLASS[tone]} aria-hidden="true" />
        <span>{message}</span>
      </div>
      {(actions && actions.length > 0) || onDismiss ? (
        <div className="inline-flex items-center gap-1.5 flex-wrap flex-none">
          {actions?.map((act) => (
            <Button
              key={act.label}
              variant={act.variant ?? "secondary"}
              size="xs"
              onClick={act.onClick}
            >
              {act.label}
            </Button>
          ))}
          {onDismiss ? (
            <Button variant="ghost" size="xs" onClick={onDismiss}>
              닫기
            </Button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

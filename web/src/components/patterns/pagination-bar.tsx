"use client";

import * as React from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/cn";

export type PaginationSlot = number | "ellipsis";

export function buildPaginationNumbers(
  currentPage: number,
  totalPages: number,
): PaginationSlot[] {
  const total = Math.max(0, Number(totalPages) || 0);
  if (total <= 0) {
    return [];
  }
  const current = Math.min(Math.max(1, Number(currentPage) || 1), total);
  if (total <= 7) {
    return Array.from({ length: total }, (_, idx) => idx + 1);
  }

  const pages: PaginationSlot[] = [1];
  const start = Math.max(2, current - 1);
  const end = Math.min(total - 1, current + 1);

  if (start > 2) {
    pages.push("ellipsis");
  }
  for (let p = start; p <= end; p += 1) {
    pages.push(p);
  }
  if (end < total - 1) {
    pages.push("ellipsis");
  }
  pages.push(total);
  return pages;
}

export interface PaginationBarProps {
  ariaLabel: string;
  page: number;
  totalItems: number;
  totalPages: number;
  hasPrev: boolean;
  hasNext: boolean;
  pausedNotice?: string;
  onGoPage: (nextPage: number) => void;
  onGoFirst?: () => void;
  className?: string;
}

export function PaginationBar({
  ariaLabel,
  page,
  totalItems,
  totalPages,
  hasPrev,
  hasNext,
  pausedNotice = "",
  onGoPage,
  onGoFirst,
  className,
}: PaginationBarProps) {
  const safeTotalItems = Math.max(0, Number(totalItems) || 0);
  const safeTotalPages = Math.max(0, Number(totalPages) || 0);
  const safePage = Math.max(1, Number(page) || 1);

  if (safeTotalItems === 0 && !pausedNotice) {
    return null;
  }

  const slots = buildPaginationNumbers(safePage, safeTotalPages);

  return (
    <nav
      aria-label={ariaLabel}
      className={cn(
        "pagination-bar flex-none flex items-center justify-between gap-3 flex-wrap px-5 py-2.5 border-t border-line bg-surface text-xs text-ink-subtle",
        className,
      )}
    >
      <div className="inline-flex items-center gap-2 flex-wrap">
        <span className="num-tabular">
          {safeTotalPages > 0
            ? `총 ${safeTotalItems}건 · ${safePage} / ${safeTotalPages}페이지`
            : `총 ${safeTotalItems}건`}
        </span>
        {pausedNotice ? (
          <>
            <span className="text-warn-text font-medium">{pausedNotice}</span>
            {onGoFirst ? (
              <Button variant="secondary" size="xs" onClick={onGoFirst}>
                1페이지로
              </Button>
            ) : null}
          </>
        ) : null}
      </div>

      <div className="inline-flex items-center gap-1">
        <button
          type="button"
          disabled={!hasPrev}
          onClick={() => hasPrev && onGoPage(Math.max(1, safePage - 1))}
          className="min-w-[30px] h-[30px] px-2 rounded-md border border-line bg-surface text-ink-muted font-medium cursor-pointer transition-colors hover:bg-recessed hover:text-ink disabled:opacity-45 disabled:cursor-default"
        >
          이전
        </button>

        {slots.map((slot, idx) =>
          slot === "ellipsis" ? (
            <span
              key={`ellipsis-${idx}`}
              aria-hidden="true"
              className="px-1 text-ink-faint"
            >
              …
            </span>
          ) : (
            <button
              key={slot}
              type="button"
              aria-current={slot === safePage ? "page" : undefined}
              disabled={slot === safePage}
              onClick={() => onGoPage(slot)}
              className={cn(
                "min-w-[30px] h-[30px] px-2 rounded-md border num-tabular font-medium transition-colors",
                slot === safePage
                  ? "bg-ink border-ink text-white font-semibold cursor-default"
                  : "border-line bg-surface text-ink-muted cursor-pointer hover:bg-recessed hover:text-ink",
              )}
            >
              {slot}
            </button>
          ),
        )}

        <button
          type="button"
          disabled={!hasNext}
          onClick={() => hasNext && onGoPage(safePage + 1)}
          className="min-w-[30px] h-[30px] px-2 rounded-md border border-line bg-surface text-ink-muted font-medium cursor-pointer transition-colors hover:bg-recessed hover:text-ink disabled:opacity-45 disabled:cursor-default"
        >
          다음
        </button>
      </div>
    </nav>
  );
}

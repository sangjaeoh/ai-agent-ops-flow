"use client";

import * as React from "react";
import { ArrowUpRight, BookOpen, ChevronRight } from "lucide-react";
import {
  type CitationItemInput,
  type CitationTarget,
  groupCitationsByDocument,
} from "@/lib/config";
import { GuardedLink } from "@/providers/navigation-guard-provider";

function buildCitationHref(target: CitationTarget | null): string | null {
  if (!target?.key) {
    return null;
  }
  if (target.type === "POLICY_DOC") {
    return `/policies/doc/${encodeURIComponent(target.key)}`;
  }
  if (target.type === "BOARD_POST") {
    return `/posts/${encodeURIComponent(target.key)}`;
  }
  return null;
}

export interface CitationDisclosureProps {
  items: readonly CitationItemInput[];
}

export const CitationDisclosure = React.memo(function CitationDisclosure({
  items,
}: CitationDisclosureProps) {
  const docs = React.useMemo(() => groupCitationsByDocument(items), [items]);

  if (docs.length === 0) {
    return null;
  }

  return (
    <details open className="citations-box mt-0.5">
      <summary className="inline-flex items-center gap-1.5 py-0.5 pr-1.5 text-xs font-medium text-ink-subtle cursor-pointer list-none select-none hover:text-ink transition-colors">
        <BookOpen className="h-3 w-3 flex-none" aria-hidden="true" />
        <span>참조 문서 {docs.length}건</span>
        <ChevronRight className="h-3 w-3 chevron flex-none" aria-hidden="true" />
      </summary>

      <ul className="list-none mt-1.5 mb-0 ml-1.5 pl-3.5 py-0.5 border-l border-line flex flex-col gap-1">
        {docs.map((doc) => {
          const href = buildCitationHref(doc.target);
          const kindLabel = doc.sourceType === "POLICY_DOC" ? "규정" : "게시글";
          const codeText =
            doc.displayCode && doc.chunkCount > 1
              ? `${doc.displayCode} (${doc.chunkCount}곳)`
              : doc.displayCode;
          const itemKey = `${doc.sourceType}:${doc.target?.key ?? doc.displayCode}:${doc.title}`;

          const content = (
            <>
              <span className="text-xs text-ink-subtle">{kindLabel}</span>
              <span className="text-ink-zero" aria-hidden="true">
                ·
              </span>
              <span className="font-medium text-ink">{doc.title}</span>
              {codeText ? (
                <>
                  <span className="text-ink-zero" aria-hidden="true">
                    ·
                  </span>
                  <span className="text-xs num-tabular text-ink-faint">{codeText}</span>
                </>
              ) : null}
              <ArrowUpRight className="h-3 w-3 flex-none" aria-hidden="true" />
            </>
          );

          return (
            <li
              key={itemKey}
              className="flex items-center justify-between gap-3"
            >
              {href ? (
                <GuardedLink
                  href={href}
                  title="문서 열기"
                  className="-ml-1.5 px-1.5 py-1 rounded text-[13px] text-ink-secondary no-underline inline-flex items-center gap-1.5 min-w-0 flex-wrap hover:bg-subtle hover:text-ink transition-colors"
                >
                  {content}
                </GuardedLink>
              ) : (
                <span className="-ml-1.5 px-1.5 py-1 rounded text-[13px] text-ink-secondary inline-flex items-center gap-1.5 min-w-0 flex-wrap">
                  {content}
                </span>
              )}
              {typeof doc.score === "number" ? (
                <span className="text-xs num-tabular text-ink-zero whitespace-nowrap">
                  {doc.score.toFixed(2)}
                </span>
              ) : null}
            </li>
          );
        })}
      </ul>
    </details>
  );
});

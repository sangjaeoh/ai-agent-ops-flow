import * as React from "react";
import { MarkdownView } from "@/components/ui/markdown-view";

export interface DocumentArticleProps {
  title: string;
  meta: string;
  markdown: string;
}

export function DocumentArticle({ title, meta, markdown }: DocumentArticleProps) {
  return (
    <article className="flex flex-col gap-4">
      <div className="flex flex-col gap-1.5 pb-4 border-b border-line-subtle">
        <h2 className="m-0 text-[19px] font-semibold tracking-tight text-ink leading-snug">
          {title}
        </h2>
        <div className="text-[13px] text-ink-subtle">{meta}</div>
      </div>
      <MarkdownView markdown={markdown} />
    </article>
  );
}

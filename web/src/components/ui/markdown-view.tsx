"use client";

import * as React from "react";
import { cn } from "@/lib/cn";
import {
  type InlineNode,
  type MarkdownBlock,
  parseMarkdownBlocks,
} from "@/lib/markdown";

function renderInlineNodes(nodes: readonly InlineNode[], keyPrefix: string): React.ReactNode {
  return nodes.map((node, index) => {
    const key = `${keyPrefix}-${index}`;
    switch (node.type) {
      case "text":
        return <React.Fragment key={key}>{node.text}</React.Fragment>;
      case "code":
        return <code key={key}>{node.text}</code>;
      case "link":
        return (
          <a key={key} href={node.href} target="_blank" rel="noopener noreferrer">
            {renderInlineNodes(node.children, key)}
          </a>
        );
      case "strong":
        return <strong key={key}>{renderInlineNodes(node.children, key)}</strong>;
      case "em":
        return <em key={key}>{renderInlineNodes(node.children, key)}</em>;
    }
  });
}

const MarkdownBlockView = React.memo(function MarkdownBlockView({
  block,
}: {
  block: MarkdownBlock;
}) {
  switch (block.kind) {
    case "heading": {
      const children = renderInlineNodes(block.children, "h");
      switch (block.level) {
        case 1:
          return <h1>{children}</h1>;
        case 2:
          return <h2>{children}</h2>;
        case 3:
          return <h3>{children}</h3>;
        case 4:
          return <h4>{children}</h4>;
        case 5:
          return <h5>{children}</h5>;
        case 6:
          return <h6>{children}</h6>;
      }
    }
    case "hr":
      return <hr />;
    case "code":
      return (
        <pre className="md-code-block" data-lang={block.lang || undefined}>
          <code>{block.code}</code>
        </pre>
      );
    case "table":
      return (
        <div className="md-table-wrap">
          <table className="md-table">
            <thead>
              <tr>
                {block.headers.map((cell, i) => (
                  <th key={i} scope="col">
                    {renderInlineNodes(cell, `th-${i}`)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {block.rows.map((row, rIdx) => (
                <tr key={rIdx}>
                  {row.map((cell, cIdx) => (
                    <td key={cIdx}>{renderInlineNodes(cell, `td-${rIdx}-${cIdx}`)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    case "blockquote":
      return (
        <blockquote>
          {block.blocks.map((inner, i) => (
            <MarkdownBlockView key={`${i}:${inner.key}`} block={inner} />
          ))}
        </blockquote>
      );
    case "ul":
      return (
        <ul>
          {block.items.map((item, i) => (
            <li key={i}>{renderInlineNodes(item, `ul-${i}`)}</li>
          ))}
        </ul>
      );
    case "ol":
      return (
        <ol>
          {block.items.map((item, i) => (
            <li key={i}>{renderInlineNodes(item, `ol-${i}`)}</li>
          ))}
        </ol>
      );
    case "p":
      return (
        <p>
          {block.lines.map((line, i) => (
            <React.Fragment key={i}>
              {i > 0 ? <br /> : null}
              {renderInlineNodes(line, `p-${i}`)}
            </React.Fragment>
          ))}
        </p>
      );
  }
});

export interface MarkdownViewProps {
  markdown: string;
  className?: string;
}

export const MarkdownView = React.memo(function MarkdownView({
  markdown,
  className,
}: MarkdownViewProps) {
  const blocks = React.useMemo(() => parseMarkdownBlocks(markdown), [markdown]);

  return (
    <div className={cn("md-body", className)}>
      {blocks.map((block, index) => (
        <MarkdownBlockView key={`${index}:${block.key}`} block={block} />
      ))}
    </div>
  );
});

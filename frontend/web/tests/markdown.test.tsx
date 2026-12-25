import * as React from "react";
import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { MarkdownView } from "@/components/ui/markdown-view";
import { isSafeHttpUrl, parseInlineTokens, parseMarkdownBlocks } from "@/lib/markdown";

describe("Safe Markdown AST parser & React renderer", () => {
  it("allows only http and https protocols in isSafeHttpUrl", () => {
    expect(isSafeHttpUrl("https://example.com/docs")).toBe(true);
    expect(isSafeHttpUrl("http://localhost:8000/api")).toBe(true);
    expect(isSafeHttpUrl("javascript:alert(1)")).toBe(false);
    expect(isSafeHttpUrl("JAVASCRIPT:alert(1)")).toBe(false);
    expect(isSafeHttpUrl("data:text/html,<script>alert(1)</script>")).toBe(false);
    expect(isSafeHttpUrl("vbscript:msgbox(1)")).toBe(false);
    expect(isSafeHttpUrl("/relative/path")).toBe(false);
  });

  it("renders headings h1-h6, paragraphs, inline styles, and preserves snake_case underscores", () => {
    const { container } = render(
      <MarkdownView
        markdown={
          "# 제목1\n## 제목2\n###### 제목6\n\n**굵은** 글씨와 *기울임*, `ops_db_test`, thread_id_value 와 _강조_"
        }
      />,
    );

    expect(container.querySelector("h1")?.textContent).toBe("제목1");
    expect(container.querySelector("h2")?.textContent).toBe("제목2");
    expect(container.querySelector("h6")?.textContent).toBe("제목6");
    expect(container.querySelector("strong")?.textContent).toBe("굵은");
    const ems = Array.from(container.querySelectorAll("em")).map((e) => e.textContent);
    expect(ems).toEqual(["기울임", "강조"]);
    expect(container.querySelector("code")?.textContent).toBe("ops_db_test");
    expect(container.textContent).toContain("thread_id_value");
  });

  it("renders fenced code blocks including unclosed streaming blocks and blank lines", () => {
    const { container } = render(
      <MarkdownView
        markdown={"```python\nprint('hello')\n```\n\n```js\nconst a = 1;\n\nconst b = 2;"}
      />,
    );
    const pres = container.querySelectorAll("pre.md-code-block");
    expect(pres).toHaveLength(2);
    expect(pres[0]?.getAttribute("data-lang")).toBe("python");
    expect(pres[0]?.querySelector("code")?.textContent).toBe("print('hello')");
    expect(pres[1]?.getAttribute("data-lang")).toBe("js");
    expect(pres[1]?.querySelector("code")?.textContent).toBe("const a = 1;\n\nconst b = 2;");
  });

  it("renders ul, ol, blockquotes, hr, and GFM pipe tables with escaped pipes", () => {
    const { container } = render(
      <MarkdownView
        markdown={
          "- 항목 A\n- 항목 B\n\n1. 첫째\n2. 둘째\n\n> 인용문 **중요**\n\n---\n\n| 항목 | 한도 |\n| :--- | :--- |\n| 식대\\|점심 | **20,000원** |"
        }
      />,
    );
    expect(container.querySelectorAll("ul > li")).toHaveLength(2);
    expect(container.querySelectorAll("ol > li")).toHaveLength(2);
    expect(container.querySelector("blockquote strong")?.textContent).toBe("중요");
    expect(container.querySelector("hr")).not.toBeNull();
    expect(
      Array.from(container.querySelectorAll("table.md-table th")).map((n) => n.textContent),
    ).toEqual(["항목", "한도"]);
    expect(
      Array.from(container.querySelectorAll("table.md-table td")).map((n) => n.textContent),
    ).toEqual(["식대|점심", "20,000원"]);
  });

  it("sanitizes unsafe link schemes and raw HTML across chunk-split streaming frames", () => {
    const chunks = [
      "안내 문단\n\n[안전](https://example.com) ",
      "[위험](java",
      "script:alert(1)) ",
      "<scr",
      "ipt>alert(1)</script>",
    ];

    let accumulated = "";
    const { container, rerender } = render(<MarkdownView markdown="" />);
    for (const chunk of chunks) {
      accumulated += chunk;
      rerender(<MarkdownView markdown={accumulated} />);

      expect(container.querySelectorAll("script")).toHaveLength(0);
      const links = Array.from(container.querySelectorAll("a"));
      for (const link of links) {
        expect(link.getAttribute("href")).toBe("https://example.com/");
        expect(link.getAttribute("rel")).toBe("noopener noreferrer");
        expect(link.getAttribute("target")).toBe("_blank");
      }
    }
    expect(container.textContent).toContain("[위험](javascript:alert(1))");
    expect(container.textContent).toContain("<script>alert(1)</script>");
  });

  it("normalizes CRLF identically to LF and preserves leading block DOM nodes across incremental updates", () => {
    const crlfBlocks = parseMarkdownBlocks("# 제목\r\n\r\n첫 문단\r\n\r\n- 항목 1");
    const lfBlocks = parseMarkdownBlocks("# 제목\n\n첫 문단\n\n- 항목 1");
    expect(crlfBlocks).toEqual(lfBlocks);

    const { container, rerender } = render(
      <MarkdownView markdown={"# 안내 제목\n\n첫 번째 문단입니다."} />,
    );
    const mdRoot = container.querySelector(".md-body")!;
    const firstHeading = mdRoot.children[0];
    const firstPara = mdRoot.children[1];

    rerender(
      <MarkdownView markdown={"# 안내 제목\n\n첫 번째 문단입니다.\n\n- 항목 1\n- 항목 2"} />,
    );
    expect(mdRoot.children[0]).toBe(firstHeading);
    expect(mdRoot.children[1]).toBe(firstPara);
    expect(mdRoot.children[2]?.tagName.toLowerCase()).toBe("ul");
  });

  it("bounds deeply nested blockquotes to prevent stack overflow while preserving content", () => {
    const deepInput = `${">".repeat(20_000)} 깊은 인용문`;
    const blocks = parseMarkdownBlocks(deepInput);
    expect(blocks).toHaveLength(1);

    let depth = 0;
    let current = blocks[0];
    while (current && current.kind === "blockquote") {
      depth += 1;
      current = current.blocks[0];
    }
    expect(depth).toBe(8);
    expect(current?.kind).toBe("p");

    const { container } = render(<MarkdownView markdown={deepInput} />);
    expect(container.querySelectorAll("blockquote")).toHaveLength(8);
    expect(container.textContent).toContain("깊은 인용문");
  });

  it("handles pathological whitespace before table separator check in linear time", () => {
    const start = performance.now();
    const blocks = parseMarkdownBlocks(`a | b\n${" ".repeat(50_000)}X`);
    const elapsedMs = performance.now() - start;

    expect(blocks).toHaveLength(1);
    expect(blocks[0]?.kind).toBe("p");
    expect(elapsedMs).toBeLessThan(100);
  });

  it("handles pathological unclosed inline link inputs in linear time while preserving normal links", () => {
    const bracketFlood = "[".repeat(40_000);
    const startBrackets = performance.now();
    const bracketNodes = parseInlineTokens(bracketFlood);
    const bracketElapsedMs = performance.now() - startBrackets;

    expect(bracketElapsedMs).toBeLessThan(100);
    expect(bracketNodes).toEqual([{ type: "text", text: bracketFlood }]);

    const unclosedUrlFlood = "[a](https://x.com/".repeat(10_000);
    const startUrls = performance.now();
    const urlNodes = parseInlineTokens(unclosedUrlFlood);
    const urlElapsedMs = performance.now() - startUrls;

    expect(urlElapsedMs).toBeLessThan(100);
    expect(urlNodes).toEqual([{ type: "text", text: unclosedUrlFlood }]);

    const mixedDelimiterFlood = "**[".repeat(20_000);
    const startMixed = performance.now();
    const mixedNodes = parseInlineTokens(mixedDelimiterFlood);
    const mixedElapsedMs = performance.now() - startMixed;

    expect(mixedElapsedMs).toBeLessThan(100);
    expect(mixedNodes.length).toBeGreaterThan(0);

    const underscoreBracketFlood = " __[".repeat(15_000);
    const startUnderscore = performance.now();
    const underscoreNodes = parseInlineTokens(underscoreBracketFlood);
    const underscoreElapsedMs = performance.now() - startUnderscore;

    expect(underscoreElapsedMs).toBeLessThan(100);
    expect(underscoreNodes.length).toBeGreaterThan(0);

    const normalNodes = parseInlineTokens(
      "앞 [미완성 [**굵은** 링크](https://example.com/docs?q=1) 끝",
    );
    expect(normalNodes).toEqual([
      { type: "text", text: "앞 [미완성 " },
      {
        type: "link",
        href: "https://example.com/docs?q=1",
        children: [
          { type: "strong", children: [{ type: "text", text: "굵은" }] },
          { type: "text", text: " 링크" },
        ],
      },
      { type: "text", text: " 끝" },
    ]);
  });
});

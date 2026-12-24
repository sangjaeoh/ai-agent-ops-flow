import assert from "node:assert/strict";
import test from "node:test";

import { isSafeHttpUrl, renderMarkdownInto, renderMarkdownToFragment } from "../../app/static/js/markdown.js";

function createShimDocument() {
  class ShimNode {
    constructor(nodeType, nodeName) {
      this.nodeType = nodeType;
      this.nodeName = nodeName;
      this.children = [];
    }
    get childNodes() {
      return this.children;
    }
    get lastChild() {
      return this.children.length > 0 ? this.children[this.children.length - 1] : null;
    }
    appendChild(child) {
      if (child.nodeType === 11) {
        this.children.push(...child.children);
      } else {
        this.children.push(child);
      }
      return child;
    }
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx < 0) {
        throw new Error("Node to remove is not a child of this node");
      }
      this.children.splice(idx, 1);
      return child;
    }
    replaceChildren(...nodes) {
      this.children = [];
      for (const node of nodes) {
        this.appendChild(node);
      }
    }
    get textContent() {
      return this.children.map((c) => c.textContent).join("");
    }
  }

  class ShimTextNode {
    constructor(text) {
      this.nodeType = 3;
      this.nodeName = "#text";
      this.data = String(text);
    }
    get textContent() {
      return this.data;
    }
  }

  class ShimElement extends ShimNode {
    constructor(tagName) {
      super(1, tagName.toLowerCase());
      this.tagName = tagName.toLowerCase();
      this.attrs = {};
      this.className = "";
    }
    setAttribute(name, value) {
      this.attrs[name] = String(value);
      if (name === "class") {
        this.className = String(value);
      }
    }
    getAttribute(name) {
      return this.attrs[name] ?? null;
    }
    get textContent() {
      return this.children.map((c) => c.textContent).join("");
    }
    set textContent(val) {
      this.children = [new ShimTextNode(val)];
    }
  }

  class ShimFragment extends ShimNode {
    constructor() {
      super(11, "#document-fragment");
    }
  }

  return {
    createElement(tag) {
      return new ShimElement(tag);
    },
    createTextNode(text) {
      return new ShimTextNode(text);
    },
    createDocumentFragment() {
      return new ShimFragment();
    },
  };
}

function findAll(node, predicate, out = []) {
  for (const child of node.children || []) {
    if (predicate(child)) {
      out.push(child);
    }
    findAll(child, predicate, out);
  }
  return out;
}

test("isSafeHttpUrl allows only http and https protocols", () => {
  assert.equal(isSafeHttpUrl("https://example.com/docs"), true);
  assert.equal(isSafeHttpUrl("http://localhost:8000/api"), true);
  assert.equal(isSafeHttpUrl("javascript:alert(1)"), false);
  assert.equal(isSafeHttpUrl("JAVASCRIPT:alert(1)"), false);
  assert.equal(isSafeHttpUrl("data:text/html,<script>alert(1)</script>"), false);
  assert.equal(isSafeHttpUrl("vbscript:msgbox(1)"), false);
  assert.equal(isSafeHttpUrl("/relative/path"), false);
});

test("renderMarkdownToFragment renders headings h1-h6, paragraphs, and inline styles", () => {
  const doc = createShimDocument();
  const frag = renderMarkdownToFragment(
    "# 제목1\n## 제목2\n###### 제목6\n\n**굵은** 글씨와 *기울임*, 그리고 `ops_db_test` 코드",
    doc
  );

  assert.equal(frag.children[0].tagName, "h1");
  assert.equal(frag.children[0].textContent, "제목1");
  assert.equal(frag.children[1].tagName, "h2");
  assert.equal(frag.children[2].tagName, "h6");

  const p = frag.children[3];
  assert.equal(p.tagName, "p");
  assert.equal(findAll(p, (n) => n.tagName === "strong")[0].textContent, "굵은");
  assert.equal(findAll(p, (n) => n.tagName === "em")[0].textContent, "기울임");
  assert.equal(findAll(p, (n) => n.tagName === "code")[0].textContent, "ops_db_test");
});

test("renderMarkdownToFragment preserves underscores inside snake_case identifiers", () => {
  const doc = createShimDocument();
  const frag = renderMarkdownToFragment("변수 `foo_bar` 및 thread_id_value 와 _강조_ 텍스트", doc);
  const p = frag.children[0];
  const ems = findAll(p, (n) => n.tagName === "em");
  assert.equal(ems.length, 1);
  assert.equal(ems[0].textContent, "강조");
  assert.match(p.textContent, /thread_id_value/);
});

test("renderMarkdownToFragment renders fenced code blocks including unclosed streaming blocks", () => {
  const doc = createShimDocument();
  const frag = renderMarkdownToFragment("```python\nprint('hello')\n```\n\n```sql\nSELECT 1;", doc);
  assert.equal(frag.children.length, 2);
  assert.equal(frag.children[0].tagName, "pre");
  assert.equal(frag.children[0].getAttribute("data-lang"), "python");
  assert.equal(frag.children[0].children[0].tagName, "code");
  assert.equal(frag.children[0].children[0].textContent, "print('hello')");
  assert.equal(frag.children[1].tagName, "pre");
  assert.equal(frag.children[1].children[0].textContent, "SELECT 1;");
});

test("renderMarkdownToFragment renders ul, ol, and blockquotes", () => {
  const doc = createShimDocument();
  const frag = renderMarkdownToFragment(
    "- 항목 A\n- 항목 B\n\n1. 첫째\n2. 둘째\n\n> 인용문 **중요**",
    doc
  );
  assert.equal(frag.children[0].tagName, "ul");
  assert.equal(frag.children[0].children.length, 2);
  assert.equal(frag.children[1].tagName, "ol");
  assert.equal(frag.children[1].children.length, 2);
  assert.equal(frag.children[2].tagName, "blockquote");
  assert.equal(findAll(frag.children[2], (n) => n.tagName === "strong")[0].textContent, "중요");
});

test("renderMarkdownToFragment renders GFM pipe tables", () => {
  const doc = createShimDocument();
  const frag = renderMarkdownToFragment(
    "| 항목 | 한도 |\n| :--- | :--- |\n| 식대 | 20,000원 |\n| 숙박 | **150,000원** |",
    doc
  );
  const wrap = frag.children[0];
  assert.equal(wrap.className, "md-table-wrap");
  const table = wrap.children[0];
  assert.equal(table.tagName, "table");
  const ths = findAll(table, (n) => n.tagName === "th");
  assert.deepEqual(
    ths.map((th) => th.textContent),
    ["항목", "한도"]
  );
  const tds = findAll(table, (n) => n.tagName === "td");
  assert.deepEqual(
    tds.map((td) => td.textContent),
    ["식대", "20,000원", "숙박", "150,000원"]
  );
  assert.equal(findAll(table, (n) => n.tagName === "strong")[0].textContent, "150,000원");
});

test("renderMarkdownToFragment sanitizes unsafe link schemes and raw HTML tags", () => {
  const doc = createShimDocument();
  const frag = renderMarkdownToFragment(
    "[안전](https://example.com) [위험](javascript:alert(1)) <script>alert(1)</script>",
    doc
  );
  const links = findAll(frag, (n) => n.tagName === "a");
  assert.equal(links.length, 1);
  assert.equal(links[0].getAttribute("href"), "https://example.com/");
  assert.equal(links[0].getAttribute("rel"), "noopener noreferrer");

  const scripts = findAll(frag, (n) => n.tagName === "script");
  assert.equal(scripts.length, 0);
  assert.match(frag.textContent, /\[위험\]\(javascript:alert\(1\)\)/);
  assert.match(frag.textContent, /<script>alert\(1\)<\/script>/);
});

function serializeChildren(node) {
  return (node.children || []).map((child) => {
    if (child.nodeType === 3) {
      return { text: child.data };
    }
    return {
      tag: child.tagName,
      className: child.className,
      attrs: Object.fromEntries(Object.entries(child.attrs || {}).sort(([a], [b]) => a.localeCompare(b))),
      children: serializeChildren(child),
    };
  });
}

test("renderMarkdownInto preserves completed leading top-level block DOM nodes across incremental updates", () => {
  const doc = createShimDocument();
  const container = doc.createElement("div");

  renderMarkdownInto(container, "# 안내 제목\n\n첫 번째 문단입니다.", doc);
  assert.equal(container.childNodes.length, 2);
  const headingNode = container.childNodes[0];
  const paraNode = container.childNodes[1];

  renderMarkdownInto(container, "# 안내 제목\n\n첫 번째 문단입니다.\n\n- 항목 1\n- 항목 2", doc);
  assert.equal(container.childNodes.length, 3);
  assert.strictEqual(container.childNodes[0], headingNode);
  assert.strictEqual(container.childNodes[1], paraNode);
  const listNode = container.childNodes[2];
  assert.equal(listNode.tagName, "ul");

  renderMarkdownInto(
    container,
    "# 안내 제목\n\n첫 번째 문단입니다.\n\n- 항목 1\n- 항목 2\n\n```python\nprint('ok')\n```",
    doc
  );
  assert.equal(container.childNodes.length, 4);
  assert.strictEqual(container.childNodes[0], headingNode);
  assert.strictEqual(container.childNodes[1], paraNode);
  assert.strictEqual(container.childNodes[2], listNode);
  assert.equal(container.childNodes[3].tagName, "pre");
  assert.equal(container.childNodes[3].getAttribute("data-lang"), "python");
});

test("renderMarkdownInto performs zero DOM mutations on identical text re-render (done flush path)", () => {
  const doc = createShimDocument();
  const container = doc.createElement("div");
  const fullMarkdown = "## 요약\n\n최종 응답 본문입니다.\n\n- 항목 A";

  renderMarkdownInto(container, fullMarkdown, doc);
  const initialNodes = [...container.childNodes];
  assert.equal(initialNodes.length, 3);

  let removeCalls = 0;
  let appendCalls = 0;
  const origRemove = container.removeChild.bind(container);
  const origAppend = container.appendChild.bind(container);
  container.removeChild = (child) => {
    removeCalls += 1;
    return origRemove(child);
  };
  container.appendChild = (child) => {
    appendCalls += 1;
    return origAppend(child);
  };

  renderMarkdownInto(container, fullMarkdown, doc);
  assert.equal(removeCalls, 0);
  assert.equal(appendCalls, 0);
  assert.equal(container.childNodes.length, initialNodes.length);
  for (let i = 0; i < initialNodes.length; i += 1) {
    assert.strictEqual(container.childNodes[i], initialNodes[i]);
  }
});

test("renderMarkdownInto keeps fenced code blocks containing blank lines as a single pre while preserving leading paragraph", () => {
  const doc = createShimDocument();
  const container = doc.createElement("div");

  renderMarkdownInto(container, "선행 설명 문단\n\n```js\nconst a = 1;\n\nconst b = 2;", doc);
  assert.equal(container.childNodes.length, 2);
  const leadingPara = container.childNodes[0];
  assert.equal(leadingPara.tagName, "p");
  assert.equal(container.childNodes[1].tagName, "pre");
  assert.equal(container.childNodes[1].children[0].textContent, "const a = 1;\n\nconst b = 2;");

  renderMarkdownInto(container, "선행 설명 문단\n\n```js\nconst a = 1;\n\nconst b = 2;\n```", doc);
  assert.equal(container.childNodes.length, 2);
  assert.strictEqual(container.childNodes[0], leadingPara);
  assert.equal(container.childNodes[1].tagName, "pre");
  assert.equal(container.childNodes[1].getAttribute("data-lang"), "js");
  assert.equal(container.childNodes[1].children[0].textContent, "const a = 1;\n\nconst b = 2;");
});

test("renderMarkdownInto promotes a GFM table header from p to md-table-wrap without replacing leading blocks", () => {
  const doc = createShimDocument();
  const container = doc.createElement("div");

  renderMarkdownInto(container, "요약 앞 문단\n\n| 항목 | 한도 |", doc);
  assert.equal(container.childNodes.length, 2);
  const leadingPara = container.childNodes[0];
  assert.equal(leadingPara.tagName, "p");
  assert.equal(container.childNodes[1].tagName, "p");

  renderMarkdownInto(container, "요약 앞 문단\n\n| 항목 | 한도 |\n| :--- | :--- |\n| 식대 | 18,000원 |", doc);
  assert.equal(container.childNodes.length, 2);
  assert.strictEqual(container.childNodes[0], leadingPara);
  assert.equal(container.childNodes[1].className, "md-table-wrap");
  assert.deepEqual(
    findAll(container.childNodes[1], (n) => n.tagName === "th").map((n) => n.textContent),
    ["항목", "한도"]
  );
  assert.deepEqual(
    findAll(container.childNodes[1], (n) => n.tagName === "td").map((n) => n.textContent),
    ["식대", "18,000원"]
  );
});

test("renderMarkdownInto removes trailing nodes on block shrink and clears container on empty or whitespace input", () => {
  const doc = createShimDocument();
  const container = doc.createElement("div");

  renderMarkdownInto(container, "첫 문단\n\n둘째 문단\n\n셋째 문단", doc);
  assert.equal(container.childNodes.length, 3);
  const firstNode = container.childNodes[0];

  renderMarkdownInto(container, "첫 문단", doc);
  assert.equal(container.childNodes.length, 1);
  assert.strictEqual(container.childNodes[0], firstNode);

  renderMarkdownInto(container, "   \n  ", doc);
  assert.equal(container.childNodes.length, 0);

  renderMarkdownInto(container, "새 문단", doc);
  assert.equal(container.childNodes.length, 1);
  renderMarkdownInto(container, "", doc);
  assert.equal(container.childNodes.length, 0);
});

test("renderMarkdownInto recovers via full rebuild when container children diverge from cached state", () => {
  const doc = createShimDocument();
  const container = doc.createElement("div");
  const markdown = "첫째 블록\n\n둘째 블록";

  renderMarkdownInto(container, markdown, doc);
  assert.equal(container.childNodes.length, 2);

  container.replaceChildren();
  assert.equal(container.childNodes.length, 0);

  renderMarkdownInto(container, markdown, doc);
  assert.equal(container.childNodes.length, 2);
  assert.deepEqual(
    serializeChildren(container),
    serializeChildren(renderMarkdownToFragment(markdown, doc))
  );

  container.appendChild(doc.createElement("span"));
  assert.equal(container.childNodes.length, 3);
  renderMarkdownInto(container, markdown, doc);
  assert.equal(container.childNodes.length, 2);
  assert.deepEqual(
    serializeChildren(container),
    serializeChildren(renderMarkdownToFragment(markdown, doc))
  );
});

test("renderMarkdownInto normalizes CRLF incremental input identically to LF input", () => {
  const doc = createShimDocument();
  const crlfContainer = doc.createElement("div");
  const lfContainer = doc.createElement("div");

  renderMarkdownInto(crlfContainer, "# 제목\r\n\r\n첫 문단", doc);
  const crlfHeading = crlfContainer.childNodes[0];
  renderMarkdownInto(crlfContainer, "# 제목\r\n\r\n첫 문단\r\n\r\n- 항목 1\r\n- 항목 2", doc);
  assert.strictEqual(crlfContainer.childNodes[0], crlfHeading);

  const crlfNodesBeforeLf = [...crlfContainer.childNodes];
  assert.equal(crlfNodesBeforeLf.length, 3);
  renderMarkdownInto(crlfContainer, "# 제목\n\n첫 문단\n\n- 항목 1\n- 항목 2", doc);
  for (let i = 0; i < crlfNodesBeforeLf.length; i += 1) {
    assert.strictEqual(crlfContainer.childNodes[i], crlfNodesBeforeLf[i]);
  }

  renderMarkdownInto(crlfContainer, "# 제목\n\n첫 문단\n\n- 항목 1\n- 항목 2\n\n후속 문단", doc);
  assert.equal(crlfContainer.childNodes.length, 4);
  for (let i = 0; i < crlfNodesBeforeLf.length; i += 1) {
    assert.strictEqual(crlfContainer.childNodes[i], crlfNodesBeforeLf[i]);
  }

  renderMarkdownInto(lfContainer, "# 제목\n\n첫 문단", doc);
  renderMarkdownInto(lfContainer, "# 제목\n\n첫 문단\n\n- 항목 1\n- 항목 2\n\n후속 문단", doc);

  assert.deepEqual(serializeChildren(crlfContainer), serializeChildren(lfContainer));
});

test("renderMarkdownInto blocks chunk-split unsafe links and raw HTML on both intermediate and final frames", () => {
  const doc = createShimDocument();
  const container = doc.createElement("div");
  const chunks = [
    "안내 문단\n\n[안전](https://example.com) ",
    "[위험](java",
    "script:alert(1)) ",
    "<scr",
    "ipt>alert(1)</script>",
  ];

  let accumulated = "";
  for (const chunk of chunks) {
    accumulated += chunk;
    renderMarkdownInto(container, accumulated, doc);

    assert.equal(findAll(container, (n) => n.tagName === "script").length, 0);
    const links = findAll(container, (n) => n.tagName === "a");
    for (const link of links) {
      assert.equal(link.getAttribute("href"), "https://example.com/");
      assert.equal(link.getAttribute("rel"), "noopener noreferrer");
    }
  }

  const expected = renderMarkdownToFragment(accumulated, doc);
  assert.deepEqual(serializeChildren(container), serializeChildren(expected));
  assert.equal(container.textContent, expected.textContent);
});

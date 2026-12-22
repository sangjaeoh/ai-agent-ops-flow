import assert from "node:assert/strict";
import test from "node:test";

import { isSafeHttpUrl, renderMarkdownToFragment } from "../../app/static/js/markdown.js";

function createShimDocument() {
  class ShimNode {
    constructor(nodeType, nodeName) {
      this.nodeType = nodeType;
      this.nodeName = nodeName;
      this.children = [];
    }
    appendChild(child) {
      if (child.nodeType === 11) {
        this.children.push(...child.children);
      } else {
        this.children.push(child);
      }
      return child;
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

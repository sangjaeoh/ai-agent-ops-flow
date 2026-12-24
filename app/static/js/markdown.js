export function isSafeHttpUrl(rawUrl) {
  if (typeof rawUrl !== "string") {
    return false;
  }
  const trimmed = rawUrl.trim();
  if (!/^https?:\/\//i.test(trimmed)) {
    return false;
  }
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

const INLINE_TOKEN_SOURCE =
  "(`[^`\\n]+`)|(\\[[^\\]\\n]+\\]\\([^)\\s]+\\))|(\\*\\*[^*\\n]+\\*\\*)|((?:^|(?<=[\\s(]))__[^_\\n]+__(?=$|[\\s.,!?;:)]))|(\\*[^*\\n]+\\*)|((?:^|(?<=[\\s(]))_[^_\\n]+_(?=$|[\\s.,!?;:)]))";

function appendText(parent, text, doc) {
  if (text) {
    parent.appendChild(doc.createTextNode(text));
  }
}

export function renderInlineInto(parent, text, doc = globalThis.document) {
  if (!text) {
    return;
  }
  const tokenRe = new RegExp(INLINE_TOKEN_SOURCE, "g");
  let lastIndex = 0;
  let match;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      appendText(parent, text.slice(lastIndex, match.index), doc);
    }

    const full = match[0];
    if (match[1]) {
      const codeEl = doc.createElement("code");
      codeEl.textContent = full.slice(1, -1);
      parent.appendChild(codeEl);
    } else if (match[2]) {
      const closeBracket = full.indexOf("](");
      const label = full.slice(1, closeBracket);
      const rawUrl = full.slice(closeBracket + 2, -1);
      if (isSafeHttpUrl(rawUrl)) {
        const parsed = new URL(rawUrl.trim());
        const link = doc.createElement("a");
        link.setAttribute("href", parsed.href);
        link.setAttribute("target", "_blank");
        link.setAttribute("rel", "noopener noreferrer");
        renderInlineInto(link, label, doc);
        parent.appendChild(link);
      } else {
        appendText(parent, full, doc);
      }
    } else if (match[3] || match[4]) {
      const strong = doc.createElement("strong");
      renderInlineInto(strong, full.slice(2, -2), doc);
      parent.appendChild(strong);
    } else if (match[5] || match[6]) {
      const em = doc.createElement("em");
      renderInlineInto(em, full.slice(1, -1), doc);
      parent.appendChild(em);
    }

    lastIndex = tokenRe.lastIndex;
  }

  if (lastIndex < text.length) {
    appendText(parent, text.slice(lastIndex), doc);
  }
}

function splitTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) {
    trimmed = trimmed.slice(1);
  }
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) {
    trimmed = trimmed.slice(0, -1);
  }
  const cells = [];
  let current = "";
  for (let i = 0; i < trimmed.length; i += 1) {
    const ch = trimmed[i];
    if (ch === "\\" && trimmed[i + 1] === "|") {
      current += "|";
      i += 1;
    } else if (ch === "|") {
      cells.push(current.trim());
      current = "";
    } else {
      current += ch;
    }
  }
  cells.push(current.trim());
  return cells;
}

const TABLE_SEP_RE = /^\s*\|?\s*:?-{3,}:?(?:\s*\|\s*:?-{3,}:?)*\s*\|?\s*$/;

function isTableStart(lines, idx) {
  if (idx + 1 >= lines.length) {
    return false;
  }
  const header = lines[idx];
  const sep = lines[idx + 1];
  return header.includes("|") && TABLE_SEP_RE.test(sep);
}

function isBlockStart(lines, idx) {
  const line = lines[idx];
  if (/^\s*$/.test(line)) return true;
  if (/^\s*```/.test(line)) return true;
  if (/^\s*#{1,6}\s+/.test(line)) return true;
  if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) return true;
  if (/^\s*>\s?/.test(line)) return true;
  if (/^\s*[-*+]\s+/.test(line)) return true;
  if (/^\s*\d+\.\s+/.test(line)) return true;
  if (isTableStart(lines, idx)) return true;
  return false;
}

function scanCodeFenceEnd(lines, startIdx) {
  let idx = startIdx + 1;
  while (idx < lines.length && !/^\s*```\s*$/.test(lines[idx])) {
    idx += 1;
  }
  if (idx < lines.length) {
    idx += 1;
  }
  return idx;
}

function buildCodeFence(lines, startIdx, nextIdx, doc) {
  const openLine = lines[startIdx].trim();
  const lang = openLine.slice(3).trim();
  const hasClosingFence = nextIdx > startIdx + 1 && /^\s*```\s*$/.test(lines[nextIdx - 1]);
  const codeEndIdx = hasClosingFence ? nextIdx - 1 : nextIdx;
  const codeLines = lines.slice(startIdx + 1, codeEndIdx);
  const pre = doc.createElement("pre");
  pre.className = "md-code-block";
  if (lang) {
    pre.setAttribute("data-lang", lang);
  }
  const code = doc.createElement("code");
  code.textContent = codeLines.join("\n");
  pre.appendChild(code);
  return pre;
}

function scanTableEnd(lines, startIdx) {
  let idx = startIdx + 2;
  while (idx < lines.length && lines[idx].includes("|") && !/^\s*$/.test(lines[idx])) {
    idx += 1;
  }
  return idx;
}

function buildTable(lines, startIdx, nextIdx, doc) {
  const headerCells = splitTableRow(lines[startIdx]);

  const wrap = doc.createElement("div");
  wrap.className = "md-table-wrap";
  const table = doc.createElement("table");
  table.className = "md-table";

  const thead = doc.createElement("thead");
  const headTr = doc.createElement("tr");
  for (const cell of headerCells) {
    const th = doc.createElement("th");
    th.setAttribute("scope", "col");
    renderInlineInto(th, cell, doc);
    headTr.appendChild(th);
  }
  thead.appendChild(headTr);
  table.appendChild(thead);

  const tbody = doc.createElement("tbody");
  for (let idx = startIdx + 2; idx < nextIdx; idx += 1) {
    const rowCells = splitTableRow(lines[idx]);
    const tr = doc.createElement("tr");
    for (let c = 0; c < headerCells.length; c += 1) {
      const td = doc.createElement("td");
      renderInlineInto(td, rowCells[c] ?? "", doc);
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
  return wrap;
}

function scanListEnd(lines, startIdx, ordered) {
  const itemRe = ordered ? /^\s*\d+\.\s+(.*)$/ : /^\s*[-*+]\s+(.*)$/;
  let idx = startIdx;
  while (idx < lines.length && itemRe.test(lines[idx])) {
    idx += 1;
  }
  return idx;
}

function buildList(lines, startIdx, nextIdx, ordered, doc) {
  const listEl = doc.createElement(ordered ? "ol" : "ul");
  const itemRe = ordered ? /^\s*\d+\.\s+(.*)$/ : /^\s*[-*+]\s+(.*)$/;
  for (let idx = startIdx; idx < nextIdx; idx += 1) {
    const match = itemRe.exec(lines[idx]);
    if (!match) {
      break;
    }
    const li = doc.createElement("li");
    renderInlineInto(li, match[1], doc);
    listEl.appendChild(li);
  }
  return listEl;
}

function scanBlockquoteEnd(lines, startIdx) {
  let idx = startIdx;
  while (idx < lines.length && /^\s*>\s?/.test(lines[idx])) {
    idx += 1;
  }
  return idx;
}

function buildBlockquote(lines, startIdx, nextIdx, doc) {
  const innerLines = [];
  for (let idx = startIdx; idx < nextIdx; idx += 1) {
    innerLines.push(lines[idx].replace(/^\s*>\s?/, ""));
  }
  const bq = doc.createElement("blockquote");
  bq.appendChild(renderMarkdownToFragment(innerLines.join("\n"), doc));
  return bq;
}

function scanParagraphEnd(lines, startIdx) {
  let idx = startIdx + 1;
  while (idx < lines.length && !isBlockStart(lines, idx)) {
    idx += 1;
  }
  return idx;
}

function buildParagraph(lines, startIdx, nextIdx, doc) {
  const p = doc.createElement("p");
  for (let idx = startIdx; idx < nextIdx; idx += 1) {
    if (idx > startIdx) {
      p.appendChild(doc.createElement("br"));
    }
    renderInlineInto(p, lines[idx], doc);
  }
  return p;
}

// INVARIANT: every scanned block builds exactly one top-level Element so
// container.childNodes indices stay 1:1 with block keys during incremental updates.
function scanMarkdownBlocks(normalizedMarkdown) {
  if (!normalizedMarkdown.trim()) {
    return [];
  }

  const lines = normalizedMarkdown.split("\n");
  const blocks = [];
  let idx = 0;

  while (idx < lines.length) {
    const line = lines[idx];

    if (/^\s*$/.test(line)) {
      idx += 1;
      continue;
    }

    const startIdx = idx;
    let kind;
    let nextIdx;
    let build;

    if (/^\s*```/.test(line)) {
      kind = "code";
      nextIdx = scanCodeFenceEnd(lines, startIdx);
      build = (doc) => buildCodeFence(lines, startIdx, nextIdx, doc);
    } else {
      const headingMatch = /^\s*(#{1,6})\s+(.*)$/.exec(line);
      if (headingMatch) {
        const level = headingMatch[1].length;
        const headingText = headingMatch[2].trim();
        kind = "heading";
        nextIdx = startIdx + 1;
        build = (doc) => {
          const heading = doc.createElement(`h${level}`);
          renderInlineInto(heading, headingText, doc);
          return heading;
        };
      } else if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
        kind = "hr";
        nextIdx = startIdx + 1;
        build = (doc) => doc.createElement("hr");
      } else if (isTableStart(lines, startIdx)) {
        kind = "table";
        nextIdx = scanTableEnd(lines, startIdx);
        build = (doc) => buildTable(lines, startIdx, nextIdx, doc);
      } else if (/^\s*>\s?/.test(line)) {
        kind = "blockquote";
        nextIdx = scanBlockquoteEnd(lines, startIdx);
        build = (doc) => buildBlockquote(lines, startIdx, nextIdx, doc);
      } else if (/^\s*[-*+]\s+/.test(line)) {
        kind = "ul";
        nextIdx = scanListEnd(lines, startIdx, false);
        build = (doc) => buildList(lines, startIdx, nextIdx, false, doc);
      } else if (/^\s*\d+\.\s+/.test(line)) {
        kind = "ol";
        nextIdx = scanListEnd(lines, startIdx, true);
        build = (doc) => buildList(lines, startIdx, nextIdx, true, doc);
      } else {
        kind = "p";
        nextIdx = scanParagraphEnd(lines, startIdx);
        build = (doc) => buildParagraph(lines, startIdx, nextIdx, doc);
      }
    }

    const raw = lines.slice(startIdx, nextIdx).join("\n");
    blocks.push({
      kind,
      startIdx,
      nextIdx,
      raw,
      key: `${kind}\0${raw}`,
      build,
    });
    idx = nextIdx;
  }

  return blocks;
}

export function renderMarkdownToFragment(markdown, doc = globalThis.document) {
  const fragment = doc.createDocumentFragment();
  const normalized = String(markdown ?? "").replace(/\r\n?/g, "\n");
  const blocks = scanMarkdownBlocks(normalized);
  for (const block of blocks) {
    fragment.appendChild(block.build(doc));
  }
  return fragment;
}

const incrementalState = new WeakMap();

export function renderMarkdownInto(container, markdown, doc = globalThis.document) {
  const normalized = String(markdown ?? "").replace(/\r\n?/g, "\n");
  const prev = incrementalState.get(container);
  if (prev && prev.markdown === normalized && container.childNodes.length === prev.keys.length) {
    return;
  }

  const blocks = scanMarkdownBlocks(normalized);
  const nextKeys = blocks.map((block) => block.key);

  let commonPrefix = 0;
  if (prev && container.childNodes.length === prev.keys.length) {
    const limit = Math.min(prev.keys.length, nextKeys.length);
    while (commonPrefix < limit && prev.keys[commonPrefix] === nextKeys[commonPrefix]) {
      commonPrefix += 1;
    }
  }

  if (commonPrefix === nextKeys.length && container.childNodes.length === nextKeys.length) {
    incrementalState.set(container, { markdown: normalized, keys: nextKeys });
    return;
  }

  while (container.childNodes.length > commonPrefix && container.lastChild) {
    container.removeChild(container.lastChild);
  }

  if (commonPrefix < blocks.length) {
    const fragment = doc.createDocumentFragment();
    for (let i = commonPrefix; i < blocks.length; i += 1) {
      fragment.appendChild(blocks[i].build(doc));
    }
    container.appendChild(fragment);
  }

  incrementalState.set(container, { markdown: normalized, keys: nextKeys });
}

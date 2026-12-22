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

function parseCodeFence(lines, startIdx, doc) {
  const openLine = lines[startIdx].trim();
  const lang = openLine.slice(3).trim();
  const codeLines = [];
  let idx = startIdx + 1;
  while (idx < lines.length && !/^\s*```\s*$/.test(lines[idx])) {
    codeLines.push(lines[idx]);
    idx += 1;
  }
  if (idx < lines.length) {
    idx += 1;
  }
  const pre = doc.createElement("pre");
  pre.className = "md-code-block";
  if (lang) {
    pre.setAttribute("data-lang", lang);
  }
  const code = doc.createElement("code");
  code.textContent = codeLines.join("\n");
  pre.appendChild(code);
  return { node: pre, nextIdx: idx };
}

function parseTable(lines, startIdx, doc) {
  const headerCells = splitTableRow(lines[startIdx]);
  let idx = startIdx + 2;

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
  while (idx < lines.length && lines[idx].includes("|") && !/^\s*$/.test(lines[idx])) {
    const rowCells = splitTableRow(lines[idx]);
    const tr = doc.createElement("tr");
    for (let c = 0; c < headerCells.length; c += 1) {
      const td = doc.createElement("td");
      renderInlineInto(td, rowCells[c] ?? "", doc);
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
    idx += 1;
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
  return { node: wrap, nextIdx: idx };
}

function parseList(lines, startIdx, ordered, doc) {
  const listEl = doc.createElement(ordered ? "ol" : "ul");
  const itemRe = ordered ? /^\s*\d+\.\s+(.*)$/ : /^\s*[-*+]\s+(.*)$/;
  let idx = startIdx;

  while (idx < lines.length) {
    const match = itemRe.exec(lines[idx]);
    if (!match) {
      break;
    }
    const li = doc.createElement("li");
    renderInlineInto(li, match[1], doc);
    listEl.appendChild(li);
    idx += 1;
  }
  return { node: listEl, nextIdx: idx };
}

function parseBlockquote(lines, startIdx, doc) {
  const innerLines = [];
  let idx = startIdx;
  while (idx < lines.length && /^\s*>\s?/.test(lines[idx])) {
    innerLines.push(lines[idx].replace(/^\s*>\s?/, ""));
    idx += 1;
  }
  const bq = doc.createElement("blockquote");
  bq.appendChild(renderMarkdownToFragment(innerLines.join("\n"), doc));
  return { node: bq, nextIdx: idx };
}

export function renderMarkdownToFragment(markdown, doc = globalThis.document) {
  const fragment = doc.createDocumentFragment();
  const normalized = String(markdown ?? "").replace(/\r\n?/g, "\n");
  if (!normalized.trim()) {
    return fragment;
  }

  const lines = normalized.split("\n");
  let idx = 0;

  while (idx < lines.length) {
    const line = lines[idx];

    if (/^\s*$/.test(line)) {
      idx += 1;
      continue;
    }

    if (/^\s*```/.test(line)) {
      const res = parseCodeFence(lines, idx, doc);
      fragment.appendChild(res.node);
      idx = res.nextIdx;
      continue;
    }

    const headingMatch = /^\s*(#{1,6})\s+(.*)$/.exec(line);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const heading = doc.createElement(`h${level}`);
      renderInlineInto(heading, headingMatch[2].trim(), doc);
      fragment.appendChild(heading);
      idx += 1;
      continue;
    }

    if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      fragment.appendChild(doc.createElement("hr"));
      idx += 1;
      continue;
    }

    if (isTableStart(lines, idx)) {
      const res = parseTable(lines, idx, doc);
      fragment.appendChild(res.node);
      idx = res.nextIdx;
      continue;
    }

    if (/^\s*>\s?/.test(line)) {
      const res = parseBlockquote(lines, idx, doc);
      fragment.appendChild(res.node);
      idx = res.nextIdx;
      continue;
    }

    if (/^\s*[-*+]\s+/.test(line)) {
      const res = parseList(lines, idx, false, doc);
      fragment.appendChild(res.node);
      idx = res.nextIdx;
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      const res = parseList(lines, idx, true, doc);
      fragment.appendChild(res.node);
      idx = res.nextIdx;
      continue;
    }

    const paraLines = [line];
    idx += 1;
    while (idx < lines.length && !isBlockStart(lines, idx)) {
      paraLines.push(lines[idx]);
      idx += 1;
    }
    const p = doc.createElement("p");
    for (let i = 0; i < paraLines.length; i += 1) {
      if (i > 0) {
        p.appendChild(doc.createElement("br"));
      }
      renderInlineInto(p, paraLines[i], doc);
    }
    fragment.appendChild(p);
  }

  return fragment;
}

export function renderMarkdownInto(container, markdown, doc = globalThis.document) {
  const fragment = renderMarkdownToFragment(markdown, doc);
  container.replaceChildren(fragment);
}

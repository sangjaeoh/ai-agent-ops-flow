export type InlineNode =
  | { type: "text"; text: string }
  | { type: "code"; text: string }
  | { type: "link"; href: string; children: InlineNode[] }
  | { type: "strong"; children: InlineNode[] }
  | { type: "em"; children: InlineNode[] };

export type MarkdownBlock =
  | { kind: "heading"; key: string; level: 1 | 2 | 3 | 4 | 5 | 6; children: InlineNode[] }
  | { kind: "hr"; key: string }
  | { kind: "code"; key: string; lang: string; code: string }
  | { kind: "table"; key: string; headers: InlineNode[][]; rows: InlineNode[][][] }
  | { kind: "blockquote"; key: string; blocks: MarkdownBlock[] }
  | { kind: "ul"; key: string; items: InlineNode[][] }
  | { kind: "ol"; key: string; items: InlineNode[][] }
  | { kind: "p"; key: string; lines: InlineNode[][] };

export function isSafeHttpUrl(rawUrl: unknown): boolean {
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

const MAX_BLOCKQUOTE_DEPTH = 8;
const MAX_INLINE_DEPTH = 8;

const INLINE_TOKEN_SOURCE =
  "(`[^`\\n]+`)|(\\[[^\\[\\]\\n]+\\]\\([^)\\[\\s]+\\))|(\\*\\*[^*\\n]+\\*\\*)|((?:^|(?<=[\\s(]))__[^_\\n]+__(?=$|[\\s.,!?;:)]))|(\\*[^*\\n]+\\*)|((?:^|(?<=[\\s(]))_[^_\\n]+_(?=$|[\\s.,!?;:)]))";

function parseInlineTokensInternal(text: string, depth: number): InlineNode[] {
  if (!text) {
    return [];
  }
  if (depth >= MAX_INLINE_DEPTH) {
    return [{ type: "text", text }];
  }
  const nodes: InlineNode[] = [];
  const tokenRe = new RegExp(INLINE_TOKEN_SOURCE, "g");
  let lastIndex = 0;
  let match: RegExpExecArray | null;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push({ type: "text", text: text.slice(lastIndex, match.index) });
    }

    const full = match[0];
    if (match[1]) {
      nodes.push({ type: "code", text: full.slice(1, -1) });
    } else if (match[2]) {
      const closeBracket = full.indexOf("](");
      const label = full.slice(1, closeBracket);
      const rawUrl = full.slice(closeBracket + 2, -1);
      if (isSafeHttpUrl(rawUrl)) {
        const parsed = new URL(rawUrl.trim());
        nodes.push({
          type: "link",
          href: parsed.href,
          children: parseInlineTokensInternal(label, depth + 1),
        });
      } else {
        nodes.push({ type: "text", text: full });
      }
    } else if (match[3] || match[4]) {
      nodes.push({
        type: "strong",
        children: parseInlineTokensInternal(full.slice(2, -2), depth + 1),
      });
    } else if (match[5] || match[6]) {
      nodes.push({
        type: "em",
        children: parseInlineTokensInternal(full.slice(1, -1), depth + 1),
      });
    }

    lastIndex = tokenRe.lastIndex;
  }

  if (lastIndex < text.length) {
    nodes.push({ type: "text", text: text.slice(lastIndex) });
  }

  return nodes;
}

export function parseInlineTokens(text: string): InlineNode[] {
  return parseInlineTokensInternal(text, 0);
}

function splitTableRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) {
    trimmed = trimmed.slice(1);
  }
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) {
    trimmed = trimmed.slice(0, -1);
  }
  const cells: string[] = [];
  let current = "";
  for (let i = 0; i < trimmed.length; i += 1) {
    const ch = trimmed[i] ?? "";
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

const TABLE_SEP_RE = /^(?:\|\s*)?:?-{3,}:?(?:\s*\|\s*:?-{3,}:?)*(?:\s*\|)?$/;

function isTableStart(lines: readonly string[], idx: number): boolean {
  if (idx + 1 >= lines.length) {
    return false;
  }
  const header = lines[idx] ?? "";
  const sep = (lines[idx + 1] ?? "").trim();
  return header.includes("|") && TABLE_SEP_RE.test(sep);
}

function isBlockStart(
  lines: readonly string[],
  idx: number,
  allowBlockquote: boolean,
): boolean {
  const line = lines[idx] ?? "";
  if (/^\s*$/.test(line)) return true;
  if (/^\s*```/.test(line)) return true;
  if (/^\s*#{1,6}\s+/.test(line)) return true;
  if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) return true;
  if (allowBlockquote && /^\s*>\s?/.test(line)) return true;
  if (/^\s*[-*+]\s+/.test(line)) return true;
  if (/^\s*\d+\.\s+/.test(line)) return true;
  if (isTableStart(lines, idx)) return true;
  return false;
}

function scanCodeFenceEnd(lines: readonly string[], startIdx: number): number {
  let idx = startIdx + 1;
  while (idx < lines.length && !/^\s*```\s*$/.test(lines[idx] ?? "")) {
    idx += 1;
  }
  if (idx < lines.length) {
    idx += 1;
  }
  return idx;
}

function scanTableEnd(lines: readonly string[], startIdx: number): number {
  let idx = startIdx + 2;
  while (idx < lines.length) {
    const line = lines[idx] ?? "";
    if (!line.includes("|") || /^\s*$/.test(line)) {
      break;
    }
    idx += 1;
  }
  return idx;
}

function scanListEnd(lines: readonly string[], startIdx: number, ordered: boolean): number {
  const itemRe = ordered ? /^\s*\d+\.\s+(.*)$/ : /^\s*[-*+]\s+(.*)$/;
  let idx = startIdx;
  while (idx < lines.length && itemRe.test(lines[idx] ?? "")) {
    idx += 1;
  }
  return idx;
}

function scanBlockquoteEnd(lines: readonly string[], startIdx: number): number {
  let idx = startIdx;
  while (idx < lines.length && /^\s*>\s?/.test(lines[idx] ?? "")) {
    idx += 1;
  }
  return idx;
}

function scanParagraphEnd(
  lines: readonly string[],
  startIdx: number,
  allowBlockquote: boolean,
): number {
  let idx = startIdx + 1;
  while (idx < lines.length && !isBlockStart(lines, idx, allowBlockquote)) {
    idx += 1;
  }
  return idx;
}

function parseMarkdownBlocksInternal(
  markdown: string | null | undefined,
  blockquoteDepth: number,
): MarkdownBlock[] {
  const normalized = String(markdown ?? "").replace(/\r\n?/g, "\n");
  if (!normalized.trim()) {
    return [];
  }

  const allowBlockquote = blockquoteDepth < MAX_BLOCKQUOTE_DEPTH;
  const lines = normalized.split("\n");
  const blocks: MarkdownBlock[] = [];
  let idx = 0;

  while (idx < lines.length) {
    const line = lines[idx] ?? "";
    if (/^\s*$/.test(line)) {
      idx += 1;
      continue;
    }

    const startIdx = idx;

    if (/^\s*```/.test(line)) {
      const nextIdx = scanCodeFenceEnd(lines, startIdx);
      const openLine = line.trim();
      const lang = openLine.slice(3).trim();
      const hasClosingFence = nextIdx > startIdx + 1 && /^\s*```\s*$/.test(lines[nextIdx - 1] ?? "");
      const codeEndIdx = hasClosingFence ? nextIdx - 1 : nextIdx;
      const code = lines.slice(startIdx + 1, codeEndIdx).join("\n");
      const raw = lines.slice(startIdx, nextIdx).join("\n");
      blocks.push({ kind: "code", key: `code\0${raw}`, lang, code });
      idx = nextIdx;
      continue;
    }

    const headingMatch = /^\s*(#{1,6})\s+(.*)$/.exec(line);
    if (headingMatch?.[1]) {
      const level = headingMatch[1].length as 1 | 2 | 3 | 4 | 5 | 6;
      const headingText = (headingMatch[2] ?? "").trim();
      const raw = line;
      blocks.push({
        kind: "heading",
        key: `heading\0${raw}`,
        level,
        children: parseInlineTokens(headingText),
      });
      idx = startIdx + 1;
      continue;
    }

    if (/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      blocks.push({ kind: "hr", key: `hr\0${line}` });
      idx = startIdx + 1;
      continue;
    }

    if (isTableStart(lines, startIdx)) {
      const nextIdx = scanTableEnd(lines, startIdx);
      const headerCells = splitTableRow(lines[startIdx] ?? "");
      const headers = headerCells.map((cell) => parseInlineTokens(cell));
      const rows: InlineNode[][][] = [];
      for (let r = startIdx + 2; r < nextIdx; r += 1) {
        const rowCells = splitTableRow(lines[r] ?? "");
        const row: InlineNode[][] = [];
        for (let c = 0; c < headerCells.length; c += 1) {
          row.push(parseInlineTokens(rowCells[c] ?? ""));
        }
        rows.push(row);
      }
      const raw = lines.slice(startIdx, nextIdx).join("\n");
      blocks.push({ kind: "table", key: `table\0${raw}`, headers, rows });
      idx = nextIdx;
      continue;
    }

    if (allowBlockquote && /^\s*>\s?/.test(line)) {
      const nextIdx = scanBlockquoteEnd(lines, startIdx);
      const innerLines = lines.slice(startIdx, nextIdx).map((l) => l.replace(/^\s*>\s?/, ""));
      const raw = lines.slice(startIdx, nextIdx).join("\n");
      blocks.push({
        kind: "blockquote",
        key: `blockquote\0${raw}`,
        blocks: parseMarkdownBlocksInternal(innerLines.join("\n"), blockquoteDepth + 1),
      });
      idx = nextIdx;
      continue;
    }

    if (/^\s*[-*+]\s+/.test(line)) {
      const nextIdx = scanListEnd(lines, startIdx, false);
      const items: InlineNode[][] = [];
      for (let i = startIdx; i < nextIdx; i += 1) {
        const m = /^\s*[-*+]\s+(.*)$/.exec(lines[i] ?? "");
        if (m) {
          items.push(parseInlineTokens(m[1] ?? ""));
        }
      }
      const raw = lines.slice(startIdx, nextIdx).join("\n");
      blocks.push({ kind: "ul", key: `ul\0${raw}`, items });
      idx = nextIdx;
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      const nextIdx = scanListEnd(lines, startIdx, true);
      const items: InlineNode[][] = [];
      for (let i = startIdx; i < nextIdx; i += 1) {
        const m = /^\s*\d+\.\s+(.*)$/.exec(lines[i] ?? "");
        if (m) {
          items.push(parseInlineTokens(m[1] ?? ""));
        }
      }
      const raw = lines.slice(startIdx, nextIdx).join("\n");
      blocks.push({ kind: "ol", key: `ol\0${raw}`, items });
      idx = nextIdx;
      continue;
    }

    const nextIdx = scanParagraphEnd(lines, startIdx, allowBlockquote);
    const paraLines = lines.slice(startIdx, nextIdx).map((l) => parseInlineTokens(l));
    const raw = lines.slice(startIdx, nextIdx).join("\n");
    blocks.push({ kind: "p", key: `p\0${raw}`, lines: paraLines });
    idx = nextIdx;
  }

  return blocks;
}

export function parseMarkdownBlocks(markdown: string | null | undefined): MarkdownBlock[] {
  return parseMarkdownBlocksInternal(markdown, 0);
}

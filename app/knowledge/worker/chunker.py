from __future__ import annotations

import re
from dataclasses import dataclass

from app.shared.contracts.content import (
    compute_content_hash,
    format_board_post_content,
    normalize_content,
)

_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")
_CLAUSE_RE = re.compile(r"^(제\d+조(?:의\d+)?(?=$|[\s(\[:\uff1a]).*)$")


@dataclass(frozen=True)
class TextChunk:
    chunk_index: int
    section_title: str
    content: str
    content_hash: str


def _split_into_sections(normalized: str, default_section_title: str) -> list[tuple[str, str]]:
    """마크다운 제목(`^#{1,3} `)과 규정 조항(`^제\\d+조`) 경계 기준으로 본문을 섹션으로 나눈다."""
    lines = normalized.splitlines()
    raw_sections: list[tuple[int | None, str, list[str]]] = []
    current_level: int | None = None
    current_title = default_section_title
    current_lines: list[str] = []

    for line in lines:
        heading_match = _HEADING_RE.match(line)
        clause_match = _CLAUSE_RE.match(line) if heading_match is None else None

        if heading_match is not None:
            if current_lines:
                raw_sections.append((current_level, current_title, current_lines))
            current_level = len(heading_match.group(1))
            current_title = heading_match.group(2).strip()
            current_lines = [line]
        elif clause_match is not None:
            if current_lines:
                raw_sections.append((current_level, current_title, current_lines))
            current_level = 2
            current_title = clause_match.group(1).strip()
            current_lines = [line]
        else:
            current_lines.append(line)

    if current_lines:
        raw_sections.append((current_level, current_title, current_lines))

    # 문서 최상단 단독 H1 제목(예: `# 사내 경비 규정 (POL-EXPENSE)`)은 하위 섹션 앞에 유지한다.
    doc_header_line: str | None = None
    if len(raw_sections) > 1:
        first_level, _first_title, first_lines = raw_sections[0]
        non_empty_first = [ln for ln in first_lines if ln.strip()]
        if first_level == 1 and len(non_empty_first) == 1:
            doc_header_line = non_empty_first[0]
            raw_sections = raw_sections[1:]

    sections: list[tuple[str, str]] = []
    for _level, title, sec_lines in raw_sections:
        body = "\n".join(sec_lines).strip()
        if not body:
            continue
        if doc_header_line is not None:
            body = f"{doc_header_line}\n{body}"
        sections.append((title, body))

    return sections


def _split_long_section(text: str, *, max_chars: int, overlap: int) -> list[str]:
    """`max_chars`를 넘는 섹션을 단락·문장 경계 우선으로 겹치게 분할한다."""
    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []
    start = 0
    text_len = len(text)
    min_step = max(1, max_chars - overlap)

    while start < text_len:
        end = min(text_len, start + max_chars)
        if end < text_len:
            search_floor = start + overlap + max(min_step // 2, 1)
            candidate_end = end
            if search_floor < end:
                for sep in ("\n\n", "\n", ". ", " "):
                    pos = text.rfind(sep, search_floor, end)
                    if pos != -1 and pos > start + overlap:
                        candidate_end = pos + (len(sep) if sep == ". " else 0)
                        break
            end = candidate_end

        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)

        if end >= text_len:
            break

        next_start = max(end - overlap, start + 1)
        if next_start <= start:
            next_start = start + min_step
        start = next_start

    return chunks


def chunk_document(
    text: str,
    *,
    max_chars: int = 500,
    overlap: int = 80,
    default_section_title: str = "",
) -> list[TextChunk]:
    """마크다운·규정·게시글 본문을 제목과 조항 우선으로 청킹한다(기본 500자, 겹침 80자)."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    if overlap < 0 or overlap >= max_chars:
        raise ValueError("overlap must satisfy 0 <= overlap < max_chars")

    normalized = normalize_content(text)
    if not normalized:
        return []

    sections = _split_into_sections(normalized, default_section_title=default_section_title)
    chunks: list[TextChunk] = []
    idx = 0
    for section_title, section_text in sections:
        for piece in _split_long_section(section_text, max_chars=max_chars, overlap=overlap):
            chunks.append(
                TextChunk(
                    chunk_index=idx,
                    section_title=section_title[:200],
                    content=piece,
                    content_hash=compute_content_hash(piece),
                )
            )
            idx += 1

    return chunks


__all__ = [
    "TextChunk",
    "chunk_document",
    "compute_content_hash",
    "format_board_post_content",
    "normalize_content",
]

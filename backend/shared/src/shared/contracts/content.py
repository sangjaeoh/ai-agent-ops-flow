from __future__ import annotations

import hashlib


def normalize_content(text: str) -> str:
    # 프로듀서와 인덱서 간 해시 일관성을 맞추기 위해 개행과 줄 끝 공백을 정규화한다.
    normalized_newlines = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in normalized_newlines.strip().splitlines())


def compute_content_hash(text: str) -> str:
    return hashlib.sha256(normalize_content(text).encode("utf-8")).hexdigest()


def format_board_post_content(
    *,
    title: str,
    department: str,
    category: str,
    content: str,
) -> str:
    # Ops 아웃박스 해싱과 Knowledge 청킹이 공유하는 게시글 포맷
    return f"{title}\n[{department}/{category}]\n{content}"

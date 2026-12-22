from __future__ import annotations

import re
import threading
from functools import lru_cache

from kiwipiepy import Kiwi

# kiwipiepy 형태소 분석 결과에서 유지할 품사 태그
ALLOWED_POS_TAGS: frozenset[str] = frozenset(
    {
        "NNG",  # 일반 명사
        "NNP",  # 고유 명사
        "NNB",  # 의존 명사
        "NR",  # 수사
        "VV",  # 동사
        "VA",  # 형용사
        "SL",  # 외국어
        "SN",  # 숫자
    }
)

# 낮을수록 pg_bigm 패턴 선택 우선순위가 높다.
_BIGM_TAG_PRIORITY: dict[str, int] = {
    "NNP": 1,
    "SL": 1,
    "NNG": 2,
    "NR": 3,
    "SN": 3,
    "VV": 4,
    "VA": 4,
    "NNB": 5,
}

# kiwipiepy가 쪼갤 수 있는 조항 번호와 문서 코드 보존 패턴
_CLAUSE_ARTICLE_RE = re.compile(r"제\d+조(?:의\d+)?")
_CLAUSE_PARAGRAPH_RE = re.compile(r"\d+항")
_DOC_CODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]+(?:-[A-Za-z0-9]+)+(?![A-Za-z0-9])")

_TSQUERY_DISALLOWED_RE = re.compile(r"[^\w가-힣-]")
_MULTI_HYPHEN_RE = re.compile(r"-{2,}")
_HAS_CONTENT_CHAR_RE = re.compile(r"[A-Za-z0-9가-힣]")

_kiwi_lock = threading.Lock()


@lru_cache(maxsize=1)
def get_kiwi() -> Kiwi:
    return Kiwi(model_type="cong", num_workers=1)


def _extract_preserved_tokens(text: str) -> list[str]:
    matches: list[tuple[int, str]] = []
    for pattern in (_DOC_CODE_RE, _CLAUSE_ARTICLE_RE, _CLAUSE_PARAGRAPH_RE):
        for match in pattern.finditer(text):
            matches.append((match.start(), match.group(0)))
    matches.sort(key=lambda item: item[0])

    preserved: list[str] = []
    seen_lower: set[str] = set()
    for _, token in matches:
        key = token.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            preserved.append(token)
    return preserved


def _analyze_kiwi_tokens(text: str) -> list[tuple[str, str]]:
    kiwi = get_kiwi()
    with _kiwi_lock:
        raw_tokens = kiwi.tokenize(text)
    result: list[tuple[str, str]] = []
    for tok in raw_tokens:
        if tok.tag in ALLOWED_POS_TAGS:
            form = tok.form.strip()
            if form:
                result.append((form, tok.tag))
    return result


def extract_tokens(text: str) -> list[str]:
    if not text or not text.strip():
        return []

    tokens: list[str] = []
    seen_lower: set[str] = set()

    for token in _extract_preserved_tokens(text):
        key = token.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            tokens.append(token)

    for form, _tag in _analyze_kiwi_tokens(text):
        key = form.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            tokens.append(form)

    return tokens


def tokenize_for_index(text: str) -> str:
    return " ".join(extract_tokens(text))


def sanitize_tsquery_token(token: str) -> str:
    cleaned = _TSQUERY_DISALLOWED_RE.sub("", token)
    cleaned = _MULTI_HYPHEN_RE.sub("-", cleaned).strip("-_")
    if not cleaned or not _HAS_CONTENT_CHAR_RE.search(cleaned):
        return ""
    return cleaned


def build_tsquery(text: str) -> str:
    if not text or not text.strip():
        return ""

    sanitized: list[str] = []
    seen_lower: set[str] = set()
    for token in extract_tokens(text):
        clean = sanitize_tsquery_token(token)
        if not clean:
            continue
        key = clean.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            sanitized.append(clean)

    return " | ".join(sanitized)


def escape_like_pattern(token: str) -> str:
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped.lower()}%"


def extract_bigm_patterns(text: str, *, max_patterns: int = 8) -> list[str]:
    if not text or not text.strip() or max_patterns <= 0:
        return []

    prioritized: list[tuple[int, int, str]] = []
    seen_lower: set[str] = set()
    order = 0

    for token in _extract_preserved_tokens(text):
        if len(token) < 2:
            continue
        key = token.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            prioritized.append((0, order, token))
            order += 1

    for form, tag in _analyze_kiwi_tokens(text):
        if len(form) < 2:
            continue
        key = form.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            prioritized.append((_BIGM_TAG_PRIORITY.get(tag, 9), order, form))
            order += 1

    prioritized.sort(key=lambda item: (item[0], item[1]))
    return [escape_like_pattern(token) for _, _, token in prioritized[:max_patterns]]

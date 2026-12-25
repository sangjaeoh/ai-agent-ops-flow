from __future__ import annotations

import re
import threading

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

# kiwipiepy가 쪼갤 수 있는 조항 번호와 문서 코드 보존 패턴
_CLAUSE_ARTICLE_RE = re.compile(r"제\d+조(?:의\d+)?")
_CLAUSE_PARAGRAPH_RE = re.compile(r"\d+항")
_DOC_CODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]+(?:-[A-Za-z0-9]+)+(?![A-Za-z0-9])")

_TSQUERY_DISALLOWED_RE = re.compile(r"[^\w가-힣-]")
_MULTI_HYPHEN_RE = re.compile(r"-{2,}")
_HAS_CONTENT_CHAR_RE = re.compile(r"[A-Za-z0-9가-힣]")

_kiwi_init_lock = threading.Lock()
_kiwi_tokenize_lock = threading.Lock()
_kiwi_instance: Kiwi | None = None


def get_kiwi() -> Kiwi:
    global _kiwi_instance
    instance = _kiwi_instance
    if instance is not None:
        return instance
    with _kiwi_init_lock:
        if _kiwi_instance is None:
            # WHY: kiwipiepy 지연 초기화(doPrepare)까지 락 안에서 마친 뒤 발행해 콜드 스타트 중복 생성과 미준비 접근을 막는다.
            candidate = Kiwi(model_type="cong", num_workers=1)
            candidate.tokenize("")
            _kiwi_instance = candidate
        return _kiwi_instance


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


def _analyze_kiwi_tokens(text: str) -> list[str]:
    kiwi = get_kiwi()
    with _kiwi_tokenize_lock:
        raw_tokens = kiwi.tokenize(text)
    result: list[str] = []
    for tok in raw_tokens:
        if tok.tag in ALLOWED_POS_TAGS:
            form = tok.form.strip()
            if form:
                result.append(form)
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

    for form in _analyze_kiwi_tokens(text):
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

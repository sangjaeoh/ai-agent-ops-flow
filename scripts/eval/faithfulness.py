"""답변 인용 근거(citation-grounding) 및 충실도 스모크 평가 모듈."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

_SOURCE_ID_RE = re.compile(r"(?:policy:[A-Za-z0-9_-]+:v\d+#c\d+|post:[A-Za-z0-9_-]+:v\d+#c\d+)")
_DOC_CODE_RE = re.compile(r"(?<![A-Za-z0-9])POL-[A-Z0-9-]+(?![A-Za-z0-9])")
_NUMERIC_FACT_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:원|일|시간|분|%|개월|회|건)")
_ABSTENTION_PHRASES: tuple[str, ...] = (
    "찾지 못했",
    "확인할 수 없",
    "관련 문서가 없",
    "근거가 없",
    "일시적인 장애",
    "일시적으로 장애",
)


@dataclass(frozen=True)
class FaithfulnessSample:
    """단일 턴의 답변·출처·기대 거절 여부를 묶은 충실도 평가 입력."""

    query_id: str
    answer: str
    sources: Sequence[dict[str, Any] | str]
    expected_abstention: bool = False


@dataclass(frozen=True)
class FaithfulnessResult:
    """단일 턴의 인용 정합성·수치 근거·미검증 주장 점검 결과."""

    query_id: str
    cited_refs: list[str]
    matched_refs: list[str]
    unknown_refs: list[str]
    has_grounding: bool
    numeric_facts_grounded: bool
    abstention_consistent: bool
    passed: bool


def extract_citation_references(answer: str) -> list[str]:
    """답변 텍스트에서 `source_id` 및 `POL-*` 규정 코드 인용을 등장 순서대로 중복 없이 추출한다."""
    seen: set[str] = set()
    refs: list[str] = []
    for pattern in (_SOURCE_ID_RE, _DOC_CODE_RE):
        for match in pattern.finditer(answer):
            token = match.group(0)
            if token not in seen:
                seen.add(token)
                refs.append(token)
    return refs


def _collect_source_identifiers_and_text(
    sources: Sequence[dict[str, Any] | str],
) -> tuple[set[str], str]:
    known_ids: set[str] = set()
    corpus_parts: list[str] = []
    for src in sources:
        if isinstance(src, str):
            corpus_parts.append(src)
            for ref in extract_citation_references(src):
                known_ids.add(ref)
            continue
        source_id = str(src.get("source_id") or "").strip()
        if source_id:
            known_ids.add(source_id)
            if source_id.startswith("policy:"):
                parts = source_id.split(":")
                if len(parts) >= 2 and parts[1]:
                    known_ids.add(parts[1])
        for field_name in ("title", "section_title", "content", "doc_key"):
            val = src.get(field_name)
            if isinstance(val, str) and val.strip():
                corpus_parts.append(val)
                for ref in extract_citation_references(val):
                    known_ids.add(ref)
    return known_ids, "\n".join(corpus_parts)


def _normalize_numeric_fact(raw: str) -> str:
    return re.sub(r"\s+", "", raw)


def evaluate_citation_grounding(
    answer: str,
    sources: Sequence[dict[str, Any] | str],
    *,
    query_id: str = "sample",
    expected_abstention: bool = False,
) -> FaithfulnessResult:
    """답변이 검색된 출처와 정합성을 유지하는지 검증한다."""
    cleaned_answer = answer.strip()
    cited_refs = extract_citation_references(cleaned_answer)
    known_ids, corpus_text = _collect_source_identifiers_and_text(sources)

    matched_refs = [ref for ref in cited_refs if ref in known_ids]
    unknown_refs = [ref for ref in cited_refs if ref not in known_ids]

    if expected_abstention:
        abstention_consistent = any(phrase in cleaned_answer for phrase in _ABSTENTION_PHRASES) and not unknown_refs
        return FaithfulnessResult(
            query_id=query_id,
            cited_refs=cited_refs,
            matched_refs=matched_refs,
            unknown_refs=unknown_refs,
            has_grounding=len(unknown_refs) == 0,
            numeric_facts_grounded=True,
            abstention_consistent=abstention_consistent,
            passed=abstention_consistent,
        )

    has_grounding = bool(sources) and (len(matched_refs) > 0 or not cited_refs) and len(unknown_refs) == 0
    if corpus_text:
        corpus_facts = {_normalize_numeric_fact(m.group(0)) for m in _NUMERIC_FACT_RE.finditer(corpus_text)}
        answer_facts = [_normalize_numeric_fact(m.group(0)) for m in _NUMERIC_FACT_RE.finditer(cleaned_answer)]
        numeric_facts_grounded = all(fact in corpus_facts for fact in answer_facts) if corpus_facts else True
    else:
        numeric_facts_grounded = True

    passed = bool(cleaned_answer) and has_grounding and numeric_facts_grounded
    return FaithfulnessResult(
        query_id=query_id,
        cited_refs=cited_refs,
        matched_refs=matched_refs,
        unknown_refs=unknown_refs,
        has_grounding=has_grounding,
        numeric_facts_grounded=numeric_facts_grounded,
        abstention_consistent=True,
        passed=passed,
    )


def summarize_faithfulness_smoke(samples: Sequence[FaithfulnessSample]) -> dict[str, Any]:
    """여러 샘플에 대한 인용 정합성·수치 근거 스모크 통과율을 집계한다."""
    results = [
        evaluate_citation_grounding(
            sample.answer,
            sample.sources,
            query_id=sample.query_id,
            expected_abstention=sample.expected_abstention,
        )
        for sample in samples
    ]
    total = len(results)
    passed_count = sum(1 for res in results if res.passed)
    pass_rate = round(passed_count / total, 4) if total else 0.0
    return {
        "samples_count": total,
        "passed_count": passed_count,
        "pass_rate": pass_rate,
        "unknown_citation_count": sum(len(res.unknown_refs) for res in results),
        "results": results,
    }

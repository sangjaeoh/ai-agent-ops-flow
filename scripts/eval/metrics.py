from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.shared.contracts.retrieval import SearchItem, SearchResponse


def normalize_doc_key(item: SearchItem | dict[str, Any]) -> str:
    """검색 결과를 골든셋 표준 `doc_key`(`policy:{code}`, `post:{seed_key}`)로 정규화한다.

    `SearchItem` 객체와 원본 JSON dict를 모두 처리하며, `post:{id}` 항목은
    `metadata["seed_key"]`가 있으면 이를 우선 사용해 골든셋 매칭을 결정적으로 유지한다.
    """
    source_record_id: Any
    if isinstance(item, SearchItem):
        source_type = str(item.source_type)
        doc_key = item.doc_key
        source_key = item.source_key
        source_record_id = item.source_record_id
        metadata: dict[str, Any] = item.metadata or {}
    else:
        source_type = str(item.get("source_type") or "")
        doc_key = str(item.get("doc_key") or "")
        source_key = str(item.get("source_key") or "")
        source_record_id = item.get("source_record_id")
        raw_meta = item.get("metadata")
        metadata = raw_meta if isinstance(raw_meta, dict) else {}

    doc_key_clean = doc_key.strip()
    if source_type == "POLICY_DOC" or doc_key_clean.startswith("policy:"):
        doc_code = str(metadata.get("doc_code") or "").strip()
        if not doc_code and source_key.strip():
            doc_code = source_key.strip()
        if not doc_code and doc_key_clean.startswith("policy:"):
            doc_code = doc_key_clean.split(":", 2)[1].split("#", 1)[0].strip()
        if doc_code:
            return f"policy:{doc_code}"
        return doc_key_clean

    seed_key = str(metadata.get("seed_key") or "").strip()
    if seed_key:
        return f"post:{seed_key}"
    if doc_key_clean.startswith("post:"):
        suffix = doc_key_clean.split(":", 2)[1].split("#", 1)[0].strip()
        if suffix:
            return f"post:{suffix}"
        return doc_key_clean
    if source_key.strip():
        return f"post:{source_key.strip()}"
    if source_record_id is not None:
        return f"post:{source_record_id}"
    return doc_key_clean


def compute_hit_at_k(
    retrieved_doc_keys: Sequence[str],
    expected_doc_keys: Sequence[str],
    *,
    k: int = 5,
) -> float:
    """상위 K개 결과에 기대 문서 키가 하나 이상 포함되면 1.0, 아니면 0.0을 반환한다."""
    if not expected_doc_keys or k <= 0:
        return 0.0
    expected = set(expected_doc_keys)
    return 1.0 if any(doc_key in expected for doc_key in retrieved_doc_keys[:k]) else 0.0


def compute_all_expected_hit_at_k(
    retrieved_doc_keys: Sequence[str],
    expected_doc_keys: Sequence[str],
    *,
    k: int = 5,
) -> float:
    """상위 K개 결과에 기대 문서 키가 모두 포함되면 1.0, 아니면 0.0을 반환한다(multi_doc_cross 평가용)."""
    if not expected_doc_keys or k <= 0:
        return 0.0
    top_set = set(retrieved_doc_keys[:k])
    return 1.0 if all(doc_key in top_set for doc_key in expected_doc_keys) else 0.0


def compute_mrr(
    retrieved_doc_keys: Sequence[str],
    expected_doc_keys: Sequence[str],
) -> float:
    """처음 일치한 기대 문서 키의 역순위(1/rank)를 반환하고, 없으면 0.0을 반환한다."""
    if not expected_doc_keys:
        return 0.0
    expected = set(expected_doc_keys)
    for rank, doc_key in enumerate(retrieved_doc_keys, start=1):
        if doc_key in expected:
            return 1.0 / rank
    return 0.0


def is_abstained_response(response: SearchResponse | dict[str, Any]) -> bool:
    if isinstance(response, SearchResponse):
        return bool(response.abstained or response.signal == "NO_RELEVANT_DOCUMENTS" or len(response.items) == 0)
    items = response.get("items") or []
    return bool(response.get("abstained") or response.get("signal") == "NO_RELEVANT_DOCUMENTS" or len(items) == 0)


def compute_negative_abstention_rate(responses: Sequence[SearchResponse | dict[str, Any]]) -> float:
    if not responses:
        return 0.0
    abstained_count = sum(1 for res in responses if is_abstained_response(res))
    return abstained_count / len(responses)

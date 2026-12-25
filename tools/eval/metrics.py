from __future__ import annotations

from collections.abc import Mapping, Sequence

from shared.contracts.retrieval import SearchItem, SearchResponse


def normalize_doc_key(item: SearchItem) -> str:
    source_type = str(item.source_type)
    doc_key = item.doc_key
    source_key = item.source_key
    metadata = item.metadata or {}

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

    if doc_key_clean.startswith("post:"):
        suffix = doc_key_clean.split(":", 2)[1].split("#", 1)[0].strip()
        if suffix:
            return f"post:{suffix}"
        return doc_key_clean
    if source_key.strip():
        return f"post:{source_key.strip()}"
    return doc_key_clean


def to_scoring_doc_key(doc_key: str, alias_to_uuid: Mapping[str, str] | None = None) -> str:
    if not alias_to_uuid or not doc_key.startswith("post:"):
        return doc_key
    suffix = doc_key.split(":", 1)[1].strip()
    resolved_uuid = alias_to_uuid.get(suffix)
    return f"post:{resolved_uuid}" if resolved_uuid else doc_key


def to_display_doc_key(doc_key: str, uuid_to_alias: Mapping[str, str] | None = None) -> str:
    if not uuid_to_alias or not doc_key.startswith("post:"):
        return doc_key
    suffix = doc_key.split(":", 1)[1].strip()
    resolved_alias = uuid_to_alias.get(suffix)
    return f"post:{resolved_alias}" if resolved_alias else doc_key


def compute_hit_at_k(
    retrieved_doc_keys: Sequence[str],
    expected_doc_keys: Sequence[str],
    *,
    k: int = 5,
) -> float:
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
    if not expected_doc_keys or k <= 0:
        return 0.0
    top_set = set(retrieved_doc_keys[:k])
    return 1.0 if all(doc_key in top_set for doc_key in expected_doc_keys) else 0.0


def compute_mrr(
    retrieved_doc_keys: Sequence[str],
    expected_doc_keys: Sequence[str],
) -> float:
    if not expected_doc_keys:
        return 0.0
    expected = set(expected_doc_keys)
    for rank, doc_key in enumerate(retrieved_doc_keys, start=1):
        if doc_key in expected:
            return 1.0 / rank
    return 0.0


def is_abstained_response(response: SearchResponse) -> bool:
    return bool(response.abstained or response.signal == "NO_RELEVANT_DOCUMENTS" or len(response.items) == 0)


def compute_negative_abstention_rate(responses: Sequence[SearchResponse]) -> float:
    if not responses:
        return 0.0
    abstained_count = sum(1 for res in responses if is_abstained_response(res))
    return abstained_count / len(responses)

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.outputs import LLMResult

from app.ops.llm import LITELLM_MODEL_METADATA_KEY
from app.ops.observability import normalize_model_name
from app.shared.retrieval_contracts import SearchItem, SearchResponse
from scripts.eval.config import (
    DEFAULT_FALLBACK_PRICING,
    DEFAULT_MODEL_PRICING_USD,
    ModelPricing,
)


def estimate_token_cost_usd(
    *,
    model_name: str | None,
    input_tokens: int,
    output_tokens: int,
    pricing_table: dict[str, ModelPricing] | None = None,
) -> float:
    """입출력 토큰 수와 정규화한 모델명으로 예상 USD 비용을 계산한다."""
    table = pricing_table or DEFAULT_MODEL_PRICING_USD
    normalized = normalize_model_name(model_name) if model_name else None
    pricing = table.get(normalized or "", DEFAULT_FALLBACK_PRICING)
    in_tok = max(0, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    cost = (in_tok / 1_000_000.0) * pricing.input_per_1m_usd + (out_tok / 1_000_000.0) * pricing.output_per_1m_usd
    return round(cost, 8)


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


@dataclass
class CallUsageRecord:
    model_name: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost_usd: float


class SlidingWindowRpmPacer:
    """Gemini 무료 티어 15 RPM 429 오류를 피하기 위해 벤치마크 턴 사이 호출 속도를 조절하는 슬라이딩 윈도우 페이서."""

    def __init__(self, *, rpm_limit: int = 14, window_sec: float = 62.0) -> None:
        self.rpm_limit = max(0, int(rpm_limit))
        self.window_sec = float(window_sec)
        self._timestamps: deque[float] = deque()

    def record_calls(self, count: int, *, now: float | None = None) -> None:
        if self.rpm_limit <= 0 or count <= 0:
            return
        ts = time.monotonic() if now is None else now
        for _ in range(count):
            self._timestamps.append(ts)
        self._prune(ts)

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_sec
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def compute_wait_sec(self, *, needed_calls: int = 1, now: float | None = None) -> float:
        if self.rpm_limit <= 0:
            return 0.0
        ts = time.monotonic() if now is None else now
        self._prune(ts)
        needed = min(max(1, needed_calls), self.rpm_limit)
        while len(self._timestamps) + needed > self.rpm_limit:
            excess = (len(self._timestamps) + needed) - self.rpm_limit
            target_ts = self._timestamps[excess - 1]
            return max(0.0, (target_ts + self.window_sec) - ts)
        return 0.0

    async def wait_before_turn(self, *, needed_calls: int = 1) -> float:
        wait_sec = self.compute_wait_sec(needed_calls=needed_calls)
        if wait_sec > 0:
            await asyncio.sleep(wait_sec)
            self._prune(time.monotonic())
        return wait_sec


class TokenUsageCollectorCallback(AsyncCallbackHandler):
    """실행 중 모든 LLM 호출의 `AIMessage.usage_metadata` 토큰 수와 실제 모델명을 수집하는 콜백."""

    def __init__(self, pricing_table: dict[str, ModelPricing] | None = None) -> None:
        super().__init__()
        self.pricing_table: dict[str, ModelPricing] = dict(pricing_table or DEFAULT_MODEL_PRICING_USD)
        self.calls: list[CallUsageRecord] = []

    @property
    def total_input_tokens(self) -> int:
        return sum(c.input_tokens for c in self.calls)

    @property
    def total_output_tokens(self) -> int:
        return sum(c.output_tokens for c in self.calls)

    @property
    def total_tokens(self) -> int:
        return sum(c.total_tokens for c in self.calls)

    @property
    def total_cost_usd(self) -> float:
        return round(sum(c.estimated_cost_usd for c in self.calls), 8)

    async def on_llm_end(self, response: LLMResult, **_kwargs: Any) -> None:
        input_tokens = 0
        output_tokens = 0
        total_tokens = 0
        raw_model: str | None = None

        if response.generations and response.generations[-1]:
            last_gen = response.generations[-1][-1]
            message = getattr(last_gen, "message", None)
            usage = getattr(message, "usage_metadata", None)
            if isinstance(usage, dict):
                input_tokens = int(usage.get("input_tokens") or 0)
                output_tokens = int(usage.get("output_tokens") or 0)
                total_tokens = int(usage.get("total_tokens") or (input_tokens + output_tokens))
            meta = getattr(message, "response_metadata", None)
            if isinstance(meta, dict):
                candidate = meta.get(LITELLM_MODEL_METADATA_KEY) or meta.get("model_name") or meta.get("model")
                if isinstance(candidate, str) and candidate.strip():
                    raw_model = candidate.strip()

        if (input_tokens == 0 and output_tokens == 0) and isinstance(response.llm_output, dict):
            token_usage = response.llm_output.get("token_usage") or response.llm_output.get("usage")
            if isinstance(token_usage, dict):
                input_tokens = int(token_usage.get("prompt_tokens") or token_usage.get("input_tokens") or 0)
                output_tokens = int(token_usage.get("completion_tokens") or token_usage.get("output_tokens") or 0)
                total_tokens = int(token_usage.get("total_tokens") or (input_tokens + output_tokens))

        if not raw_model and isinstance(response.llm_output, dict):
            candidate = response.llm_output.get("model_name") or response.llm_output.get("model")
            if isinstance(candidate, str) and candidate.strip():
                raw_model = candidate.strip()

        normalized_model = normalize_model_name(raw_model) or "unknown"
        cost = estimate_token_cost_usd(
            model_name=normalized_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            pricing_table=self.pricing_table,
        )
        self.calls.append(
            CallUsageRecord(
                model_name=normalized_model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                estimated_cost_usd=cost,
            )
        )

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from collections import Counter, deque
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse, urlunparse

import psycopg
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import LLMResult
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.ops.agent.graph import build_ops_graph, extract_streamable_text
from app.ops.agent.nodes.compression import PRUNE_TRIGGER_MESSAGES
from app.ops.agent.state import AgentContext
from app.ops.config import OpsSettings
from app.ops.domain.repository import insert_chat_audit_log
from app.ops.llm import LITELLM_MODEL_METADATA_KEY, ModelRouter
from app.ops.mcp_client import McpClient
from app.ops.observability import ObservabilityManager, normalize_model_name
from app.ops.retrieval_client import RetrievalClient
from app.shared.database import create_langgraph_pool
from app.shared.enums import SearchMode
from app.shared.retrieval_contracts import SearchItem, SearchResponse
from app.shared.sqlalchemy import (
    create_async_pg_engine,
    create_session_factory,
    probe_engine_startup,
)
from app.shared.version import APP_VERSION_SHORT

DEFAULT_GOLDEN_SET_PATH = ROOT_DIR / "data" / "eval_golden_set.json"

REQUIRED_BUCKETS: tuple[str, ...] = (
    "exact_clause_code",
    "korean_2gram_typo",
    "pure_semantic",
    "multi_doc_cross",
    "negative_unanswerable",
)

SEARCH_MODES: tuple[SearchMode, ...] = (SearchMode.VECTOR, SearchMode.LEXICAL, SearchMode.HYBRID_RERANK)
NEGATIVE_ABSTENTION_MIN_RATE = 0.80

SIMPLE_ROUTING_QUERIES: tuple[str, ...] = (
    "안녕하세요, 무엇을 도와줄 수 있나요?",
    "반갑습니다! 오늘도 잘 부탁드립니다.",
    "당신은 어떤 기능을 도와주는 어시스턴트인가요? 한 문장으로 소개해 주세요.",
    "고마워요, 나중에 필요할 때 다시 질문할게요.",
)

COMPRESSION_10_TURN_QUERIES: tuple[str, ...] = (
    "POL-EXPENSE 제4조 2항 팀 회식비 기본 한도와 12월 연말 예외 한도를 자세히 비교해 주세요.",
    "야근 식대 한도와 야근 귀가 택시비 영수증 인정 기준을 정리해 주세요.",
    "국내 지방 출장 시 숙박비와 식비 정산 한도, 그리고 건당 20만원 이상 경비 승인 권한은 어떻게 되나요?",
    "직무 도서 및 온라인 강의비 분기 지원 한도와 4분기 영수증 신청 마감일을 알려주세요.",
    "POL-LEAVE 기준 3영업일 이상 연속 휴가 신청 기한과 총무팀 사전 안내 절차를 알려주세요.",
    "미사용 연차 이월 상한과 연말 집중 휴가 기간, 그리고 유급 병가 소견서 제출 기준을 알려주세요.",
    "종합건강검진 당일 휴무 처리와 사원증 분실 시 임시 출입증 및 재발급 절차를 알려주세요.",
    "업무용 노트북 교체 주기와 개발 직군 기본 RAM 사양, 그리고 대회의실 노쇼 자동 취소 기준을 알려주세요.",
    "사내 VPN 정기 점검 일정과 동절기 사무실 난방 기본 가동 시간 및 주말 연장 신청 마감은 언제인가요?",
    "POL-SECURITY 기준 외부 Webhook 허용 채널 목록, HITL 승인 절차, 그리고 보안 사고 신고 채널을 요약해 주세요.",
)


@dataclass(frozen=True)
class ModelPricing:
    """입력·출력 100만 토큰당 USD 단가."""

    input_per_1m_usd: float
    output_per_1m_usd: float


DEFAULT_MODEL_PRICING_USD: dict[str, ModelPricing] = {
    "gemini-3.5-flash-lite": ModelPricing(input_per_1m_usd=0.10, output_per_1m_usd=0.40),
    "gemini-3.1-flash-lite": ModelPricing(input_per_1m_usd=0.10, output_per_1m_usd=0.40),
    "gemini-2.5-flash-lite": ModelPricing(input_per_1m_usd=0.10, output_per_1m_usd=0.40),
    "gemini-2.5-flash": ModelPricing(input_per_1m_usd=0.30, output_per_1m_usd=2.50),
    "gemini-3-flash-preview": ModelPricing(input_per_1m_usd=0.30, output_per_1m_usd=2.50),
    "gemini-3.5-flash": ModelPricing(input_per_1m_usd=0.30, output_per_1m_usd=2.50),
    "gemini-3.6-flash": ModelPricing(input_per_1m_usd=0.30, output_per_1m_usd=2.50),
    "gemini-3.1-pro-preview": ModelPricing(input_per_1m_usd=1.25, output_per_1m_usd=10.00),
    "gemini-4-hydrogen": ModelPricing(input_per_1m_usd=0.50, output_per_1m_usd=3.00),
    "ops-fast": ModelPricing(input_per_1m_usd=0.10, output_per_1m_usd=0.40),
    "ops-main": ModelPricing(input_per_1m_usd=0.10, output_per_1m_usd=0.40),
}
DEFAULT_FALLBACK_PRICING = ModelPricing(input_per_1m_usd=0.10, output_per_1m_usd=0.40)


class GoldenQuery(BaseModel):
    id: str = Field(min_length=1)
    bucket: Literal[
        "exact_clause_code",
        "korean_2gram_typo",
        "pure_semantic",
        "multi_doc_cross",
        "negative_unanswerable",
    ]
    query: str = Field(min_length=1)
    expected_doc_keys: list[str] = Field(default_factory=list)


class _BenchmarkEnvSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ops_db_dsn: str = ""
    ops_api_rw_password: str = "ops_rw_pass"
    postgres_db: str = "ops_flow"
    postgres_host_port: int = 5432

    litellm_llm_base_url: str = "http://litellm:4000/v1"
    litellm_master_key: str = "dev-litellm-master-key"
    litellm_host_port: int = 4000
    llm_fast_alias: str = "ops-fast"
    llm_main_alias: str = "ops-main"

    retrieval_service_url: str = "http://retrieval-service:8002"
    internal_api_token: str = "dev-internal-token"

    mcp_enabled: bool = True
    mcp_server_url: str = "http://mcp-server:8001/mcp"
    mcp_api_token: str = "dev-mcp-secret"

    default_user_id: str = "EMP-001"
    max_iterations: int = 3

    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = "https://cloud.langfuse.com"


def load_pricing_table(raw_json: str | None = None) -> dict[str, ModelPricing]:
    """기본 모델 단가 테이블에 환경변수나 인자로 받은 JSON 오버라이드를 병합한다."""
    table = dict(DEFAULT_MODEL_PRICING_USD)
    source = raw_json if raw_json is not None else os.environ.get("EVAL_MODEL_PRICING_JSON", "").strip()
    if not source:
        return table
    parsed = json.loads(source)
    if not isinstance(parsed, dict):
        raise ValueError("EVAL_MODEL_PRICING_JSON must be a JSON object mapping model name -> {input, output}.")
    for model_name, entry in parsed.items():
        if not isinstance(entry, dict):
            continue
        inp = float(entry.get("input_per_1m_usd", entry.get("input", DEFAULT_FALLBACK_PRICING.input_per_1m_usd)))
        out = float(entry.get("output_per_1m_usd", entry.get("output", DEFAULT_FALLBACK_PRICING.output_per_1m_usd)))
        normalized = normalize_model_name(str(model_name)) or str(model_name).strip()
        table[normalized] = ModelPricing(input_per_1m_usd=inp, output_per_1m_usd=out)
    return table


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
    if isinstance(item, SearchItem):
        source_type = item.source_type
        doc_key = item.doc_key
        source_key = item.source_key
        source_record_id = item.source_record_id
        metadata = item.metadata or {}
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
    return bool(
        response.get("abstained")
        or response.get("signal") == "NO_RELEVANT_DOCUMENTS"
        or len(items) == 0
    )


def compute_negative_abstention_rate(responses: Sequence[SearchResponse | dict[str, Any]]) -> float:
    if not responses:
        return 0.0
    abstained_count = sum(1 for res in responses if is_abstained_response(res))
    return abstained_count / len(responses)


def load_golden_set(path: Path = DEFAULT_GOLDEN_SET_PATH) -> list[GoldenQuery]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Golden set must be a JSON array: {path}")
    queries = [GoldenQuery.model_validate(entry) for entry in raw]
    ids = [q.id for q in queries]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate query IDs found in eval_golden_set.json")
    return queries


def summarize_retrieval_mode(
    mode: SearchMode,
    golden_queries: Sequence[GoldenQuery],
    responses_by_id: dict[str, SearchResponse],
    latencies_ms_by_id: dict[str, float],
    *,
    top_k: int = 5,
) -> dict[str, Any]:
    """단일 검색 모드의 Hit@5, MRR, Negative Abstention과 버킷별 지표를 집계한다."""
    positive_hits: list[float] = []
    positive_mrrs: list[float] = []
    negative_responses: list[SearchResponse] = []
    multi_doc_all_hits: list[float] = []
    bucket_rows: dict[str, list[dict[str, Any]]] = {b: [] for b in REQUIRED_BUCKETS}
    per_query_details: list[dict[str, Any]] = []

    for q in golden_queries:
        resp = responses_by_id[q.id]
        retrieved_keys = [normalize_doc_key(item) for item in resp.items[:top_k]]
        abstained = is_abstained_response(resp)
        latency_ms = round(float(latencies_ms_by_id.get(q.id, 0.0)), 2)

        detail: dict[str, Any] = {
            "id": q.id,
            "bucket": q.bucket,
            "expected_doc_keys": list(q.expected_doc_keys),
            "retrieved_doc_keys": retrieved_keys,
            "abstained": abstained,
            "signal": resp.signal,
            "latency_ms": latency_ms,
        }
        if q.bucket == "negative_unanswerable":
            negative_responses.append(resp)
            detail["abstention_pass"] = abstained
        else:
            hit = compute_hit_at_k(retrieved_keys, q.expected_doc_keys, k=top_k)
            mrr = compute_mrr(retrieved_keys, q.expected_doc_keys)
            positive_hits.append(hit)
            positive_mrrs.append(mrr)
            detail["hit_at_5"] = hit
            detail["mrr"] = round(mrr, 4)
            if q.bucket == "multi_doc_cross":
                all_hit = compute_all_expected_hit_at_k(retrieved_keys, q.expected_doc_keys, k=top_k)
                multi_doc_all_hits.append(all_hit)
                detail["all_expected_hit_at_5"] = all_hit

        bucket_rows[q.bucket].append(detail)
        per_query_details.append(detail)

    hit_at_5 = (sum(positive_hits) / len(positive_hits)) if positive_hits else 0.0
    mrr_val = (sum(positive_mrrs) / len(positive_mrrs)) if positive_mrrs else 0.0
    neg_abs = compute_negative_abstention_rate(negative_responses)
    all_latencies = [float(latencies_ms_by_id.get(q.id, 0.0)) for q in golden_queries]
    avg_latency_ms = (sum(all_latencies) / len(all_latencies)) if all_latencies else 0.0

    by_bucket: dict[str, dict[str, Any]] = {}
    for bucket, rows in bucket_rows.items():
        if bucket == "negative_unanswerable":
            abstained_n = sum(1 for r in rows if r.get("abstention_pass"))
            by_bucket[bucket] = {
                "count": len(rows),
                "abstained_count": abstained_n,
                "negative_abstention": round(abstained_n / len(rows), 4) if rows else 0.0,
            }
        else:
            b_hit = sum(float(r.get("hit_at_5", 0.0)) for r in rows) / len(rows) if rows else 0.0
            b_mrr = sum(float(r.get("mrr", 0.0)) for r in rows) / len(rows) if rows else 0.0
            summary_entry: dict[str, Any] = {
                "count": len(rows),
                "hit_at_5": round(b_hit, 4),
                "mrr": round(b_mrr, 4),
            }
            if bucket == "multi_doc_cross":
                b_all = (
                    sum(float(r.get("all_expected_hit_at_5", 0.0)) for r in rows) / len(rows)
                    if rows
                    else 0.0
                )
                summary_entry["all_expected_hit_at_5"] = round(b_all, 4)
            by_bucket[bucket] = summary_entry

    return {
        "mode": mode,
        "positive_count": len(positive_hits),
        "negative_count": len(negative_responses),
        "hit_at_5": round(hit_at_5, 4),
        "mrr": round(mrr_val, 4),
        "negative_abstention": round(neg_abs, 4),
        "negative_abstained_count": sum(1 for r in negative_responses if is_abstained_response(r)),
        "multi_doc_all_hit_at_5": round(
            (sum(multi_doc_all_hits) / len(multi_doc_all_hits)) if multi_doc_all_hits else 0.0,
            4,
        ),
        "avg_latency_ms": round(avg_latency_ms, 2),
        "by_bucket": by_bucket,
        "queries": per_query_details,
    }


def evaluate_retrieval_gates(mode_summaries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    vec = mode_summaries["vector"]
    hyb = mode_summaries["hybrid_rerank"]
    hit_pass = float(hyb["hit_at_5"]) >= float(vec["hit_at_5"])
    mrr_pass = float(hyb["mrr"]) >= float(vec["mrr"])
    neg_pass = float(hyb["negative_abstention"]) >= NEGATIVE_ABSTENTION_MIN_RATE
    return {
        "hybrid_hit_ge_vector": hit_pass,
        "hybrid_mrr_ge_vector": mrr_pass,
        "negative_abstention_ge_80pct": neg_pass,
        "pass": hit_pass and mrr_pass and neg_pass,
    }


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
            # 윈도우 안에 `needed`건이 들어갈 수 있도록 가장 오래된 기록이 만료될 때까지 대기한다.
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
                candidate = (
                    meta.get(LITELLM_MODEL_METADATA_KEY)
                    or meta.get("model_name")
                    or meta.get("model")
                )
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


def _rewrite_host_url(url: str, *, docker_host: str, host_port: int | None = None) -> str:
    if Path("/.dockerenv").exists():
        return url
    parsed = urlparse(url)
    if parsed.hostname != docker_host:
        return url
    port = host_port if host_port is not None else parsed.port
    netloc = f"localhost:{port}" if port else "localhost"
    return urlunparse(parsed._replace(netloc=netloc))


def resolve_host_ops_dsn(settings: _BenchmarkEnvSettings, cli_override: str | None = None) -> str:
    if cli_override and cli_override.strip():
        return cli_override.strip()
    env_dsn = os.environ.get("OPS_DB_DSN", "").strip()
    if env_dsn:
        return env_dsn

    in_docker = Path("/.dockerenv").exists()
    pg_port_env = os.environ.get("POSTGRES_HOST_PORT", "").strip()
    pg_port = int(pg_port_env) if pg_port_env.isdigit() else settings.postgres_host_port

    raw = settings.ops_db_dsn.strip()
    if raw:
        parsed = urlparse(raw)
        should_rewrite_host = not in_docker and parsed.hostname == "postgres"
        should_override_local_port = (
            not in_docker
            and pg_port_env.isdigit()
            and parsed.hostname in ("postgres", "localhost", "127.0.0.1")
        )
        if should_rewrite_host or should_override_local_port:
            user = parsed.username or "ops_api_rw"
            password = parsed.password or settings.ops_api_rw_password
            target_host = "localhost" if parsed.hostname == "postgres" else (parsed.hostname or "localhost")
            db_path = parsed.path or f"/{settings.postgres_db}"
            return urlunparse(
                (parsed.scheme or "postgresql", f"{user}:{password}@{target_host}:{pg_port}", db_path, "", "", "")
            )
        return raw

    host = "postgres" if in_docker else "localhost"
    port = 5432 if in_docker else pg_port
    return f"postgresql://ops_api_rw:{settings.ops_api_rw_password}@{host}:{port}/{settings.postgres_db}"


def resolve_benchmark_urls(
    settings: _BenchmarkEnvSettings,
    *,
    retrieval_url_override: str | None = None,
    litellm_url_override: str | None = None,
    mcp_url_override: str | None = None,
) -> tuple[str, str, str]:
    retrieval_url = (retrieval_url_override or os.environ.get("RETRIEVAL_SERVICE_URL", "").strip() or settings.retrieval_service_url)
    retrieval_url = _rewrite_host_url(retrieval_url, docker_host="retrieval-service")

    litellm_env = os.environ.get("LITELLM_LLM_BASE_URL", "").strip()
    litellm_port_env = os.environ.get("LITELLM_HOST_PORT", "").strip()
    if litellm_url_override and litellm_url_override.strip():
        litellm_url = litellm_url_override.strip()
    elif litellm_env:
        litellm_url = litellm_env
    elif litellm_port_env.isdigit():
        litellm_url = f"http://localhost:{litellm_port_env}/v1"
    else:
        litellm_url = _rewrite_host_url(
            settings.litellm_llm_base_url,
            docker_host="litellm",
            host_port=settings.litellm_host_port,
        )

    mcp_url = (mcp_url_override or os.environ.get("MCP_SERVER_URL", "").strip() or settings.mcp_server_url)
    mcp_url = _rewrite_host_url(mcp_url, docker_host="mcp-server")
    return retrieval_url, litellm_url, mcp_url


async def run_retrieval_benchmark(
    *,
    retrieval_url: str,
    internal_api_token: str,
    golden_queries: Sequence[GoldenQuery],
    top_k: int = 5,
) -> dict[str, Any]:
    client = RetrievalClient(
        base_url=retrieval_url,
        internal_api_token=internal_api_token,
        connect_timeout_sec=3.0,
        read_timeout_sec=20.0,
    )
    try:
        mode_summaries: dict[str, dict[str, Any]] = {}
        for mode in SEARCH_MODES:
            responses_by_id: dict[str, SearchResponse] = {}
            latencies_ms_by_id: dict[str, float] = {}
            for q in golden_queries:
                t0 = time.perf_counter()
                resp = await client.search(q.query, top_k=top_k, mode=mode)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                responses_by_id[q.id] = resp
                latencies_ms_by_id[q.id] = elapsed_ms

            mode_summaries[mode] = summarize_retrieval_mode(
                mode,
                golden_queries,
                responses_by_id,
                latencies_ms_by_id,
                top_k=top_k,
            )

        gates = evaluate_retrieval_gates(mode_summaries)
        return {
            "golden_set_size": len(golden_queries),
            "top_k": top_k,
            "modes": mode_summaries,
            "gates": gates,
        }
    finally:
        await client.aclose()


async def _run_graph_single_turn(
    *,
    graph: Any,
    obs: ObservabilityManager,
    pricing_table: dict[str, ModelPricing],
    user_id: str,
    thread_id: str,
    message: str,
    routing_enabled: bool,
    compression_enabled: bool,
    max_iterations: int,
    span_name: str,
) -> dict[str, Any]:
    trace_id = obs.create_trace_id()
    turn_id = str(uuid.uuid4())
    collector = TokenUsageCollectorCallback(pricing_table=pricing_table)
    callbacks: list[Any] = [collector]
    lf_cb = obs.create_callback_handler()
    if lf_cb is not None:
        callbacks.append(lf_cb)

    run_config: dict[str, Any] = {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": 25,
        "callbacks": callbacks,
        "metadata": {
            "user_id": user_id,
            "thread_id": thread_id,
            "trace_id": trace_id,
        },
    }
    context = AgentContext(
        user_id=user_id,
        thread_id=thread_id,
        turn_id=turn_id,
        trace_id=trace_id,
        routing_enabled=routing_enabled,
        compression_enabled=compression_enabled,
        max_iterations=max_iterations,
    )

    started = time.perf_counter()
    with obs.trace_span(
        trace_id=trace_id,
        name=span_name,
        user_id=user_id,
        session_id=thread_id,
        metadata={
            "benchmark": True,
            "routing_enabled": routing_enabled,
            "compression_enabled": compression_enabled,
        },
    ):
        final_state = await graph.ainvoke(
            {"messages": [HumanMessage(content=message)]},
            config=run_config,
            context=context,
        )
    latency_ms = (time.perf_counter() - started) * 1000.0

    messages = final_state.get("messages") or []
    assistant_text = ""
    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            assistant_text = extract_streamable_text(msg)
            break

    return {
        "turn_id": turn_id,
        "trace_id": trace_id,
        "route": str(final_state.get("route") or "ops_query"),
        "stop_reason": str(final_state.get("stop_reason") or "completed"),
        "iterations": int(final_state.get("iteration_count") or 0),
        "sources": list(final_state.get("sources") or []),
        "assistant_text": assistant_text,
        "latency_ms": round(latency_ms, 2),
        "llm_calls": len(collector.calls),
        "models_used": sorted({c.model_name for c in collector.calls}),
        "input_tokens": collector.total_input_tokens,
        "output_tokens": collector.total_output_tokens,
        "total_tokens": collector.total_tokens,
        "estimated_cost_usd": collector.total_cost_usd,
    }


def _dominant_resolved_model(summary: dict[str, Any]) -> str | None:
    counts: Counter[str] = Counter()
    for run in summary.get("runs") or []:
        for model in run.get("models_used") or []:
            cleaned = str(model).strip()
            if cleaned:
                counts[cleaned] += 1
    if counts:
        return counts.most_common(1)[0][0]
    models = [str(m).strip() for m in (summary.get("models_used") or []) if str(m).strip()]
    return models[0] if models else None


def evaluate_routing_gates(
    on_summary: dict[str, Any],
    off_summary: dict[str, Any],
    *,
    strict_latency_gate: bool = False,
) -> dict[str, Any]:
    """2단계 의도 라우팅 게이트를 평가한다.

    - `all_simple_routed`, `total_tokens_on_lt_off`, `token_cost_on_lt_off`는 항상 필수 기준이다.
    - `ops-fast`와 `ops-main`이 서로 다른 실제 모델로 해석되거나 `--strict-latency-gate`가 켜진 경우,
      또는 모델 귀속 정보가 누락(`unknown`)된 경우에는 `avg_latency_on_lt_off`도 필수로 검증한다.
    - 두 별칭이 의도적으로 같은 실제 모델을 가리키면 `avg_latency_on_lt_off=False`를 통과로 위장하지 않고
      `informational_same_model` 모드로 기록한다.
    """
    on_models = {str(m).strip() for m in (on_summary.get("models_used") or []) if str(m).strip()}
    off_models = {str(m).strip() for m in (off_summary.get("models_used") or []) if str(m).strip()}

    if not on_models or not off_models or "unknown" in on_models or "unknown" in off_models:
        same_underlying_model = False
    elif on_models == off_models:
        same_underlying_model = True
    else:
        dom_on = _dominant_resolved_model(on_summary)
        dom_off = _dominant_resolved_model(off_summary)
        same_underlying_model = bool(dom_on and dom_on == dom_off and dom_on != "unknown")

    queries_count = int(on_summary.get("queries_count") or 0)
    simple_routed_count = int(on_summary.get("simple_routed_count") or 0)
    all_simple_routed = queries_count > 0 and simple_routed_count == queries_count
    latency_pass = float(on_summary["avg_latency_ms"]) < float(off_summary["avg_latency_ms"])
    cost_pass = float(on_summary["estimated_cost_usd"]) < float(off_summary["estimated_cost_usd"])
    tokens_pass = int(on_summary["total_tokens"]) < int(off_summary["total_tokens"])

    latency_gate_mode: Literal["required", "informational_same_model"] = (
        "required" if (strict_latency_gate or not same_underlying_model) else "informational_same_model"
    )
    latency_gate_satisfied = latency_pass if latency_gate_mode == "required" else True

    return {
        "same_underlying_model": same_underlying_model,
        "latency_gate_mode": latency_gate_mode,
        "all_simple_routed": all_simple_routed,
        "avg_latency_on_lt_off": latency_pass,
        "total_tokens_on_lt_off": tokens_pass,
        "token_cost_on_lt_off": cost_pass,
        "pass": all_simple_routed and tokens_pass and cost_pass and latency_gate_satisfied,
    }


async def run_routing_benchmark(
    *,
    ops_settings: OpsSettings,
    obs: ObservabilityManager,
    pricing_table: dict[str, ModelPricing],
    queries: Sequence[str] = SIMPLE_ROUTING_QUERIES,
    pacer: SlidingWindowRpmPacer | None = None,
    strict_latency_gate: bool = False,
) -> dict[str, Any]:
    router = ModelRouter(ops_settings)
    retrieval_client = RetrievalClient(
        base_url=ops_settings.retrieval_service_url,
        internal_api_token=ops_settings.internal_api_token,
    )
    mcp_client = McpClient(
        server_url=ops_settings.mcp_server_url,
        api_token=ops_settings.mcp_api_token,
        enabled=ops_settings.mcp_enabled,
    )
    try:
        if mcp_client.enabled:
            await mcp_client.load_tools()
        graph = build_ops_graph(
            router,
            retrieval_client=retrieval_client,
            mcp_client=mcp_client,
        )

        # 첫 변형 측정이 콜드 TCP 연결 지연에 왜곡되지 않도록 가벼운 호출로 TLS·커넥션 풀을 예열한다.
        if pacer is not None:
            await pacer.wait_before_turn(needed_calls=1)
        with suppress(Exception):
            await router.get_fast_model().ainvoke([HumanMessage(content="OK")])
            if pacer is not None:
                pacer.record_calls(1)

        on_runs: list[dict[str, Any]] = []
        off_runs: list[dict[str, Any]] = []

        # 시간대별 API 지터 편향을 줄이기 위해 질의마다 ON·OFF를 번갈아 실행한다.
        for idx, query in enumerate(queries, start=1):
            run_tag = uuid.uuid4().hex[:8]
            if pacer is not None:
                await pacer.wait_before_turn(needed_calls=2)
            off_res = await _run_graph_single_turn(
                graph=graph,
                obs=obs,
                pricing_table=pricing_table,
                user_id=ops_settings.default_user_id,
                thread_id=f"eval-route-off-{idx}-{run_tag}",
                message=query,
                routing_enabled=False,
                compression_enabled=False,
                max_iterations=ops_settings.max_iterations,
                span_name="eval_routing_off",
            )
            if pacer is not None:
                pacer.record_calls(max(1, int(off_res["llm_calls"])))
            off_runs.append({"query": query, **off_res})

            if pacer is not None:
                await pacer.wait_before_turn(needed_calls=2)
            on_res = await _run_graph_single_turn(
                graph=graph,
                obs=obs,
                pricing_table=pricing_table,
                user_id=ops_settings.default_user_id,
                thread_id=f"eval-route-on-{idx}-{run_tag}",
                message=query,
                routing_enabled=True,
                compression_enabled=False,
                max_iterations=ops_settings.max_iterations,
                span_name="eval_routing_on",
            )
            if pacer is not None:
                pacer.record_calls(max(1, int(on_res["llm_calls"])))
            on_runs.append({"query": query, **on_res})

        def _summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
            n = max(1, len(runs))
            avg_latency = sum(r["latency_ms"] for r in runs) / n
            total_in = sum(r["input_tokens"] for r in runs)
            total_out = sum(r["output_tokens"] for r in runs)
            total_tok = sum(r["total_tokens"] for r in runs)
            total_cost = round(sum(r["estimated_cost_usd"] for r in runs), 8)
            simple_count = sum(1 for r in runs if r["route"] == "simple")
            return {
                "queries_count": len(runs),
                "simple_routed_count": simple_count,
                "avg_latency_ms": round(avg_latency, 2),
                "total_input_tokens": total_in,
                "total_output_tokens": total_out,
                "total_tokens": total_tok,
                "estimated_cost_usd": total_cost,
                "models_used": sorted({m for r in runs for m in r["models_used"]}),
                "runs": runs,
            }

        on_summary = _summarize(on_runs)
        off_summary = _summarize(off_runs)

        gates = evaluate_routing_gates(
            on_summary,
            off_summary,
            strict_latency_gate=strict_latency_gate,
        )
        same_underlying_model = bool(gates["same_underlying_model"])
        latency_reduction_pct = (
            round((1.0 - on_summary["avg_latency_ms"] / off_summary["avg_latency_ms"]) * 100.0, 2)
            if off_summary["avg_latency_ms"] > 0
            else 0.0
        )
        cost_reduction_pct = (
            round((1.0 - on_summary["estimated_cost_usd"] / off_summary["estimated_cost_usd"]) * 100.0, 2)
            if off_summary["estimated_cost_usd"] > 0
            else 0.0
        )

        return {
            "routing_on": on_summary,
            "routing_off": off_summary,
            "same_underlying_model": same_underlying_model,
            "latency_gate_mode": gates["latency_gate_mode"],
            "latency_reduction_pct": latency_reduction_pct,
            "cost_reduction_pct": cost_reduction_pct,
            "gates": gates,
        }
    finally:
        await mcp_client.aclose()
        await retrieval_client.aclose()
        await router.aclose()


async def query_checkpoint_blob_bytes(dsn: str, thread_id: str) -> tuple[int, int]:
    """PostgreSQL `ops.checkpoint_blobs`에서 스레드의 `(stored_bytes, raw_bytes)`를 조회한다."""
    async with (
        await psycopg.AsyncConnection.connect(dsn, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT COALESCE(SUM(pg_column_size(blob)), 0) AS stored_bytes,
                   COALESCE(SUM(octet_length(blob)), 0) AS raw_bytes
            FROM ops.checkpoint_blobs
            WHERE thread_id = %(thread_id)s
            """,
            {"thread_id": thread_id},
        )
        row = await cur.fetchone()
    if row is None:
        return 0, 0
    return int(row[0]), int(row[1])


async def query_audit_log_counts(dsn: str, thread_id: str) -> dict[str, int]:
    async with (
        await psycopg.AsyncConnection.connect(dsn, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT role, COUNT(*)
            FROM ops.chat_audit_logs
            WHERE thread_id = %(thread_id)s
            GROUP BY role
            """,
            {"thread_id": thread_id},
        )
        rows = await cur.fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


async def _cleanup_eval_threads(dsn: str, thread_ids: Sequence[str]) -> None:
    async with (
        await psycopg.AsyncConnection.connect(dsn, autocommit=True, prepare_threshold=None) as conn,
        conn.cursor() as cur,
    ):
        for tid in thread_ids:
            await cur.execute("DELETE FROM ops.checkpoint_writes WHERE thread_id = %s", (tid,))
            await cur.execute("DELETE FROM ops.checkpoint_blobs WHERE thread_id = %s", (tid,))
            await cur.execute("DELETE FROM ops.checkpoints WHERE thread_id = %s", (tid,))
            await cur.execute("DELETE FROM ops.chat_audit_logs WHERE thread_id = %s", (tid,))


async def run_compression_benchmark(
    *,
    ops_settings: OpsSettings,
    obs: ObservabilityManager,
    pricing_table: dict[str, ModelPricing],
    turns: Sequence[str] = COMPRESSION_10_TURN_QUERIES,
    turn_delay_sec: float = 1.5,
    pacer: SlidingWindowRpmPacer | None = None,
    cleanup: bool = False,
) -> dict[str, Any]:
    run_id = uuid.uuid4().hex[:8]
    thread_on = f"eval-compress-on-{run_id}"
    thread_off = f"eval-compress-off-{run_id}"

    ops_engine = create_async_pg_engine(ops_settings.ops_db_dsn, pool_size=2, max_overflow=2)
    ops_session_factory = create_session_factory(ops_engine)
    lg_pool = create_langgraph_pool(ops_settings.ops_db_dsn, min_size=1, max_size=4)
    router = ModelRouter(ops_settings)
    retrieval_client = RetrievalClient(
        base_url=ops_settings.retrieval_service_url,
        internal_api_token=ops_settings.internal_api_token,
    )

    store: AsyncPostgresStore | None = None
    try:
        await probe_engine_startup(ops_engine, timeout_sec=5.0)
        await lg_pool.open(wait=True)
        store = AsyncPostgresStore(lg_pool)
        saver = AsyncPostgresSaver(lg_pool)
        graph = build_ops_graph(
            router,
            retrieval_client=retrieval_client,
            checkpointer=saver,
            store=store,
        )

        async def _execute_10_turns(*, thread_id: str, compression_enabled: bool) -> dict[str, Any]:
            turn_logs: list[dict[str, Any]] = []
            for turn_no, query in enumerate(turns, start=1):
                if turn_no > 1 and turn_delay_sec > 0:
                    await asyncio.sleep(turn_delay_sec)
                if pacer is not None:
                    await pacer.wait_before_turn(needed_calls=4)
                turn_res = await _run_graph_single_turn(
                    graph=graph,
                    obs=obs,
                    pricing_table=pricing_table,
                    user_id=ops_settings.default_user_id,
                    thread_id=thread_id,
                    message=query,
                    routing_enabled=True,
                    compression_enabled=compression_enabled,
                    max_iterations=ops_settings.max_iterations,
                    span_name=f"eval_compress_{'on' if compression_enabled else 'off'}_t{turn_no}",
                )
                if pacer is not None:
                    pacer.record_calls(max(1, int(turn_res["llm_calls"])))
                # chat.py의 동기 감사 로그 저장과 동일하게 10턴 동안 user·assistant 총 20행을 기록한다.
                async with ops_session_factory() as session:
                    await insert_chat_audit_log(
                        session,
                        thread_id=thread_id,
                        turn_id=turn_res["turn_id"],
                        user_id=ops_settings.default_user_id,
                        role="user",
                        content=query,
                        route=None,
                        trace_id=turn_res["trace_id"],
                        sources_json=[],
                        latency_ms=None,
                    )
                async with ops_session_factory() as session:
                    await insert_chat_audit_log(
                        session,
                        thread_id=thread_id,
                        turn_id=turn_res["turn_id"],
                        user_id=ops_settings.default_user_id,
                        role="assistant",
                        content=turn_res["assistant_text"],
                        route=turn_res["route"],
                        trace_id=turn_res["trace_id"],
                        sources_json=turn_res["sources"],
                        latency_ms=int(turn_res["latency_ms"]),
                    )
                turn_logs.append(
                    {
                        "turn": turn_no,
                        "route": turn_res["route"],
                        "input_tokens": turn_res["input_tokens"],
                        "output_tokens": turn_res["output_tokens"],
                        "total_tokens": turn_res["total_tokens"],
                        "latency_ms": turn_res["latency_ms"],
                        "estimated_cost_usd": turn_res["estimated_cost_usd"],
                    }
                )

            snap = await graph.aget_state({"configurable": {"thread_id": thread_id}})
            vals = snap.values or {}
            stored_bytes, raw_bytes = await query_checkpoint_blob_bytes(ops_settings.ops_db_dsn, thread_id)
            audit_counts = await query_audit_log_counts(ops_settings.ops_db_dsn, thread_id)
            final_messages = vals.get("messages") or []
            final_turn_messages = vals.get("turn_messages") or []
            running_summary = str(vals.get("running_summary") or "")

            return {
                "thread_id": thread_id,
                "turns_count": len(turn_logs),
                "stored_bytes": stored_bytes,
                "raw_bytes": raw_bytes,
                "cumulative_input_tokens": sum(t["input_tokens"] for t in turn_logs),
                "cumulative_output_tokens": sum(t["output_tokens"] for t in turn_logs),
                "cumulative_total_tokens": sum(t["total_tokens"] for t in turn_logs),
                "estimated_cost_usd": round(sum(t["estimated_cost_usd"] for t in turn_logs), 8),
                "final_message_count": len(final_messages),
                "final_turn_messages_count": len(final_turn_messages),
                "running_summary_chars": len(running_summary),
                "audit_log_counts": audit_counts,
                "audit_log_total_rows": sum(audit_counts.values()),
                "turns": turn_logs,
            }

        on_summary = await _execute_10_turns(thread_id=thread_on, compression_enabled=True)
        if turn_delay_sec > 0:
            await asyncio.sleep(turn_delay_sec)
        off_summary = await _execute_10_turns(thread_id=thread_off, compression_enabled=False)

        expected_audit_rows = len(turns) * 2
        stored_pass = on_summary["stored_bytes"] < off_summary["stored_bytes"]
        raw_pass = on_summary["raw_bytes"] < off_summary["raw_bytes"]
        input_tokens_pass = on_summary["cumulative_input_tokens"] < off_summary["cumulative_input_tokens"]
        msg_cap_pass = on_summary["final_message_count"] <= PRUNE_TRIGGER_MESSAGES
        turn_empty_pass = (
            on_summary["final_turn_messages_count"] == 0
            and off_summary["final_turn_messages_count"] == 0
        )
        audit_preserved_pass = (
            on_summary["audit_log_total_rows"] == expected_audit_rows
            and on_summary["audit_log_counts"].get("user", 0) == len(turns)
            and on_summary["audit_log_counts"].get("assistant", 0) == len(turns)
            and off_summary["audit_log_total_rows"] == expected_audit_rows
            and off_summary["audit_log_counts"].get("user", 0) == len(turns)
            and off_summary["audit_log_counts"].get("assistant", 0) == len(turns)
        )

        stored_reduction_pct = (
            round((1.0 - on_summary["stored_bytes"] / off_summary["stored_bytes"]) * 100.0, 2)
            if off_summary["stored_bytes"] > 0
            else 0.0
        )
        raw_reduction_pct = (
            round((1.0 - on_summary["raw_bytes"] / off_summary["raw_bytes"]) * 100.0, 2)
            if off_summary["raw_bytes"] > 0
            else 0.0
        )
        input_token_reduction_pct = (
            round(
                (1.0 - on_summary["cumulative_input_tokens"] / off_summary["cumulative_input_tokens"]) * 100.0,
                2,
            )
            if off_summary["cumulative_input_tokens"] > 0
            else 0.0
        )

        return {
            "compression_on": on_summary,
            "compression_off": off_summary,
            "stored_bytes_reduction_pct": stored_reduction_pct,
            "raw_bytes_reduction_pct": raw_reduction_pct,
            "input_tokens_reduction_pct": input_token_reduction_pct,
            "gates": {
                "stored_bytes_on_lt_off": stored_pass,
                "raw_bytes_on_lt_off": raw_pass,
                "cumulative_input_tokens_on_lt_off": input_tokens_pass,
                "final_messages_le_6": msg_cap_pass,
                "final_turn_messages_empty": turn_empty_pass,
                "audit_logs_20_rows_preserved": audit_preserved_pass,
                "pass": (
                    stored_pass
                    and raw_pass
                    and input_tokens_pass
                    and msg_cap_pass
                    and turn_empty_pass
                    and audit_preserved_pass
                ),
            },
        }
    finally:
        if cleanup:
            with suppress(Exception):
                await _cleanup_eval_threads(ops_settings.ops_db_dsn, [thread_on, thread_off])
        store_task = getattr(store, "_task", None)
        if isinstance(store_task, asyncio.Task) and not store_task.done():
            store_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await store_task
        await retrieval_client.aclose()
        await router.aclose()
        await lg_pool.close()
        await ops_engine.dispose()


def format_report_text(report: dict[str, Any]) -> str:
    """3개 축 벤치마크 리포트를 표와 Pass/Fail 요약 텍스트로 포맷한다."""
    lines: list[str] = []
    lines.append("=" * 84)
    lines.append(f"ai-agent-ops-flow {APP_VERSION_SHORT} Quantitative Benchmark Report")
    lines.append("=" * 84)

    if "retrieval" in report:
        ret = report["retrieval"]
        lines.append("\n[1] Hybrid RAG 3-Mode Retrieval Comparison (20-Query 5-Bucket Golden Set)")
        lines.append("-" * 84)
        lines.append(
            f"{'Mode':<16} {'Hit@5':>8} {'MRR':>8} {'Neg.Abst':>10} {'MultiDocAll':>12} {'AvgLat(ms)':>12}"
        )
        lines.append("-" * 84)
        for mode in SEARCH_MODES:
            m = ret["modes"][mode]
            lines.append(
                f"{mode:<16} {m['hit_at_5']:>8.4f} {m['mrr']:>8.4f} "
                f"{m['negative_abstention'] * 100:>9.1f}% {m['multi_doc_all_hit_at_5']:>12.4f} "
                f"{m['avg_latency_ms']:>12.1f}"
            )
        lines.append("\n  Per-Bucket Breakdown (hybrid_rerank vs vector vs lexical):")
        for bucket in REQUIRED_BUCKETS:
            h_b = ret["modes"]["hybrid_rerank"]["by_bucket"][bucket]
            v_b = ret["modes"]["vector"]["by_bucket"][bucket]
            l_b = ret["modes"]["lexical"]["by_bucket"][bucket]
            if bucket == "negative_unanswerable":
                lines.append(
                    f"    - {bucket:<22} | hybrid={h_b['negative_abstention'] * 100:5.1f}% "
                    f"| vector={v_b['negative_abstention'] * 100:5.1f}% "
                    f"| lexical={l_b['negative_abstention'] * 100:5.1f}%"
                )
            else:
                lines.append(
                    f"    - {bucket:<22} | hybrid Hit@5={h_b['hit_at_5']:.2f} MRR={h_b['mrr']:.3f} "
                    f"| vector Hit@5={v_b['hit_at_5']:.2f} MRR={v_b['mrr']:.3f} "
                    f"| lexical Hit@5={l_b['hit_at_5']:.2f} MRR={l_b['mrr']:.3f}"
                )
        g = ret["gates"]
        lines.append(
            f"  Gate => {'PASS' if g['pass'] else 'FAIL'} "
            f"(Hit@5>={g['hybrid_hit_ge_vector']}, MRR>={g['hybrid_mrr_ge_vector']}, "
            f"NegAbst>=80%:{g['negative_abstention_ge_80pct']})"
        )

    if "routing" in report:
        rt = report["routing"]
        on_s = rt["routing_on"]
        off_s = rt["routing_off"]
        lines.append("\n[2] 2-Tier Intent Routing ON vs OFF (Simple Queries)")
        lines.append("-" * 84)
        lines.append(
            f"{'Variant':<16} {'AvgLat(ms)':>12} {'InTokens':>10} {'OutTokens':>10} {'TotalTok':>10} {'EstCost($)':>12}"
        )
        lines.append("-" * 84)
        lines.append(
            f"{'routing=ON':<16} {on_s['avg_latency_ms']:>12.1f} {on_s['total_input_tokens']:>10d} "
            f"{on_s['total_output_tokens']:>10d} {on_s['total_tokens']:>10d} {on_s['estimated_cost_usd']:>12.6f}"
        )
        lines.append(
            f"{'routing=OFF':<16} {off_s['avg_latency_ms']:>12.1f} {off_s['total_input_tokens']:>10d} "
            f"{off_s['total_output_tokens']:>10d} {off_s['total_tokens']:>10d} {off_s['estimated_cost_usd']:>12.6f}"
        )
        lines.append(
            f"  Savings => Latency: {rt['latency_reduction_pct']:+.2f}%, Cost: {rt['cost_reduction_pct']:+.2f}%"
        )
        g = rt["gates"]
        latency_mode = str(g.get("latency_gate_mode") or rt.get("latency_gate_mode") or "required")
        if latency_mode == "informational_same_model":
            models_str = ", ".join(on_s.get("models_used") or [])
            lines.append(
                f"  Note => ops-fast and ops-main share the same primary model ({models_str}); "
                "latency is recorded as informational_same_model while routing accuracy, tokens, and cost remain gated."
            )
            latency_label = f"Latency ON<OFF:{g['avg_latency_on_lt_off']} [INFO/SKIP:same_model]"
        else:
            latency_label = f"Latency ON<OFF:{g['avg_latency_on_lt_off']}"
        lines.append(
            f"  Gate => {'PASS' if g['pass'] else 'FAIL'} "
            f"(SimpleRouted:{g.get('all_simple_routed', True)}, {latency_label}, "
            f"Tokens ON<OFF:{g['total_tokens_on_lt_off']}, Cost ON<OFF:{g['token_cost_on_lt_off']})"
        )

    if "compression" in report:
        cp = report["compression"]
        on_c = cp["compression_on"]
        off_c = cp["compression_off"]
        lines.append("\n[3] 10-Turn State Compression ON vs OFF (PostgreSQL ops.checkpoint_blobs)")
        lines.append("-" * 84)
        lines.append(
            f"{'Variant':<16} {'Stored(B)':>11} {'Raw(B)':>11} {'InTokens':>10} {'Msgs':>6} {'TurnMsg':>8} {'AuditRows':>10}"
        )
        lines.append("-" * 84)
        lines.append(
            f"{'compress=ON':<16} {on_c['stored_bytes']:>11d} {on_c['raw_bytes']:>11d} "
            f"{on_c['cumulative_input_tokens']:>10d} {on_c['final_message_count']:>6d} "
            f"{on_c['final_turn_messages_count']:>8d} {on_c['audit_log_total_rows']:>10d}"
        )
        lines.append(
            f"{'compress=OFF':<16} {off_c['stored_bytes']:>11d} {off_c['raw_bytes']:>11d} "
            f"{off_c['cumulative_input_tokens']:>10d} {off_c['final_message_count']:>6d} "
            f"{off_c['final_turn_messages_count']:>8d} {off_c['audit_log_total_rows']:>10d}"
        )
        lines.append(
            f"  Savings => stored_bytes: {cp['stored_bytes_reduction_pct']:+.2f}%, "
            f"raw_bytes: {cp['raw_bytes_reduction_pct']:+.2f}%, "
            f"cum_input_tokens: {cp['input_tokens_reduction_pct']:+.2f}%"
        )
        g = cp["gates"]
        lines.append(
            f"  Gate => {'PASS' if g['pass'] else 'FAIL'} "
            f"(stored<:{g['stored_bytes_on_lt_off']}, raw<:{g['raw_bytes_on_lt_off']}, "
            f"in_tok<:{g['cumulative_input_tokens_on_lt_off']}, msgs<=6:{g['final_messages_le_6']}, "
            f"turn_empty:{g['final_turn_messages_empty']}, audit20:{g['audit_logs_20_rows_preserved']})"
        )

    lines.append("\n" + "=" * 84)
    lines.append(f"OVERALL BENCHMARK GATE: {'PASS' if report['overall_pass'] else 'FAIL'}")
    lines.append("=" * 84)
    return "\n".join(lines)


async def run_all_benchmarks(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    env_settings = _BenchmarkEnvSettings()
    retrieval_url, litellm_url, mcp_url = resolve_benchmark_urls(
        env_settings,
        retrieval_url_override=args.retrieval_url,
        litellm_url_override=args.litellm_url,
        mcp_url_override=args.mcp_url,
    )
    ops_dsn = resolve_host_ops_dsn(env_settings, args.ops_dsn)
    pricing_table = load_pricing_table()

    ops_settings = OpsSettings(
        app_env="local",
        ops_db_dsn=ops_dsn,
        litellm_llm_base_url=litellm_url,
        litellm_master_key=env_settings.litellm_master_key,
        llm_fast_alias=env_settings.llm_fast_alias,
        llm_main_alias=env_settings.llm_main_alias,
        retrieval_service_url=retrieval_url,
        internal_api_token=env_settings.internal_api_token,
        mcp_enabled=env_settings.mcp_enabled,
        mcp_server_url=mcp_url,
        mcp_api_token=env_settings.mcp_api_token,
        default_user_id=env_settings.default_user_id,
        max_iterations=env_settings.max_iterations,
        langfuse_public_key=env_settings.langfuse_public_key,
        langfuse_secret_key=env_settings.langfuse_secret_key,
        langfuse_base_url=env_settings.langfuse_base_url,
    )
    obs = ObservabilityManager(ops_settings)
    pacer = SlidingWindowRpmPacer(rpm_limit=args.rpm_limit)

    sections = set(args.sections or ["retrieval", "routing", "compression"])
    report: dict[str, Any] = {
        "config": {
            "retrieval_url": retrieval_url,
            "litellm_url": litellm_url,
            "mcp_url": mcp_url,
            "golden_set": str(args.golden_set),
            "langfuse_enabled": obs.enabled,
            "rpm_limit": args.rpm_limit,
            "sections": sorted(sections),
        }
    }

    gate_results: list[bool] = []
    try:
        if "retrieval" in sections:
            golden_queries = load_golden_set(Path(args.golden_set))
            ret_res = await run_retrieval_benchmark(
                retrieval_url=retrieval_url,
                internal_api_token=env_settings.internal_api_token,
                golden_queries=golden_queries,
                top_k=args.top_k,
            )
            report["retrieval"] = ret_res
            gate_results.append(bool(ret_res["gates"]["pass"]))

        if "routing" in sections:
            rt_res = await run_routing_benchmark(
                ops_settings=ops_settings,
                obs=obs,
                pricing_table=pricing_table,
                pacer=pacer,
                strict_latency_gate=args.strict_latency_gate,
            )
            report["routing"] = rt_res
            gate_results.append(bool(rt_res["gates"]["pass"]))

        if "compression" in sections:
            cp_res = await run_compression_benchmark(
                ops_settings=ops_settings,
                obs=obs,
                pricing_table=pricing_table,
                turn_delay_sec=args.turn_delay_sec,
                pacer=pacer,
                cleanup=args.cleanup,
            )
            report["compression"] = cp_res
            gate_results.append(bool(cp_res["gates"]["pass"]))
    finally:
        obs.flush()

    overall_pass = bool(gate_results) and all(gate_results)
    report["overall_pass"] = overall_pass
    return (0 if overall_pass else 1), report


def main() -> None:
    parser = argparse.ArgumentParser(
        description=f"Run the 3-pillar quantitative benchmarks for ai-agent-ops-flow {APP_VERSION_SHORT}."
    )
    parser.add_argument(
        "--golden-set",
        default=str(DEFAULT_GOLDEN_SET_PATH),
        help="Path to 5-bucket 20-query eval_golden_set.json.",
    )
    parser.add_argument("--top-k", type=int, default=5, help="Top-K retrieval depth (default: 5).")
    parser.add_argument("--retrieval-url", default=None, help="Override RETRIEVAL_SERVICE_URL.")
    parser.add_argument("--litellm-url", default=None, help="Override LITELLM_LLM_BASE_URL.")
    parser.add_argument("--mcp-url", default=None, help="Override MCP_SERVER_URL.")
    parser.add_argument("--ops-dsn", default=None, help="Override OPS_DB_DSN.")
    parser.add_argument(
        "--sections",
        nargs="+",
        choices=["retrieval", "routing", "compression"],
        default=None,
        help="Subset of benchmarks to execute (default: all three).",
    )
    parser.add_argument(
        "--output-json",
        default=None,
        help="Optional path to save the full JSON benchmark report.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full JSON report to stdout instead of formatted summary tables.",
    )
    parser.add_argument(
        "--turn-delay-sec",
        type=float,
        default=1.5,
        help="Inter-turn pacing delay (seconds) during the 10-turn compression benchmark (default: 1.5).",
    )
    parser.add_argument(
        "--rpm-limit",
        type=int,
        default=14,
        help="Sliding-window LLM calls/min cap applied between turns to avoid Gemini Free-Tier 15 RPM 429s (0 disables; default: 14).",
    )
    parser.add_argument(
        "--strict-latency-gate",
        action="store_true",
        help="Require avg_latency_on < avg_latency_off even when ops-fast and ops-main resolve to the same model.",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Delete temporary benchmark thread rows from ops.checkpoint_* and ops.chat_audit_logs after measuring.",
    )
    args = parser.parse_args()

    exit_code, report = asyncio.run(run_all_benchmarks(args))

    if args.output_json:
        out_path = Path(args.output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report_text(report))
        if args.output_json:
            print(f"Saved JSON report to: {args.output_json}")

    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()

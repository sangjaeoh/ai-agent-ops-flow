from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from scripts._common import (
    ROOT_DIR,
    ensure_root_on_sys_path,
    resolve_postgres_dsn,
    rewrite_docker_host_url,
)

ensure_root_on_sys_path()

from app.ops.observability import normalize_model_name  # noqa: E402
from app.shared.enums import SearchMode  # noqa: E402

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
    ops_api_rw_password: str = "ops_rw_pass"  # noqa: S105  # local dev eval fallback
    postgres_db: str = "ops_flow"
    postgres_host_port: int = 5432

    litellm_llm_base_url: str = "http://litellm:4000/v1"
    litellm_master_key: str = "dev-litellm-master-key"
    litellm_host_port: int = 4000
    llm_fast_alias: str = "ops-fast"
    llm_main_alias: str = "ops-main"

    retrieval_service_url: str = "http://retrieval-service:8002"
    internal_api_token: str = "dev-internal-token"  # noqa: S105  # local dev eval fallback

    mcp_enabled: bool = True
    mcp_server_url: str = "http://mcp-server:8001/mcp"
    mcp_api_token: str = "dev-mcp-secret"  # noqa: S105  # local dev eval fallback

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
        raw_in = entry.get("input_per_1m_usd")
        if raw_in is None:
            raw_in = entry.get("input")
        raw_out = entry.get("output_per_1m_usd")
        if raw_out is None:
            raw_out = entry.get("output")
        inp = float(DEFAULT_FALLBACK_PRICING.input_per_1m_usd if raw_in is None else raw_in)
        out = float(DEFAULT_FALLBACK_PRICING.output_per_1m_usd if raw_out is None else raw_out)
        normalized = normalize_model_name(str(model_name)) or str(model_name).strip()
        table[normalized] = ModelPricing(input_per_1m_usd=inp, output_per_1m_usd=out)
    return table


def load_golden_set(path: Path = DEFAULT_GOLDEN_SET_PATH) -> list[GoldenQuery]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Golden set must be a JSON array: {path}")
    queries = [GoldenQuery.model_validate(entry) for entry in raw]
    ids = [q.id for q in queries]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate query IDs found in eval_golden_set.json")
    return queries


def resolve_host_ops_dsn(settings: _BenchmarkEnvSettings, cli_override: str | None = None) -> str:
    return resolve_postgres_dsn(
        cli_dsn=cli_override,
        configured_dsn=settings.ops_db_dsn,
        default_password=settings.ops_api_rw_password,
        default_db=settings.postgres_db,
        default_host_port=settings.postgres_host_port,
    )


def resolve_benchmark_urls(
    settings: _BenchmarkEnvSettings,
    *,
    retrieval_url_override: str | None = None,
    litellm_url_override: str | None = None,
    mcp_url_override: str | None = None,
) -> tuple[str, str, str]:
    retrieval_url = (
        retrieval_url_override or os.environ.get("RETRIEVAL_SERVICE_URL", "").strip() or settings.retrieval_service_url
    )
    retrieval_url = rewrite_docker_host_url(retrieval_url, docker_host="retrieval-service")

    litellm_env = os.environ.get("LITELLM_LLM_BASE_URL", "").strip()
    litellm_port_env = os.environ.get("LITELLM_HOST_PORT", "").strip()
    if litellm_url_override and litellm_url_override.strip():
        litellm_url = litellm_url_override.strip()
    elif litellm_env:
        litellm_url = litellm_env
    elif litellm_port_env.isdigit():
        litellm_url = f"http://localhost:{litellm_port_env}/v1"
    else:
        litellm_url = rewrite_docker_host_url(
            settings.litellm_llm_base_url,
            docker_host="litellm",
            host_port=settings.litellm_host_port,
        )

    mcp_url = mcp_url_override or os.environ.get("MCP_SERVER_URL", "").strip() or settings.mcp_server_url
    mcp_url = rewrite_docker_host_url(mcp_url, docker_host="mcp-server")
    return retrieval_url, litellm_url, mcp_url

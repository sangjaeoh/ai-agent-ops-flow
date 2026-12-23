from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from scripts._common import (
    ROOT_DIR,
    ensure_root_on_sys_path,
    rewrite_docker_host_url,
)

ensure_root_on_sys_path()

from app.shared.contracts.enums import SearchMode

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
HYBRID_HIT_AT_5_MIN_RATE = 0.80
HYBRID_MRR_MIN_RATE = 0.70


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

    retrieval_service_url: str = "http://retrieval-service:8002"
    retrieval_host_port: int = 8002
    internal_api_token: str = "dev-internal-token"  # noqa: S105  # local dev eval fallback


def load_golden_set(path: Path = DEFAULT_GOLDEN_SET_PATH) -> list[GoldenQuery]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Golden set must be a JSON array: {path}")
    queries = [GoldenQuery.model_validate(entry) for entry in raw]
    ids = [q.id for q in queries]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate query IDs found in eval_golden_set.json")
    return queries


def resolve_retrieval_url(
    settings: _BenchmarkEnvSettings,
    *,
    retrieval_url_override: str | None = None,
) -> str:
    if retrieval_url_override and retrieval_url_override.strip():
        return rewrite_docker_host_url(
            retrieval_url_override.strip(),
            docker_host="retrieval-service",
        )
    env_url = os.environ.get("RETRIEVAL_SERVICE_URL", "").strip()
    if env_url:
        return rewrite_docker_host_url(env_url, docker_host="retrieval-service")
    port_env = os.environ.get("RETRIEVAL_HOST_PORT", "").strip()
    if port_env.isdigit():
        return rewrite_docker_host_url(
            settings.retrieval_service_url,
            docker_host="retrieval-service",
            host_port=int(port_env),
        )
    return rewrite_docker_host_url(
        settings.retrieval_service_url,
        docker_host="retrieval-service",
        host_port=settings.retrieval_host_port,
    )

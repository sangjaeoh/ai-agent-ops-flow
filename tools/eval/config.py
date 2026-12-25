from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from tools._common import (
    ROOT_DIR,
    ensure_root_on_sys_path,
    rewrite_docker_host_url,
)

ensure_root_on_sys_path()

from shared.contracts.enums import SearchMode

DEFAULT_GOLDEN_SET_PATH = ROOT_DIR / "data" / "eval_golden_set.json"
DEFAULT_SEED_POSTS_PATH = ROOT_DIR / "data" / "seed" / "posts.json"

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

    retrieval_service_url: str = "http://knowledge-api:8002"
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


def load_post_alias_maps(
    path: Path = DEFAULT_SEED_POSTS_PATH,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Load bidirectional eval_alias <-> UUID and UUID -> title mappings from seed posts."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Seed posts must be a JSON array: {path}")

    alias_to_uuid: dict[str, str] = {}
    uuid_to_alias: dict[str, str] = {}
    uuid_to_title: dict[str, str] = {}

    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"Seed post entry at index {index} must be an object: {path}")
        raw_id = str(entry.get("id") or "").strip()
        raw_alias = str(entry.get("eval_alias") or "").strip()
        raw_title = str(entry.get("title") or "").strip()
        if not raw_id or not raw_alias:
            raise ValueError(f"Seed post entry at index {index} is missing 'id' or 'eval_alias': {path}")
        normalized_uuid = str(UUID(raw_id))
        if raw_alias in alias_to_uuid:
            raise ValueError(f"Duplicate eval_alias '{raw_alias}' in {path}")
        if normalized_uuid in uuid_to_alias:
            raise ValueError(f"Duplicate post id '{normalized_uuid}' in {path}")
        alias_to_uuid[raw_alias] = normalized_uuid
        uuid_to_alias[normalized_uuid] = raw_alias
        uuid_to_title[normalized_uuid] = raw_title

    return alias_to_uuid, uuid_to_alias, uuid_to_title


def validate_golden_set_aliases(
    golden_queries: Sequence[GoldenQuery],
    alias_to_uuid: Mapping[str, str],
) -> None:
    """Fail-fast check that every post:<eval_alias> in the golden set resolves to a seed post UUID."""
    missing: list[str] = []
    for query in golden_queries:
        for doc_key in query.expected_doc_keys:
            if not doc_key.startswith("post:"):
                continue
            alias = doc_key.split(":", 1)[1].strip()
            if alias not in alias_to_uuid:
                missing.append(f"{query.id}:{doc_key}")
    if missing:
        raise ValueError(f"Unresolved post eval_alias entries in golden set: {', '.join(missing)}")


def _rewrite_knowledge_api_host(url: str, *, host_port: int | None = None) -> str:
    rewritten = rewrite_docker_host_url(url, docker_host="knowledge-api", host_port=host_port)
    return rewrite_docker_host_url(rewritten, docker_host="retrieval-service", host_port=host_port)


def resolve_retrieval_url(
    settings: _BenchmarkEnvSettings,
    *,
    retrieval_url_override: str | None = None,
) -> str:
    if retrieval_url_override and retrieval_url_override.strip():
        return _rewrite_knowledge_api_host(retrieval_url_override.strip())
    env_url = os.environ.get("RETRIEVAL_SERVICE_URL", "").strip()
    if env_url:
        return _rewrite_knowledge_api_host(env_url)
    port_env = os.environ.get("RETRIEVAL_HOST_PORT", "").strip()
    if port_env.isdigit():
        return _rewrite_knowledge_api_host(
            settings.retrieval_service_url,
            host_port=int(port_env),
        )
    return _rewrite_knowledge_api_host(
        settings.retrieval_service_url,
        host_port=settings.retrieval_host_port,
    )

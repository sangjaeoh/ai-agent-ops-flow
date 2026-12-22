from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import httpx
import psycopg
import pytest
import pytest_asyncio
from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, Field
from redis import asyncio as redis_asyncio

from app.ops.agent.graph import RouteDecision
from migrations.runner import apply_migrations

EMBEDDING_DIMENSION = 1024

_TRUNCATE_11_TABLES_SQL = """
TRUNCATE TABLE
    ops.employees,
    ops.board_posts,
    ops.policy_docs,
    ops.domain_outbox,
    ops.chat_audit_logs,
    ops.checkpoints,
    ops.checkpoint_blobs,
    ops.checkpoint_writes,
    ops.store,
    knowledge.source_sync_state,
    knowledge.rag_chunks
RESTART IDENTITY CASCADE
"""


_QUOTED_ENV_RE = re.compile(r"""^(['"])(.*?)\1(?:\s+#.*)?$""")

_DOTENV_INFRA_KEYS: frozenset[str] = frozenset(
    {
        "POSTGRES_HOST_PORT",
        "REDIS_HOST_PORT",
        "RABBITMQ_HOST_PORT",
        "RABBITMQ_MGMT_HOST_PORT",
        "RABBITMQ_MGMT_PORT",
        "LITELLM_HOST_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "OPS_API_RW_PASSWORD",
        "KNOWLEDGE_RW_PASSWORD",
        "MCP_RO_PASSWORD",
        "RABBITMQ_DEFAULT_USER",
        "RABBITMQ_DEFAULT_PASS",
        "INTERNAL_API_TOKEN",
        "MCP_API_TOKEN",
        "LITELLM_MASTER_KEY",
        "MIGRATION_TEST_DB_DSN",
        "OPS_TEST_DB_DSN",
        "KNOWLEDGE_TEST_DB_DSN",
        "MCP_READONLY_TEST_DB_DSN",
        "REDIS_TEST_URL",
        "RABBITMQ_TEST_URL",
    }
)


def _parse_dotenv_value(raw_val: str) -> str:
    val = raw_val.strip()
    if not val:
        return ""
    quoted = _QUOTED_ENV_RE.match(val)
    if quoted:
        return quoted.group(2)
    return re.split(r"\s+#", val, maxsplit=1)[0].strip()


def _load_dotenv_defaults() -> None:
    """루트 `.env`에서 인프라/테스트 연결 키 기본값만 로드하고 이미 설정된 `os.environ` 키는 덮어쓰지 않는다."""
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if not key or key not in _DOTENV_INFRA_KEYS or key in os.environ:
            continue
        os.environ.setdefault(key, _parse_dotenv_value(raw_val))


_load_dotenv_defaults()


def _default_pg_port() -> int:
    raw = os.environ.get("POSTGRES_HOST_PORT", "5432").strip()
    return int(raw) if raw.isdigit() else 5432


def _default_redis_port() -> int:
    raw = os.environ.get("REDIS_HOST_PORT", "6379").strip()
    return int(raw) if raw.isdigit() else 6379


def _default_rabbitmq_port() -> int:
    raw = os.environ.get("RABBITMQ_HOST_PORT", "5672").strip()
    return int(raw) if raw.isdigit() else 5672


def _default_rabbitmq_mgmt_port() -> int:
    raw = (os.environ.get("RABBITMQ_MGMT_HOST_PORT") or os.environ.get("RABBITMQ_MGMT_PORT") or "15672").strip()
    return int(raw) if raw.isdigit() else 15672


def _build_pg_dsn(user: str, password: str, *, db_name: str = "ops_flow_test") -> str:
    return urlunparse(("postgresql", f"{user}:{password}@localhost:{_default_pg_port()}", f"/{db_name}", "", "", ""))


def _derive_role_dsn(base_dsn: str, user: str, password: str) -> str:
    parsed = urlparse(base_dsn)
    host = parsed.hostname or "localhost"
    port = parsed.port or _default_pg_port()
    db_name = parsed.path.lstrip("/") or "ops_flow_test"
    return urlunparse(("postgresql", f"{user}:{password}@{host}:{port}", f"/{db_name}", "", "", ""))


def _resolve_migration_test_db_dsn() -> str:
    explicit = os.environ.get("MIGRATION_TEST_DB_DSN", "").strip()
    if explicit:
        return explicit
    pg_user = os.environ.get("POSTGRES_USER", "postgres")
    pg_password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    return _build_pg_dsn(pg_user, pg_password)


def _resolve_ops_test_db_dsn(migration_dsn: str) -> str:
    explicit = os.environ.get("OPS_TEST_DB_DSN", "").strip()
    if explicit:
        return explicit
    password = os.environ.get("OPS_API_RW_PASSWORD", "ops_rw_pass")
    return _derive_role_dsn(migration_dsn, "ops_api_rw", password)


def _resolve_knowledge_test_db_dsn(migration_dsn: str) -> str:
    explicit = os.environ.get("KNOWLEDGE_TEST_DB_DSN", "").strip()
    if explicit:
        return explicit
    password = os.environ.get("KNOWLEDGE_RW_PASSWORD", "knowledge_rw_pass")
    return _derive_role_dsn(migration_dsn, "knowledge_rw", password)


def _resolve_mcp_readonly_test_db_dsn(migration_dsn: str) -> str:
    explicit = os.environ.get("MCP_READONLY_TEST_DB_DSN", "").strip()
    if explicit:
        return explicit
    password = os.environ.get("MCP_RO_PASSWORD", "mcp_ro_pass")
    return _derive_role_dsn(migration_dsn, "mcp_readonly", password)


def _resolve_redis_test_url() -> str:
    explicit = os.environ.get("REDIS_TEST_URL", "").strip()
    if explicit:
        return explicit
    return f"redis://localhost:{_default_redis_port()}/2"


def _resolve_rabbitmq_test_url() -> str:
    explicit = os.environ.get("RABBITMQ_TEST_URL", "").strip()
    if explicit:
        return explicit
    user = os.environ.get("RABBITMQ_DEFAULT_USER", "ops_flow")
    password = os.environ.get("RABBITMQ_DEFAULT_PASS", "ops_flow_pass")
    return f"amqp://{user}:{password}@localhost:{_default_rabbitmq_port()}/ops_flow_test"


def _ensure_rabbitmq_test_vhost(amqp_url: str) -> None:
    """Idempotently create the isolated RabbitMQ test vhost via Management HTTP API (15672)."""
    parsed = urlparse(amqp_url)
    host = parsed.hostname or "localhost"
    user = parsed.username or os.environ.get("RABBITMQ_DEFAULT_USER", "ops_flow")
    password = parsed.password or os.environ.get("RABBITMQ_DEFAULT_PASS", "ops_flow_pass")
    vhost = parsed.path.lstrip("/") or "ops_flow_test"
    mgmt_port = _default_rabbitmq_mgmt_port()
    mgmt_base = f"http://{host}:{mgmt_port}/api"
    vhost_quoted = quote(vhost, safe="")
    user_quoted = quote(user, safe="")

    with httpx.Client(auth=(user, password), timeout=5.0) as client:
        vhost_resp = client.put(f"{mgmt_base}/vhosts/{vhost_quoted}")
        if vhost_resp.status_code not in (200, 201, 204):
            raise RuntimeError(
                f"Failed to ensure RabbitMQ test vhost '{vhost}' via Management API: "
                f"HTTP {vhost_resp.status_code} {vhost_resp.text}"
            )
        perm_resp = client.put(
            f"{mgmt_base}/permissions/{vhost_quoted}/{user_quoted}",
            json={"configure": ".*", "write": ".*", "read": ".*"},
        )
        if perm_resp.status_code not in (200, 201, 204):
            raise RuntimeError(
                f"Failed to grant RabbitMQ permissions on vhost '{vhost}' for '{user}': "
                f"HTTP {perm_resp.status_code} {perm_resp.text}"
            )


class FakeStreamingChatModel(BaseChatModel):
    """Deterministic async streaming fake chat model supporting structured output, tool calls, and thinking blocks."""

    route_result: str = "simple"
    chunks: list[Any] = Field(default_factory=list)
    chunk_delay: float = 0.0
    raise_on_call: Exception | None = None
    raise_after_chunks: Exception | None = None
    model_name: str = "gemini/gemini-3.5-flash-lite"
    tool_calls_to_emit: list[dict[str, Any]] = Field(default_factory=list)
    call_count: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake-streaming-chat-model"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        del messages, stop, run_manager, kwargs
        self.call_count += 1
        if self.raise_on_call is not None:
            raise self.raise_on_call
        ai_msg = AIMessage(
            content="fake response",
            response_metadata={"model_name": self.model_name},
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
        return ChatResult(generations=[ChatGeneration(message=ai_msg)])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        if self.tool_calls_to_emit and kwargs.get("_emit_tool_calls"):
            self.call_count += 1
            ai_msg = AIMessage(
                content="",
                tool_calls=list(self.tool_calls_to_emit),
                response_metadata={"model_name": self.model_name},
                usage_metadata={"input_tokens": 12, "output_tokens": 6, "total_tokens": 18},
            )
            return ChatResult(generations=[ChatGeneration(message=ai_msg)])

        text_parts: list[str] = []
        async for chunk in self._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
            content = chunk.message.content
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text_parts.append(str(block.get("text", "")))
        ai_msg = AIMessage(
            content="".join(text_parts),
            response_metadata={"model_name": self.model_name},
            usage_metadata={"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
        )
        return ChatResult(generations=[ChatGeneration(message=ai_msg)])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        del messages, stop, kwargs
        self.call_count += 1
        if self.raise_on_call is not None:
            raise self.raise_on_call

        items: Sequence[Any] = self.chunks or [
            AIMessageChunk(content=[{"type": "thinking", "text": "hidden thought"}]),
            AIMessageChunk(content=[{"type": "text", "text": "안녕하세요! "}]),
            AIMessageChunk(content=[{"type": "text", "text": "무엇을 도와드릴까요?"}]),
        ]
        last_idx = len(items) - 1
        for idx, item in enumerate(items):
            if self.chunk_delay > 0:
                await asyncio.sleep(self.chunk_delay)
            if isinstance(item, AIMessageChunk):
                msg_chunk = item
            else:
                msg_chunk = AIMessageChunk(content=item)
            if idx == last_idx:
                merged_meta = dict(getattr(msg_chunk, "response_metadata", None) or {})
                merged_meta.setdefault("model_name", self.model_name)
                usage = getattr(msg_chunk, "usage_metadata", None) or {
                    "input_tokens": 12,
                    "output_tokens": 8,
                    "total_tokens": 20,
                }
                msg_chunk = AIMessageChunk(
                    content=msg_chunk.content,
                    additional_kwargs=dict(msg_chunk.additional_kwargs),
                    response_metadata=merged_meta,
                    usage_metadata=usage,
                    tool_call_chunks=list(msg_chunk.tool_call_chunks),
                )
            gen_chunk = ChatGenerationChunk(message=msg_chunk)
            if run_manager is not None:
                await run_manager.on_llm_new_token(
                    msg_chunk.content if isinstance(msg_chunk.content, str) else "",
                    chunk=gen_chunk,
                )
            yield gen_chunk

        if self.raise_after_chunks is not None:
            raise self.raise_after_chunks

    def bind_tools(self, tools: Sequence[Any], *, tool_choice: Any = None, **kwargs: Any) -> Any:
        del tools, kwargs
        if tool_choice == "required" and self.tool_calls_to_emit:
            emit_calls = list(self.tool_calls_to_emit)
            model_name = self.model_name

            async def _invoke_tool_call(_messages: Any) -> AIMessage:
                self.call_count += 1
                if self.raise_on_call is not None:
                    raise self.raise_on_call
                return AIMessage(
                    content="",
                    tool_calls=emit_calls,
                    response_metadata={"model_name": model_name},
                    usage_metadata={"input_tokens": 12, "output_tokens": 6, "total_tokens": 18},
                )

            return RunnableLambda(
                lambda _x: AIMessage(content="", tool_calls=emit_calls),
                afunc=_invoke_tool_call,
            )
        return self

    def with_structured_output(self, schema: type[BaseModel], **kwargs: Any) -> Any:
        del kwargs
        route_val = self.route_result
        raise_err = self.raise_on_call
        model_name = self.model_name

        async def _classify(messages: Any) -> BaseModel:
            self.call_count += 1
            if raise_err is not None:
                raise raise_err
            router_model = FakeStreamingChatModel(
                chunks=[AIMessageChunk(content=f'{{"route": "{route_val}"}}')],
                model_name=model_name,
            )
            await router_model.ainvoke(messages)
            if schema is RouteDecision:
                return RouteDecision(route=route_val)  # type: ignore[arg-type]
            return schema.model_validate({"route": route_val})

        return RunnableLambda(lambda _x: RouteDecision(route=route_val), afunc=_classify)


_FEATURE_WORD_RE = re.compile(r"[A-Za-z0-9가-힣-]+")


def _hash_text_to_unit_vector(text: str, dim: int = EMBEDDING_DIMENSION) -> list[float]:
    """Deterministic bag-of-tokens + character-bigram feature hashing into L2-normalized 1024-d vector."""
    vec = [0.0] * dim
    normalized = text.lower()
    features: list[str] = []
    for tok in _FEATURE_WORD_RE.findall(normalized):
        features.append(f"w:{tok}")
        if len(tok) >= 2:
            for i in range(len(tok) - 1):
                features.append(f"bg:{tok[i : i + 2]}")

    if not features:
        vec[0] = 1.0
        return vec

    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        val = int.from_bytes(digest, "little")
        idx = val % dim
        sign = 1.0 if (val & 1) == 0 else -1.0
        weight = 2.0 if feat.startswith("w:") else 0.7
        vec[idx] += sign * weight

    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        vec[0] = 1.0
        return vec
    return [x / norm for x in vec]


class FakeEmbeddings(Embeddings):
    """Deterministic 1024-dim fake embeddings for fast CI tests without loading ONNX models."""

    def __init__(
        self,
        *,
        dim: int = EMBEDDING_DIMENSION,
        delay_sec: float = 0.0,
        gate_event: asyncio.Event | None = None,
        fail_with: Exception | None = None,
        on_embed_documents: Callable[[list[str]], Awaitable[None] | None] | None = None,
    ) -> None:
        self.dim = dim
        self.delay_sec = delay_sec
        self.gate_event = gate_event
        self.fail_with = fail_with
        self.on_embed_documents = on_embed_documents
        self.embed_documents_calls = 0
        self.embed_query_calls = 0

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embed_documents_calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return [_hash_text_to_unit_vector(t, self.dim) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        self.embed_query_calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return _hash_text_to_unit_vector(text, self.dim)

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if self.on_embed_documents is not None:
            maybe = self.on_embed_documents(texts)
            if asyncio.iscoroutine(maybe):
                await maybe
        return self.embed_documents(texts)

    async def aembed_query(self, text: str) -> list[float]:
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        return self.embed_query(text)


class FakeReranker:
    """Deterministic token-overlap fake reranker outputting calibrated [0.0, 1.0] scores."""

    def __init__(
        self,
        *,
        delay_sec: float = 0.0,
        gate_event: asyncio.Event | None = None,
        fail_with: Exception | None = None,
        score_fn: Callable[[str, str], float] | None = None,
    ) -> None:
        self.delay_sec = delay_sec
        self.gate_event = gate_event
        self.fail_with = fail_with
        self.score_fn = score_fn
        self.calls = 0

    def _default_score(self, query: str, doc: str) -> float:
        # Lazy import avoids polluting sys.modules with kiwipiepy during non-NLP tests.
        from app.knowledge.tokenizer import extract_tokens

        q_tokens = {t.lower() for t in extract_tokens(query) if len(t) >= 2}
        if not q_tokens:
            return 0.0
        doc_lower = doc.lower()
        hits = sum(1 for tok in q_tokens if tok in doc_lower)
        ratio = hits / len(q_tokens)
        return round(1.0 / (1.0 + math.exp(-8.0 * (ratio - 0.30))), 4)

    def score(self, query: str, documents: list[str]) -> list[float]:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        fn = self.score_fn or self._default_score
        return [float(fn(query, doc)) for doc in documents]

    async def ascore(self, query: str, documents: list[str]) -> list[float]:
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        return self.score(query, documents)


@pytest.fixture(scope="session")
def migration_test_db_dsn() -> str:
    return _resolve_migration_test_db_dsn()


@pytest.fixture(scope="session")
def ops_test_db_dsn(migration_test_db_dsn: str) -> str:
    return _resolve_ops_test_db_dsn(migration_test_db_dsn)


@pytest.fixture(scope="session")
def knowledge_test_db_dsn(migration_test_db_dsn: str) -> str:
    return _resolve_knowledge_test_db_dsn(migration_test_db_dsn)


@pytest.fixture(scope="session")
def mcp_readonly_test_dsn(migration_test_db_dsn: str) -> str:
    return _resolve_mcp_readonly_test_db_dsn(migration_test_db_dsn)


@pytest.fixture(scope="session")
def redis_test_url() -> str:
    return _resolve_redis_test_url()


_ENSURED_RABBITMQ_VHOSTS: set[str] = set()


@pytest.fixture(scope="session")
def rabbitmq_test_url() -> str:
    url = _resolve_rabbitmq_test_url()
    if url not in _ENSURED_RABBITMQ_VHOSTS:
        _ensure_rabbitmq_test_vhost(url)
        _ENSURED_RABBITMQ_VHOSTS.add(url)
    return url


_MIGRATED_TEST_DSNS: set[str] = set()


@pytest_asyncio.fixture(scope="function")
async def migrated_test_db(migration_test_db_dsn: str, ops_test_db_dsn: str) -> str:
    if migration_test_db_dsn not in _MIGRATED_TEST_DSNS:
        await apply_migrations(migration_test_db_dsn)
        _MIGRATED_TEST_DSNS.add(migration_test_db_dsn)
    async with (
        await psycopg.AsyncConnection.connect(
            migration_test_db_dsn,
            autocommit=True,
            prepare_threshold=None,
        ) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(_TRUNCATE_11_TABLES_SQL)
    return ops_test_db_dsn


@pytest_asyncio.fixture(scope="function")
async def clean_redis_test_db(redis_test_url: str) -> AsyncIterator[str]:
    client = redis_asyncio.Redis.from_url(
        redis_test_url,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
        decode_responses=True,
    )
    try:
        await client.flushdb()
        yield redis_test_url
    finally:
        await client.flushdb()
        await client.aclose()


@pytest_asyncio.fixture(scope="function")
async def clean_rabbitmq_test_vhost(rabbitmq_test_url: str) -> AsyncIterator[str]:
    from app.shared.broker.rabbitmq import purge_knowledge_queues

    await purge_knowledge_queues(rabbitmq_test_url)
    try:
        yield rabbitmq_test_url
    finally:
        await purge_knowledge_queues(rabbitmq_test_url)

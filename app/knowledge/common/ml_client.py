from __future__ import annotations

import math
from collections.abc import Awaitable
from typing import Any, Protocol, cast, runtime_checkable

import httpx

from app.shared.runtime.logging import inject_trace_id_header, trace_id_var

EMBEDDING_DIMENSION = 1024
DEFAULT_EMBED_BATCH_SIZE = 16
DEFAULT_EMBED_ALIAS = "ops-embed"
DEFAULT_RERANK_ALIAS = "ops-rerank"


class MLServiceUnavailableError(RuntimeError):
    """LiteLLM·Infinity ML 추론이 실패하거나 응답 형식이 잘못된 경우 발생하는 Fail-Closed 예외."""


@runtime_checkable
class EmbeddingsProtocol(Protocol):
    """임베딩 클라이언트 프로토콜. Knowledge 도메인을 LangChain 코어와 분리한다."""

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...

    def aembed_documents(self, texts: list[str]) -> Awaitable[list[list[float]]]: ...

    def aembed_query(self, text: str) -> Awaitable[list[float]]: ...


@runtime_checkable
class RerankerProtocol(Protocol):
    """크로스 인코더 리랭커 인터페이스. 테스트에서 FakeReranker 주입에도 사용한다."""

    def score(self, query: str, documents: list[str]) -> list[float]: ...

    async def ascore(self, query: str, documents: list[str]) -> list[float]: ...


def _normalize_ml_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if cleaned.endswith("/v1"):
        cleaned = cleaned[:-3].rstrip("/")
    return cleaned


def _validate_positive_timeout(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive number.")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be a positive finite number.")
    return fval


def _format_http_error(exc: Exception) -> str:
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def _inject_trace_id_header_sync(request: httpx.Request) -> None:
    trace_id = (trace_id_var.get() or "").strip()
    if trace_id and "x-trace-id" not in request.headers:
        request.headers["X-Trace-Id"] = trace_id


def _build_request_headers(api_key: str) -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    cleaned_key = api_key.strip()
    if cleaned_key:
        headers["Authorization"] = f"Bearer {cleaned_key}"
    trace_id = (trace_id_var.get() or "").strip()
    if trace_id:
        headers["X-Trace-Id"] = trace_id
    return headers


def _extract_error_snippet(response: httpx.Response) -> str:
    try:
        text = response.text.strip()
    except (httpx.HTTPError, UnicodeDecodeError):
        text = ""
    if len(text) > 300:
        text = text[:300] + "..."
    return text


def _extract_indexed_items(
    payload: Any,
    *,
    list_key: str,
    expected_count: int,
    label: str,
    allow_implicit_index: bool,
) -> list[dict[str, Any]]:
    """배치 응답 배열을 원본 입력 인덱스 순으로 검증·재정렬한다.

    - 임베딩(`allow_implicit_index=True`)은 `index` 필드 생략 시 배열 위치를 암묵 인덱스로 허용한다.
    - 리랭크(`allow_implicit_index=False`)는 점수 오매핑을 막기 위해 명시적 정수 `index`를 강제한다.
    """
    if not isinstance(payload, dict):
        raise MLServiceUnavailableError(f"{label} response body must be a JSON object.")
    raw_items = payload.get(list_key)
    if not isinstance(raw_items, list) or len(raw_items) != expected_count:
        actual = len(raw_items) if isinstance(raw_items, list) else type(raw_items).__name__
        raise MLServiceUnavailableError(f"{label} response count mismatch: expected {expected_count}, got {actual}.")

    ordered: list[dict[str, Any] | None] = [None] * expected_count
    for pos, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise MLServiceUnavailableError(f"{label} item at position {pos} is not an object.")
        raw_index = item.get("index", pos) if allow_implicit_index else item.get("index")
        if isinstance(raw_index, bool) or not isinstance(raw_index, int):
            raise MLServiceUnavailableError(f"{label} item has invalid index: {raw_index!r}.")
        if raw_index < 0 or raw_index >= expected_count:
            raise MLServiceUnavailableError(f"{label} item index {raw_index} out of bounds for {expected_count} items.")
        if ordered[raw_index] is not None:
            raise MLServiceUnavailableError(f"{label} response contains duplicate index {raw_index}.")
        ordered[raw_index] = item

    if any(entry is None for entry in ordered):
        raise MLServiceUnavailableError(f"{label} response is missing one or more indices.")
    return cast(list[dict[str, Any]], ordered)


def _parse_embeddings_response(
    payload: Any,
    *,
    expected_count: int,
    expected_dim: int,
) -> list[list[float]]:
    ordered_items = _extract_indexed_items(
        payload,
        list_key="data",
        expected_count=expected_count,
        label="Embeddings",
        allow_implicit_index=True,
    )
    vectors: list[list[float]] = []
    for raw_index, item in enumerate(ordered_items):
        raw_vector = item.get("embedding")
        if not isinstance(raw_vector, list) or len(raw_vector) != expected_dim:
            actual_dim = len(raw_vector) if isinstance(raw_vector, list) else type(raw_vector).__name__
            raise MLServiceUnavailableError(
                f"Embedding dimension mismatch at index {raw_index}: expected {expected_dim}, got {actual_dim}."
            )

        vector: list[float] = []
        for dim_idx, value in enumerate(raw_vector):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise MLServiceUnavailableError(
                    f"Non-numeric embedding value at index {raw_index}[{dim_idx}]: {value!r}."
                )
            fval = float(value)
            if not math.isfinite(fval):
                raise MLServiceUnavailableError(
                    f"Non-finite embedding value at index {raw_index}[{dim_idx}]: {fval!r}."
                )
            vector.append(fval)
        vectors.append(vector)
    return vectors


def _parse_rerank_response(payload: Any, *, expected_count: int) -> list[float]:
    ordered_items = _extract_indexed_items(
        payload,
        list_key="results",
        expected_count=expected_count,
        label="Rerank",
        allow_implicit_index=False,
    )
    scores: list[float] = []
    for raw_index, item in enumerate(ordered_items):
        raw_score = item.get("relevance_score")
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            raise MLServiceUnavailableError(
                f"Rerank item at index {raw_index} has invalid relevance_score: {raw_score!r}."
            )
        score = float(raw_score)
        if not math.isfinite(score) or score < 0.0 or score > 1.0:
            raise MLServiceUnavailableError(
                f"Rerank relevance_score at index {raw_index} violates [0.0, 1.0] sigmoid scale: {score!r}."
            )
        scores.append(score)
    return scores


class _LiteLLMHttpTransport:
    """LiteLLM ML 엔드포인트용 sync/async httpx 전송·타임아웃·오류 정규화 공용 컴포넌트."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        endpoint_path: str,
        label: str,
        connect_timeout_sec: float,
        default_read_timeout_sec: float,
        http_async_client: httpx.AsyncClient | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._base_url = _normalize_ml_base_url(base_url)
        self._api_key = api_key
        self._endpoint_path = endpoint_path
        self._label = label
        self._connect_timeout_sec = connect_timeout_sec
        self._default_read_timeout_sec = default_read_timeout_sec
        self._http_async_client = http_async_client
        self._owns_async_client = http_async_client is None
        self._http_client = http_client
        self._owns_sync_client = http_client is None

    def _endpoint_url(self) -> str:
        if not self._base_url:
            raise MLServiceUnavailableError("LITELLM_ML_BASE_URL is not configured.")
        return f"{self._base_url}{self._endpoint_path}"

    def _make_timeout(self, read_timeout_sec: float | None = None) -> httpx.Timeout:
        resolved_read = self._default_read_timeout_sec if read_timeout_sec is None else read_timeout_sec
        return httpx.Timeout(
            connect=self._connect_timeout_sec,
            read=resolved_read,
            write=min(10.0, resolved_read),
            pool=5.0,
        )

    def _get_async_client(self) -> httpx.AsyncClient:
        if self._http_async_client is None:
            self._http_async_client = httpx.AsyncClient(
                timeout=self._make_timeout(),
                event_hooks={"request": [inject_trace_id_header]},
            )
            self._owns_async_client = True
        return self._http_async_client

    def _get_sync_client(self) -> httpx.Client:
        if self._http_client is None:
            self._http_client = httpx.Client(
                timeout=self._make_timeout(),
                event_hooks={"request": [_inject_trace_id_header_sync]},
            )
            self._owns_sync_client = True
        return self._http_client

    def _decode_response(self, response: httpx.Response) -> Any:
        if response.status_code >= 400:
            snippet = _extract_error_snippet(response)
            raise MLServiceUnavailableError(f"{self._label} service returned HTTP {response.status_code}: {snippet}")
        try:
            return response.json()
        except ValueError as exc:
            raise MLServiceUnavailableError(f"{self._label} service returned invalid JSON: {exc}") from exc

    def post_json(
        self,
        body: dict[str, Any],
        *,
        read_timeout_sec: float | None = None,
    ) -> Any:
        url = self._endpoint_url()
        client = self._get_sync_client()
        try:
            response = client.post(
                url,
                json=body,
                headers=_build_request_headers(self._api_key),
                timeout=self._make_timeout(read_timeout_sec),
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise MLServiceUnavailableError(f"{self._label} HTTP request failed: {_format_http_error(exc)}") from exc
        return self._decode_response(response)

    async def apost_json(
        self,
        body: dict[str, Any],
        *,
        read_timeout_sec: float | None = None,
    ) -> Any:
        url = self._endpoint_url()
        client = self._get_async_client()
        try:
            response = await client.post(
                url,
                json=body,
                headers=_build_request_headers(self._api_key),
                timeout=self._make_timeout(read_timeout_sec),
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise MLServiceUnavailableError(f"{self._label} HTTP request failed: {_format_http_error(exc)}") from exc
        return self._decode_response(response)

    def close(self) -> None:
        if self._owns_sync_client and self._http_client is not None:
            self._http_client.close()
            self._http_client = None

    async def aclose(self) -> None:
        if self._owns_async_client and self._http_async_client is not None:
            await self._http_async_client.aclose()
            self._http_async_client = None
        self.close()


class LiteLLMEmbeddings:
    """LiteLLM Proxy `/v1/embeddings`로 Infinity 임베딩을 호출하는 클라이언트(`EmbeddingsProtocol` 구현)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = DEFAULT_EMBED_ALIAS,
        embed_batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
        connect_timeout_sec: float = 2.0,
        query_timeout_sec: float = 4.0,
        batch_timeout_sec: float = 30.0,
        dimension: int = EMBEDDING_DIMENSION,
        http_async_client: httpx.AsyncClient | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        if embed_batch_size <= 0:
            raise ValueError("embed_batch_size must be positive.")
        if dimension <= 0:
            raise ValueError("dimension must be positive.")
        connect_timeout = _validate_positive_timeout("connect_timeout_sec", connect_timeout_sec)
        self._query_timeout_sec = _validate_positive_timeout("query_timeout_sec", query_timeout_sec)
        self._batch_timeout_sec = _validate_positive_timeout("batch_timeout_sec", batch_timeout_sec)
        self.model = model
        self.embed_batch_size = embed_batch_size
        self._dimension = dimension
        self._transport = _LiteLLMHttpTransport(
            base_url=base_url,
            api_key=api_key,
            endpoint_path="/v1/embeddings",
            label="Embeddings",
            connect_timeout_sec=connect_timeout,
            default_read_timeout_sec=self._batch_timeout_sec,
            http_async_client=http_async_client,
            http_client=http_client,
        )

    @property
    def dimension(self) -> int:
        return self._dimension

    def _build_body(self, texts: list[str]) -> dict[str, Any]:
        return {
            "model": self.model,
            "input": texts,
            "num_retries": 0,
        }

    def _request_batch_sync(self, texts: list[str], *, read_timeout_sec: float) -> list[list[float]]:
        payload = self._transport.post_json(self._build_body(texts), read_timeout_sec=read_timeout_sec)
        return _parse_embeddings_response(
            payload,
            expected_count=len(texts),
            expected_dim=self._dimension,
        )

    async def _request_batch_async(self, texts: list[str], *, read_timeout_sec: float) -> list[list[float]]:
        payload = await self._transport.apost_json(self._build_body(texts), read_timeout_sec=read_timeout_sec)
        return _parse_embeddings_response(
            payload,
            expected_count=len(texts),
            expected_dim=self._dimension,
        )

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.embed_batch_size):
            batch = texts[start : start + self.embed_batch_size]
            vectors.extend(self._request_batch_sync(batch, read_timeout_sec=self._batch_timeout_sec))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        vectors = self._request_batch_sync([text], read_timeout_sec=self._query_timeout_sec)
        return vectors[0]

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.embed_batch_size):
            batch = texts[start : start + self.embed_batch_size]
            vectors.extend(await self._request_batch_async(batch, read_timeout_sec=self._batch_timeout_sec))
        return vectors

    async def aembed_query(self, text: str) -> list[float]:
        vectors = await self._request_batch_async([text], read_timeout_sec=self._query_timeout_sec)
        return vectors[0]

    def close(self) -> None:
        self._transport.close()

    async def aclose(self) -> None:
        await self._transport.aclose()

    def __enter__(self) -> LiteLLMEmbeddings:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    async def __aenter__(self) -> LiteLLMEmbeddings:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()


class LiteLLMReranker:
    """LiteLLM Proxy `/v1/rerank`(Cohere 포맷)로 Infinity 크로스 인코더를 호출하는 리랭커 클라이언트."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = DEFAULT_RERANK_ALIAS,
        connect_timeout_sec: float = 2.0,
        read_timeout_sec: float = 8.0,
        http_async_client: httpx.AsyncClient | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        connect_timeout = _validate_positive_timeout("connect_timeout_sec", connect_timeout_sec)
        read_timeout = _validate_positive_timeout("read_timeout_sec", read_timeout_sec)
        self.model = model
        self._transport = _LiteLLMHttpTransport(
            base_url=base_url,
            api_key=api_key,
            endpoint_path="/v1/rerank",
            label="Rerank",
            connect_timeout_sec=connect_timeout,
            default_read_timeout_sec=read_timeout,
            http_async_client=http_async_client,
            http_client=http_client,
        )

    def _build_body(self, query: str, documents: list[str]) -> dict[str, Any]:
        return {
            "model": self.model,
            "query": query,
            "documents": documents,
            "top_n": len(documents),
            "return_documents": False,
            "num_retries": 0,
        }

    def score(self, query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []
        payload = self._transport.post_json(self._build_body(query, documents))
        return _parse_rerank_response(payload, expected_count=len(documents))

    async def ascore(self, query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []
        payload = await self._transport.apost_json(self._build_body(query, documents))
        return _parse_rerank_response(payload, expected_count=len(documents))

    def close(self) -> None:
        self._transport.close()

    async def aclose(self) -> None:
        await self._transport.aclose()

    def __enter__(self) -> LiteLLMReranker:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    async def __aenter__(self) -> LiteLLMReranker:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

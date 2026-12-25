from __future__ import annotations

import httpx
from pydantic import ValidationError

from app.shared.contracts.enums import SearchMode
from app.shared.contracts.retrieval import KnowledgeSyncStatusResponse, SearchResponse, SyncStatusFilter
from app.shared.runtime.logging import trace_id_var


class RetrievalServiceUnavailableError(RuntimeError):
    """retrieval-service 연결 실패, 타임아웃, 오류 응답 시 발생한다."""


RAG_SERVICE_UNAVAILABLE_SIGNAL = "RAG_SERVICE_UNAVAILABLE"


class RetrievalClient:
    def __init__(
        self,
        *,
        base_url: str,
        internal_api_token: str,
        connect_timeout_sec: float = 2.0,
        read_timeout_sec: float = 16.0,
        sync_status_read_timeout_sec: float = 5.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._internal_api_token = internal_api_token.strip()
        self._timeout = httpx.Timeout(
            connect=connect_timeout_sec,
            read=read_timeout_sec,
            write=10.0,
            pool=5.0,
        )
        self._sync_status_timeout = httpx.Timeout(
            connect=connect_timeout_sec,
            read=sync_status_read_timeout_sec,
            write=10.0,
            pool=5.0,
        )
        self._http_client = http_client
        self._owns_client = http_client is None

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self._timeout)
            self._owns_client = True
        return self._http_client

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self._internal_api_token:
            headers["Authorization"] = f"Bearer {self._internal_api_token}"
        trace_id = (trace_id_var.get() or "").strip()
        if trace_id:
            headers["X-Trace-Id"] = trace_id
        return headers

    def _url(self, path: str) -> str:
        if not self._base_url:
            raise RetrievalServiceUnavailableError("RETRIEVAL_SERVICE_URL is not configured.")
        return f"{self._base_url}{path}"

    async def _execute_search(
        self,
        query: str,
        *,
        top_k: int,
        mode: SearchMode,
    ) -> SearchResponse:
        url = self._url("/v1/search")
        client = self._get_client()
        try:
            response = await client.post(
                url,
                json={"query": query, "top_k": top_k, "mode": str(mode)},
                headers=self._build_headers(),
                timeout=self._timeout,
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise RetrievalServiceUnavailableError(
                f"retrieval-service /v1/search request failed: {type(exc).__name__}: {exc}"
            ) from exc

        if response.status_code != 200:
            raise RetrievalServiceUnavailableError(
                f"retrieval-service /v1/search returned HTTP {response.status_code}: {response.text[:200]}"
            )

        try:
            return SearchResponse.model_validate(response.json())
        except (ValueError, ValidationError) as exc:
            raise RetrievalServiceUnavailableError(
                f"retrieval-service /v1/search returned invalid payload: {exc}"
            ) from exc

    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        mode: SearchMode = SearchMode.HYBRID_RERANK,
    ) -> SearchResponse:
        return await self._execute_search(query, top_k=top_k, mode=mode)

    async def get_sync_status(
        self,
        *,
        status_filter: SyncStatusFilter = "all",
        page: int = 1,
        size: int = 20,
    ) -> KnowledgeSyncStatusResponse:
        url = self._url("/v1/sync-status")
        client = self._get_client()
        try:
            response = await client.get(
                url,
                params={"status": status_filter, "page": page, "size": size},
                headers=self._build_headers(),
                timeout=self._sync_status_timeout,
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise RetrievalServiceUnavailableError(
                f"retrieval-service /v1/sync-status request failed: {type(exc).__name__}: {exc}"
            ) from exc

        if response.status_code != 200:
            raise RetrievalServiceUnavailableError(
                f"retrieval-service /v1/sync-status returned HTTP {response.status_code}: {response.text[:200]}"
            )

        try:
            return KnowledgeSyncStatusResponse.model_validate(response.json())
        except (ValueError, ValidationError) as exc:
            raise RetrievalServiceUnavailableError(
                f"retrieval-service /v1/sync-status returned invalid payload: {exc}"
            ) from exc

    async def aclose(self) -> None:
        if self._owns_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

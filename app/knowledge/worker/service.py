from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from psycopg import Error as PsycopgError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.knowledge.common.ml_client import EmbeddingsProtocol, MLServiceUnavailableError
from app.knowledge.common.tokenizer import tokenize_for_index
from app.knowledge.worker.chunker import TextChunk, chunk_document
from app.knowledge.worker.repository import (
    deactivate_active_chunks,
    fetch_sync_watermark,
    insert_failure_sentinel_state,
    lock_and_fetch_sync_watermark,
    update_failure_state,
    upsert_rag_chunks,
    upsert_synced_state,
)
from app.shared.broker.protocol import (
    DeliveryContext,
    NonRetryableConsumerError,
    RequeueMessageError,
    RetryableConsumerError,
)
from app.shared.contracts.content import compute_content_hash, format_board_post_content
from app.shared.contracts.enums import OpType, SourceType, SyncErrorCode, SyncStatus
from app.shared.contracts.events import KnowledgeSyncEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _TokenizedChunk:
    chunk_index: int
    section_title: str
    content: str
    tokenized_content: str
    content_hash: str


def _chunk_and_tokenize_sync(
    canonical_text: str,
    *,
    max_chunk_chars: int,
    chunk_overlap: int,
    default_section_title: str,
) -> list[_TokenizedChunk]:
    raw_chunks: list[TextChunk] = chunk_document(
        canonical_text,
        max_chars=max_chunk_chars,
        overlap=chunk_overlap,
        default_section_title=default_section_title,
    )
    return [
        _TokenizedChunk(
            chunk_index=chunk.chunk_index,
            section_title=chunk.section_title,
            content=chunk.content,
            tokenized_content=tokenize_for_index(chunk.content),
            content_hash=chunk.content_hash,
        )
        for chunk in raw_chunks
    ]


class KnowledgeIndexer:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        embeddings: EmbeddingsProtocol,
        embed_max_concurrency: int = 1,
        embed_batch_size: int = 16,
        max_chunk_chars: int = 500,
        chunk_overlap: int = 80,
        shutdown_event: asyncio.Event | None = None,
        cpu_executor: ThreadPoolExecutor | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._embeddings = embeddings
        self._embed_semaphore = asyncio.Semaphore(max(1, embed_max_concurrency))
        self._embed_batch_size = max(1, embed_batch_size)
        self._max_chunk_chars = max(1, max_chunk_chars)
        self._chunk_overlap = max(0, chunk_overlap)
        self._shutdown_event = shutdown_event
        self._cpu_executor = cpu_executor or ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="rag-worker-cpu",
        )
        self._owns_executor = cpu_executor is None

    def close(self) -> None:
        if self._owns_executor:
            self._cpu_executor.shutdown(wait=False, cancel_futures=False)

    async def handle_event(self, event: KnowledgeSyncEvent, ctx: DeliveryContext) -> None:
        try:
            if event.op_type == OpType.DELETE:
                await self._handle_delete(event)
            else:
                await self._handle_upsert(event)
        except RequeueMessageError:
            raise
        except Exception as exc:
            translated = await self._translate_and_record_error(event, ctx, exc)
            if translated is exc:
                raise
            raise translated from exc

    async def _translate_and_record_error(
        self,
        event: KnowledgeSyncEvent,
        ctx: DeliveryContext,
        exc: Exception,
    ) -> Exception:
        if isinstance(exc, NonRetryableConsumerError):
            await self._record_failure_best_effort(event, ctx, error_code=exc.error_code, non_retryable=True)
            return exc
        if isinstance(exc, RetryableConsumerError):
            await self._record_failure_best_effort(event, ctx, error_code=exc.error_code, non_retryable=False)
            return exc
        if isinstance(exc, MLServiceUnavailableError):
            code = SyncErrorCode.ML_SERVICE_UNAVAILABLE
            await self._record_failure_best_effort(event, ctx, error_code=code, non_retryable=False)
            return RetryableConsumerError(code, str(exc))
        if isinstance(exc, (SQLAlchemyError, PsycopgError)):
            code = SyncErrorCode.DB_ERROR
            await self._record_failure_best_effort(event, ctx, error_code=code, non_retryable=False)
            return RetryableConsumerError(code, str(exc))
        if isinstance(exc, ValueError):
            code = SyncErrorCode.INVALID_EVENT_PAYLOAD
            await self._record_failure_best_effort(event, ctx, error_code=code, non_retryable=True)
            return NonRetryableConsumerError(code, str(exc))

        code = SyncErrorCode.WORKER_ERROR
        await self._record_failure_best_effort(event, ctx, error_code=code, non_retryable=False)
        return RetryableConsumerError(code, str(exc))

    async def _is_stale_pre_embed(self, event: KnowledgeSyncEvent) -> bool:
        # 커밋된 SYNCED 워터마크가 이벤트 버전 이상일 때만 임베딩 전에 건너뛴다.
        async with self._session_factory() as session:
            committed_order = await fetch_sync_watermark(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
            )
        if committed_order is None:
            return False
        event_order = (event.source_version, event.op_rank)
        return event_order <= committed_order

    def _build_canonical_and_metadata(self, event: KnowledgeSyncEvent) -> tuple[str, dict[str, Any]]:
        if event.payload is None:
            raise NonRetryableConsumerError(SyncErrorCode.INVALID_EVENT_PAYLOAD, "UPSERT event is missing payload.")

        meta = event.payload.metadata
        if event.source_type == SourceType.BOARD_POST:
            department = (meta.department or "총무팀").strip() or "총무팀"
            category = (meta.category or "NOTICE").strip() or "NOTICE"
            canonical = format_board_post_content(
                title=event.payload.title,
                department=department,
                category=category,
                content=event.payload.body,
            )
            chunk_meta: dict[str, Any] = {
                "title": event.payload.title,
                "department": department,
                "category": category,
                "seed_key": meta.seed_key,
            }
            return canonical, chunk_meta

        doc_code = (meta.doc_code or event.source_key).strip() or event.source_key
        canonical = event.payload.body
        chunk_meta = {
            "doc_code": doc_code,
            "title": event.payload.title,
            "effective_date": meta.effective_date,
        }
        return canonical, chunk_meta

    async def _embed_in_micro_batches(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._embed_batch_size):
            if self._shutdown_event is not None and self._shutdown_event.is_set():
                raise RequeueMessageError("Graceful shutdown signaled at embedding micro-batch boundary.")
            batch = texts[start : start + self._embed_batch_size]
            async with self._embed_semaphore:
                if self._shutdown_event is not None and self._shutdown_event.is_set():
                    raise RequeueMessageError("Graceful shutdown signaled before acquiring embedding call.")
                batch_vectors = await self._embeddings.aembed_documents(batch)
            if len(batch_vectors) != len(batch):
                raise MLServiceUnavailableError(
                    f"Embedding micro-batch count mismatch: expected {len(batch)}, got {len(batch_vectors)}."
                )
            vectors.extend(batch_vectors)
        return vectors

    async def _handle_upsert(self, event: KnowledgeSyncEvent) -> None:
        if event.payload is None:
            raise NonRetryableConsumerError(SyncErrorCode.INVALID_EVENT_PAYLOAD, "UPSERT event is missing payload.")

        # 1. 임베딩 전 워터마크 확인 (content_hash만으로 건너뛰지 않는다)
        if await self._is_stale_pre_embed(event):
            logger.info(
                "오래되었거나 중복된 UPSERT 임베딩 전 건너뜀: %s:%s v%d (rank=%d)",
                event.source_type,
                event.source_key,
                event.source_version,
                event.op_rank,
                extra={
                    "event": "upsert_skipped_stale_pre_embed",
                    "source_type": event.source_type,
                    "source_key": event.source_key,
                    "source_version": event.source_version,
                },
            )
            return

        # 2. 청킹과 Kiwi 토크나이징을 전용 CPU 스레드 풀로 오프로딩
        if self._shutdown_event is not None and self._shutdown_event.is_set():
            raise RequeueMessageError("Graceful shutdown signaled before CPU chunking/tokenization.")
        canonical_text, chunk_meta = self._build_canonical_and_metadata(event)
        doc_hash = event.content_hash or compute_content_hash(canonical_text)

        loop = asyncio.get_running_loop()
        tokenized_chunks = await loop.run_in_executor(
            self._cpu_executor,
            lambda: _chunk_and_tokenize_sync(
                canonical_text,
                max_chunk_chars=self._max_chunk_chars,
                chunk_overlap=self._chunk_overlap,
                default_section_title=event.payload.title if event.payload is not None else "",
            ),
        )

        # 3. DB 트랜잭션 밖에서 마이크로 배치 임베딩 호출
        vectors = await self._embed_in_micro_batches([c.content for c in tokenized_chunks])
        chunk_rows: list[dict[str, Any]] = [
            {
                "source_type": event.source_type,
                "source_key": event.source_key,
                "source_record_id": event.source_record_id,
                "source_version": event.source_version,
                "chunk_index": chunk.chunk_index,
                "section_title": chunk.section_title,
                "content": chunk.content,
                "tokenized_content": chunk.tokenized_content,
                "embedding": list(vec),
                "content_hash": chunk.content_hash,
                "is_active": True,
                "metadata": dict(chunk_meta),
            }
            for chunk, vec in zip(tokenized_chunks, vectors, strict=True)
        ]

        # 4. 직렬 쓰기 트랜잭션에서 버전 확인 뒤 청크 교체
        async with self._session_factory() as session, session.begin():
            committed_order = await lock_and_fetch_sync_watermark(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
            )
            if committed_order is not None and (event.source_version, event.op_rank) <= committed_order:
                logger.info(
                    "오래되었거나 중복된 UPSERT 트랜잭션 내 건너뜀: %s:%s v%d (커밋됨 v%d rank=%d)",
                    event.source_type,
                    event.source_key,
                    event.source_version,
                    committed_order[0],
                    committed_order[1],
                    extra={
                        "event": "upsert_skipped_stale_in_tx",
                        "source_type": event.source_type,
                        "source_key": event.source_key,
                        "source_version": event.source_version,
                    },
                )
                return

            await deactivate_active_chunks(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
            )
            if chunk_rows:
                await upsert_rag_chunks(session, chunk_rows)
            await upsert_synced_state(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
                source_version=event.source_version,
                op_rank=event.op_rank,
                content_hash=doc_hash,
                event_id=event.event_id,
            )

        logger.info(
            "UPSERT 인덱싱 완료: %s:%s v%d (%d청크)",
            event.source_type,
            event.source_key,
            event.source_version,
            len(tokenized_chunks),
            extra={
                "event": "upsert_synced",
                "source_type": event.source_type,
                "source_key": event.source_key,
                "source_version": event.source_version,
                "chunk_count": len(tokenized_chunks),
            },
        )

    async def _handle_delete(self, event: KnowledgeSyncEvent) -> None:
        # DELETE는 ML 호출과 토크나이징을 건너뛰어 UPSERT 적체와 무관하게 처리한다.
        async with self._session_factory() as session, session.begin():
            committed_order = await lock_and_fetch_sync_watermark(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
            )
            if committed_order is not None and (event.source_version, event.op_rank) <= committed_order:
                logger.info(
                    "오래되었거나 중복된 DELETE 트랜잭션 내 건너뜀: %s:%s v%d (커밋됨 v%d rank=%d)",
                    event.source_type,
                    event.source_key,
                    event.source_version,
                    committed_order[0],
                    committed_order[1],
                    extra={
                        "event": "delete_skipped_stale_in_tx",
                        "source_type": event.source_type,
                        "source_key": event.source_key,
                        "source_version": event.source_version,
                    },
                )
                return

            deactivated_count = await deactivate_active_chunks(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
            )
            # 동일 본문 재등록을 허용하기 위해 last_op_rank=1, last_content_hash=NULL 툼스톤을 기록한다.
            await upsert_synced_state(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
                source_version=event.source_version,
                op_rank=event.op_rank,
                content_hash=None,
                event_id=event.event_id,
            )

        logger.info(
            "DELETE 처리 완료: %s:%s v%d (비활성화=%d청크)",
            event.source_type,
            event.source_key,
            event.source_version,
            deactivated_count,
            extra={
                "event": "delete_synced",
                "source_type": event.source_type,
                "source_key": event.source_key,
                "source_version": event.source_version,
                "deactivated_count": deactivated_count,
            },
        )

    async def _record_failure_best_effort(
        self,
        event: KnowledgeSyncEvent,
        ctx: DeliveryContext,
        *,
        error_code: str,
        non_retryable: bool,
    ) -> None:
        # 커밋된 SYNCED 워터마크는 유지한 채 FAILED 또는 DEAD_LETTER 상태만 기록한다.
        last_status = SyncStatus.DEAD_LETTER if (ctx.will_dead_letter or non_retryable) else SyncStatus.FAILED
        next_retry_count = ctx.retry_count + 1

        with suppress(SQLAlchemyError, PsycopgError, OSError, TimeoutError):
            async with self._session_factory() as session, session.begin():
                committed_order = await lock_and_fetch_sync_watermark(
                    session,
                    source_type=event.source_type,
                    source_key=event.source_key,
                )
                if committed_order is None:
                    await insert_failure_sentinel_state(
                        session,
                        source_type=event.source_type,
                        source_key=event.source_key,
                        event_id=event.event_id,
                        last_status=last_status,
                        error_code=error_code,
                        retry_count=next_retry_count,
                    )
                    return

                if (event.source_version, event.op_rank) > committed_order:
                    await update_failure_state(
                        session,
                        source_type=event.source_type,
                        source_key=event.source_key,
                        event_id=event.event_id,
                        last_status=last_status,
                        error_code=error_code,
                        retry_count=next_retry_count,
                    )

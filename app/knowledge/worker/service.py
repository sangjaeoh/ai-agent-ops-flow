from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from pgvector import HalfVector
from psycopg import Error as PsycopgError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.knowledge.common.ml_client import EmbeddingsProtocol, MLServiceUnavailableError
from app.knowledge.common.tokenizer import tokenize_for_index
from app.knowledge.worker.chunker import TextChunk, chunk_document
from app.knowledge.worker.repository import (
    delete_document_chunks,
    fetch_sync_watermark,
    insert_rag_chunks,
    is_stale_for_serving,
    lock_or_create_source_document,
    mark_source_document_deleted,
    mark_source_document_upserted,
    record_source_document_failure,
)
from app.shared.broker.protocol import (
    DeliveryContext,
    NonRetryableConsumerError,
    RequeueMessageError,
    RetryableConsumerError,
)
from app.shared.contracts.content import compute_content_hash, format_board_post_content
from app.shared.contracts.enums import OpType, SourceType, SyncErrorCode
from app.shared.contracts.events import KnowledgeSyncEvent
from app.shared.contracts.ids import new_uuidv7

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IndexingErrorDecision:
    error_code: str
    non_retryable: bool
    translated: Exception


@dataclass(frozen=True, slots=True)
class CanonicalDocument:
    canonical_text: str
    metadata: dict[str, Any]
    content_hash: str


def classify_indexing_error(exc: Exception) -> IndexingErrorDecision:
    if isinstance(exc, RequeueMessageError):
        raise exc
    if isinstance(exc, NonRetryableConsumerError):
        return IndexingErrorDecision(error_code=exc.error_code, non_retryable=True, translated=exc)
    if isinstance(exc, RetryableConsumerError):
        return IndexingErrorDecision(error_code=exc.error_code, non_retryable=False, translated=exc)
    if isinstance(exc, MLServiceUnavailableError):
        code = SyncErrorCode.ML_SERVICE_UNAVAILABLE
        return IndexingErrorDecision(
            error_code=code,
            non_retryable=False,
            translated=RetryableConsumerError(code, str(exc)),
        )
    if isinstance(exc, (SQLAlchemyError, PsycopgError)):
        code = SyncErrorCode.DB_ERROR
        return IndexingErrorDecision(
            error_code=code,
            non_retryable=False,
            translated=RetryableConsumerError(code, str(exc)),
        )
    if isinstance(exc, ValueError):
        code = SyncErrorCode.INVALID_EVENT_PAYLOAD
        return IndexingErrorDecision(
            error_code=code,
            non_retryable=True,
            translated=NonRetryableConsumerError(code, str(exc)),
        )
    code = SyncErrorCode.WORKER_ERROR
    return IndexingErrorDecision(
        error_code=code,
        non_retryable=False,
        translated=RetryableConsumerError(code, str(exc)),
    )


def build_canonical_document(event: KnowledgeSyncEvent) -> CanonicalDocument:
    if event.payload is None:
        raise NonRetryableConsumerError(SyncErrorCode.INVALID_EVENT_PAYLOAD, "UPSERT event is missing payload.")

    meta = event.payload.metadata
    if event.source_type == SourceType.BOARD_POST:
        department_name = (meta.department_name or "").strip()
        if not department_name:
            raise NonRetryableConsumerError(
                SyncErrorCode.INVALID_EVENT_PAYLOAD,
                "BOARD_POST UPSERT event is missing metadata.department_name.",
            )
        dept_code = (meta.dept_code or "").strip() or None
        category = (meta.category or "").strip()
        if not category:
            raise NonRetryableConsumerError(
                SyncErrorCode.INVALID_EVENT_PAYLOAD,
                "BOARD_POST UPSERT event is missing metadata.category.",
            )
        canonical = format_board_post_content(
            title=event.payload.title,
            department=department_name,
            category=category,
            content=event.payload.body,
        )
        doc_meta: dict[str, Any] = {
            "dept_code": dept_code,
            "department_name": department_name,
            "category": category,
        }
    else:
        doc_code = (meta.doc_code or event.source_key).strip() or event.source_key
        canonical = event.payload.body
        doc_meta = {
            "doc_code": doc_code,
            "effective_date": meta.effective_date,
        }

    content_hash = event.content_hash or compute_content_hash(canonical)
    return CanonicalDocument(
        canonical_text=canonical,
        metadata=doc_meta,
        content_hash=content_hash,
    )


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
        decision = classify_indexing_error(exc)
        await self._record_failure_best_effort(
            event,
            ctx,
            error_code=decision.error_code,
            non_retryable=decision.non_retryable,
        )
        return decision.translated

    async def _is_stale_pre_embed(self, event: KnowledgeSyncEvent) -> bool:
        # 커밋된 서빙 워터마크가 이벤트 버전 이상일 때만 임베딩 전에 건너뛴다.
        async with self._session_factory() as session:
            committed_order = await fetch_sync_watermark(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
            )
        return is_stale_for_serving((event.source_version, event.op_rank), committed_order)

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

        # INVARIANT: content_hash만으로 건너뛰지 않고 커밋된 서빙 워터마크로 구버전 여부를 판정한다.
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

        if self._shutdown_event is not None and self._shutdown_event.is_set():
            raise RequeueMessageError("Graceful shutdown signaled before CPU chunking/tokenization.")
        canonical_doc = build_canonical_document(event)

        loop = asyncio.get_running_loop()
        tokenized_chunks = await loop.run_in_executor(
            self._cpu_executor,
            lambda: _chunk_and_tokenize_sync(
                canonical_doc.canonical_text,
                max_chunk_chars=self._max_chunk_chars,
                chunk_overlap=self._chunk_overlap,
                default_section_title=event.payload.title if event.payload is not None else "",
            ),
        )

        # INVARIANT: 임베딩 I/O는 DB 트랜잭션 밖에서 수행해 락·커넥션 점유를 최소화한다.
        vectors = await self._embed_in_micro_batches([c.content for c in tokenized_chunks])

        async with self._session_factory() as session, session.begin():
            doc = await lock_or_create_source_document(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
            )
            committed_order = (doc.serving_version, doc.serving_op_rank)
            if is_stale_for_serving((event.source_version, event.op_rank), committed_order):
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

            await delete_document_chunks(session, source_document_id=doc.id)
            if tokenized_chunks:
                chunk_rows: list[dict[str, Any]] = [
                    {
                        "id": new_uuidv7(),
                        "source_document_id": doc.id,
                        "chunk_index": chunk.chunk_index,
                        "section_title": chunk.section_title,
                        "content": chunk.content,
                        "tokenized_content": chunk.tokenized_content,
                        "embedding": HalfVector(vec),
                        "content_hash": chunk.content_hash,
                    }
                    for chunk, vec in zip(tokenized_chunks, vectors, strict=True)
                ]
                await insert_rag_chunks(session, chunk_rows)

            await mark_source_document_upserted(
                session,
                doc=doc,
                title=event.payload.title,
                raw_body=event.payload.body,
                metadata=canonical_doc.metadata,
                source_version=event.source_version,
                op_rank=event.op_rank,
                content_hash=canonical_doc.content_hash,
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
            doc = await lock_or_create_source_document(
                session,
                source_type=event.source_type,
                source_key=event.source_key,
            )
            committed_order = (doc.serving_version, doc.serving_op_rank)
            if is_stale_for_serving((event.source_version, event.op_rank), committed_order):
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

            deleted_count = await delete_document_chunks(session, source_document_id=doc.id)
            # 동일 본문 재등록을 허용하기 위해 serving_op_rank=1, raw_body=NULL, serving_content_hash=NULL 툼스톤을 기록한다.
            await mark_source_document_deleted(
                session,
                doc=doc,
                source_version=event.source_version,
                op_rank=event.op_rank,
                event_id=event.event_id,
            )

        logger.info(
            "DELETE 처리 완료: %s:%s v%d (삭제=%d청크)",
            event.source_type,
            event.source_key,
            event.source_version,
            deleted_count,
            extra={
                "event": "delete_synced",
                "source_type": event.source_type,
                "source_key": event.source_key,
                "source_version": event.source_version,
                "deleted_count": deleted_count,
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
        # 서빙 축은 유지한 채 시도 축(last_attempt_*)에만 FAILED 또는 DEAD_LETTER를 기록한다.
        with suppress(SQLAlchemyError, PsycopgError, OSError, TimeoutError):
            async with self._session_factory() as session, session.begin():
                doc = await lock_or_create_source_document(
                    session,
                    source_type=event.source_type,
                    source_key=event.source_key,
                )
                await record_source_document_failure(
                    session,
                    doc=doc,
                    source_version=event.source_version,
                    op_rank=event.op_rank,
                    event_id=event.event_id,
                    error_code=error_code,
                    delivery_retry_count=ctx.retry_count,
                    will_dead_letter=ctx.will_dead_letter,
                    non_retryable=non_retryable,
                )

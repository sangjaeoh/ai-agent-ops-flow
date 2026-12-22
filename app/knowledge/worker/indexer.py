from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, cast

from psycopg import Error as PsycopgError
from sqlalchemy import CursorResult, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.knowledge.common.ml_client import EmbeddingsProtocol, MLServiceUnavailableError
from app.knowledge.common.tokenizer import tokenize_for_index
from app.knowledge.worker.chunker import TextChunk, chunk_document
from app.knowledge.worker.models import RagChunk, SourceSyncState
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

UPSERT_CHUNK_BATCH_SIZE = 32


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
    """CPU 집약적인 청킹과 Kiwi 형태소 토크나이징을 전용 스레드 풀에서 처리한다."""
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


def _logical_lock_key(event: KnowledgeSyncEvent) -> str:
    return f"knowledge:{event.source_type}:{event.source_key}"


class KnowledgeIndexer:
    """Atomic Swap, 삭제 툼스톤, 실패 격리 동기화 상태를 관리하는 단조 증가 이벤트 인덱서."""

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
        """`rag.index.upsert` 또는 `rag.index.delete` 큐에서 전달된 `KnowledgeSyncEvent` 1건을 처리한다."""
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
        """실패 예외를 표준 `SyncErrorCode`와 재시도 가능 여부로 분류해 상태를 기록하고 반환한다."""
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
        """임베딩 전 경량 점검. 커밋된 SYNCED 워터마크가 이벤트 버전 이상일 때만 건너뛴다."""
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(
                        SourceSyncState.last_source_version,
                        SourceSyncState.last_op_rank,
                    ).where(
                        SourceSyncState.source_type == event.source_type,
                        SourceSyncState.source_key == event.source_key,
                    )
                )
            ).one_or_none()
        if row is None:
            return False
        committed_order = (int(row.last_source_version), int(row.last_op_rank))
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
        """종료 경계 재큐잉 검사를 수행하며 청크를 마이크로 배치(기본 16건) 단위로 임베딩한다."""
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

    @staticmethod
    async def _lock_and_fetch_sync_state(
        session: AsyncSession,
        event: KnowledgeSyncEvent,
    ) -> tuple[int, int] | None:
        """문서 단위 advisory lock과 FOR UPDATE로 직렬화하고 현재 커밋 워터마크를 반환한다."""
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": _logical_lock_key(event)},
        )
        state_row = (
            await session.execute(
                select(
                    SourceSyncState.last_source_version,
                    SourceSyncState.last_op_rank,
                )
                .where(
                    SourceSyncState.source_type == event.source_type,
                    SourceSyncState.source_key == event.source_key,
                )
                .with_for_update()
            )
        ).one_or_none()
        if state_row is None:
            return None
        return int(state_row.last_source_version), int(state_row.last_op_rank)

    @staticmethod
    async def _deactivate_active_chunks(session: AsyncSession, event: KnowledgeSyncEvent) -> int:
        result = await session.execute(
            update(RagChunk)
            .where(
                RagChunk.source_type == event.source_type,
                RagChunk.source_key == event.source_key,
                RagChunk.is_active.is_(True),
            )
            .values(is_active=False)
        )
        return int(cast(CursorResult[Any], result).rowcount or 0)

    @staticmethod
    async def _upsert_rag_chunks(session: AsyncSession, chunk_rows: list[dict[str, Any]]) -> None:
        """32건 단위 청크 배치 UPSERT를 실행한다(생성 컬럼 `tsv_content`는 제외)."""
        for start in range(0, len(chunk_rows), UPSERT_CHUNK_BATCH_SIZE):
            batch = chunk_rows[start : start + UPSERT_CHUNK_BATCH_SIZE]
            insert_stmt = pg_insert(RagChunk).values(batch)
            upsert_stmt = insert_stmt.on_conflict_do_update(
                index_elements=["source_type", "source_key", "source_version", "chunk_index"],
                set_={
                    "source_record_id": insert_stmt.excluded.source_record_id,
                    "section_title": insert_stmt.excluded.section_title,
                    "content": insert_stmt.excluded.content,
                    "tokenized_content": insert_stmt.excluded.tokenized_content,
                    "embedding": insert_stmt.excluded.embedding,
                    "content_hash": insert_stmt.excluded.content_hash,
                    "is_active": True,
                    "metadata": insert_stmt.excluded.metadata,
                },
            )
            # 마지막 자투리 배치는 SQLAlchemy 컴파일 캐시 오염을 막기 위해 캐시를 우회한다.
            if len(batch) < UPSERT_CHUNK_BATCH_SIZE:
                await session.execute(upsert_stmt, execution_options={"compiled_cache": None})
            else:
                await session.execute(upsert_stmt)

    @staticmethod
    async def _upsert_synced_state(
        session: AsyncSession,
        event: KnowledgeSyncEvent,
        *,
        op_rank: int,
        content_hash: str | None,
    ) -> None:
        """커밋된 SYNCED 워터마크(또는 삭제 툼스톤)를 갱신한다."""
        state_insert = pg_insert(SourceSyncState).values(
            source_type=event.source_type,
            source_key=event.source_key,
            last_source_version=event.source_version,
            last_op_rank=op_rank,
            last_content_hash=content_hash,
            last_event_id=event.event_id,
            last_status=SyncStatus.SYNCED,
            last_error_code=None,
            retry_count=0,
            updated_at=func.now(),
        )
        await session.execute(
            state_insert.on_conflict_do_update(
                index_elements=["source_type", "source_key"],
                set_={
                    "last_source_version": state_insert.excluded.last_source_version,
                    "last_op_rank": op_rank,
                    "last_content_hash": content_hash,
                    "last_event_id": state_insert.excluded.last_event_id,
                    "last_status": SyncStatus.SYNCED,
                    "last_error_code": None,
                    "retry_count": 0,
                    "updated_at": func.now(),
                },
            )
        )

    async def _handle_upsert(self, event: KnowledgeSyncEvent) -> None:
        if event.payload is None:
            raise NonRetryableConsumerError(SyncErrorCode.INVALID_EVENT_PAYLOAD, "UPSERT event is missing payload.")

        # 1단계: 임베딩 전 경량 워터마크 확인 (content_hash만으로 단락 건너뛰기 금지)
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

        # 2단계: 청킹과 Kiwi 토크나이징을 전용 단일 스레드 CPU 풀에 오프로딩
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

        # 3단계: DB 트랜잭션 밖에서 마이크로 배치 임베딩 호출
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

        # 4단계: 짧은 직렬 쓰기 트랜잭션 (advisory lock + FOR UPDATE + 단조 버전 확인 + Atomic Swap)
        async with self._session_factory() as session, session.begin():
            committed_order = await self._lock_and_fetch_sync_state(session, event)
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

            await self._deactivate_active_chunks(session, event)
            if chunk_rows:
                await self._upsert_rag_chunks(session, chunk_rows)
            await self._upsert_synced_state(
                session,
                event,
                op_rank=event.op_rank,
                content_hash=doc_hash,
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
        """ML 호출이나 CPU 토크나이징 없이 DELETE 이벤트를 처리해 UPSERT 적체를 우회한다."""
        async with self._session_factory() as session, session.begin():
            committed_order = await self._lock_and_fetch_sync_state(session, event)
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

            deactivated_count = await self._deactivate_active_chunks(session, event)
            # last_op_rank=1, last_content_hash=NULL 툼스톤 기록 (동일 본문 재등록 허용)
            await self._upsert_synced_state(
                session,
                event,
                op_rank=1,
                content_hash=None,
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
        """커밋된 SYNCED 워터마크는 전진시키지 않은 채 FAILED·DEAD_LETTER 상태만 기록한다."""
        last_status = SyncStatus.DEAD_LETTER if (ctx.will_dead_letter or non_retryable) else SyncStatus.FAILED
        next_retry_count = ctx.retry_count + 1

        with suppress(SQLAlchemyError, PsycopgError, OSError, TimeoutError):
            async with self._session_factory() as session, session.begin():
                committed_order = await self._lock_and_fetch_sync_state(session, event)
                if committed_order is None:
                    # 첫 실패 시 (0, 0) 센티넬을 삽입해 재시도나 DLQ 재처리가 stale로 오판되지 않게 한다.
                    await session.execute(
                        insert(SourceSyncState).values(
                            source_type=event.source_type,
                            source_key=event.source_key,
                            last_source_version=0,
                            last_op_rank=0,
                            last_content_hash=None,
                            last_event_id=event.event_id,
                            last_status=last_status,
                            last_error_code=error_code,
                            retry_count=next_retry_count,
                            updated_at=func.now(),
                        )
                    )
                    return

                if (event.source_version, event.op_rank) > committed_order:
                    await session.execute(
                        update(SourceSyncState)
                        .where(
                            SourceSyncState.source_type == event.source_type,
                            SourceSyncState.source_key == event.source_key,
                        )
                        .values(
                            last_event_id=event.event_id,
                            last_status=last_status,
                            last_error_code=error_code,
                            retry_count=next_retry_count,
                            updated_at=func.now(),
                        )
                    )

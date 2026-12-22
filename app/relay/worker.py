from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import CursorResult, and_, case, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.shared.broker.protocol import EventPublisher
from app.shared.contracts.enums import OpType, OutboxStatus, SourceType
from app.shared.contracts.events import (
    EventPayload,
    EventPayloadTooLargeError,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.db.outbox import DomainOutbox
from app.shared.runtime.heartbeat import touch_heartbeat_file
from app.shared.runtime.logging import trace_id_var

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClaimedOutboxRow:
    id: int
    event_id: UUID
    source_type: str
    source_key: str
    source_record_id: int
    source_version: int
    op_type: str
    routing_key: str
    trace_id: str
    payload_json: dict[str, Any] | None
    content_hash: str | None
    retry_count: int
    max_retries: int
    lock_token: UUID
    created_at: datetime


class OutboxRelay:
    """Publisher Confirm과 TOAST 정리까지 처리하는 2단계 PostgreSQL Outbox Relay."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        publisher: EventPublisher,
        poll_interval_sec: float = 0.5,
        batch_size: int = 20,
        lease_timeout_sec: int = 60,
        backoff_min_sec: float = 1.0,
        backoff_max_sec: float = 15.0,
        heartbeat_path: str | None = "/tmp/relay.heartbeat",
    ) -> None:
        self._session_factory = session_factory
        self._publisher = publisher
        self._poll_interval_sec = max(0.05, poll_interval_sec)
        self._batch_size = max(1, batch_size)
        self._lease_timeout_sec = max(1, lease_timeout_sec)
        self._backoff_min_sec = max(0.0, backoff_min_sec)
        self._backoff_max_sec = max(self._backoff_min_sec, backoff_max_sec)
        self._heartbeat_path = Path(heartbeat_path) if heartbeat_path else None

        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.last_batch_had_broker_error: bool = False

    def request_stop(self) -> None:
        self._stop_event.set()

    def touch_heartbeat(self) -> None:
        """컨테이너 헬스체크용 하트비트 파일의 수정 시각을 갱신한다."""
        touch_heartbeat_file(self._heartbeat_path, label="릴레이")

    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run_forever(), name="outbox-relay")
        return self._task

    async def stop(self, *, drain_timeout_sec: float = 13.0) -> None:
        """종료 신호를 보내고 `drain_timeout_sec` 안에 진행 중인 발행 작업을 마무리한다."""
        self._stop_event.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=drain_timeout_sec)
        except TimeoutError:
            logger.warning("OutboxRelay가 %.1f초 안에 종료되지 않아 태스크를 강제 취소함", drain_timeout_sec)
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        finally:
            self._task = None

    async def _sleep_with_heartbeat(self, duration_sec: float) -> None:
        if duration_sec <= 0:
            return
        deadline = time.monotonic() + duration_sec
        while not self._stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            chunk = min(remaining, 5.0)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=chunk)
            self.touch_heartbeat()

    async def run_forever(self) -> None:
        """중단 신호가 올 때까지 지수 백오프(1초~15초)로 아웃박스 폴링 루프를 실행한다."""
        logger.info(
            "OutboxRelay 시작 (poll_interval=%.2fs, batch_size=%d, lease_timeout=%ds, backoff=%.1f..%.1fs)",
            self._poll_interval_sec,
            self._batch_size,
            self._lease_timeout_sec,
            self._backoff_min_sec,
            self._backoff_max_sec,
            extra={"event": "relay_started"},
        )
        consecutive_errors = 0
        self.touch_heartbeat()

        while not self._stop_event.is_set():
            self.touch_heartbeat()
            try:
                processed = await self.process_once()
                if self.last_batch_had_broker_error:
                    consecutive_errors += 1
                    sleep_sec = self._compute_loop_backoff(consecutive_errors)
                    await self._sleep_with_heartbeat(sleep_sec)
                else:
                    consecutive_errors = 0
                    if processed == 0:
                        await self._sleep_with_heartbeat(self._poll_interval_sec)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                sleep_sec = self._compute_loop_backoff(consecutive_errors)
                logger.exception(
                    "OutboxRelay 루프에서 예기치 않은 오류 발생 (연속=%d회, 백오프=%.1fs): %s",
                    consecutive_errors,
                    sleep_sec,
                    exc,
                    extra={"event": "relay_loop_error"},
                )
                await self._sleep_with_heartbeat(sleep_sec)

        logger.info("OutboxRelay 정상 종료", extra={"event": "relay_stopped"})

    def _compute_loop_backoff(self, consecutive_errors: int) -> float:
        if self._backoff_min_sec <= 0:
            return 0.0
        exponent = max(0, consecutive_errors - 1)
        return min(self._backoff_max_sec, self._backoff_min_sec * (2**exponent))

    async def drain_until_empty(self, *, max_batches: int = 100) -> int:
        """테스트·CLI용으로 현재 발행 가능한 아웃박스 행을 모두 순차 처리한다."""
        total = 0
        for _ in range(max_batches):
            count = await self.process_once()
            total += count
            if count == 0 or self.last_batch_had_broker_error:
                break
        return total

    async def process_once(self) -> int:
        """짧은 DB 트랜잭션으로 최대 `batch_size`건을 선점한 뒤 트랜잭션 밖에서 발행하고 상태를 확정한다."""
        self.last_batch_had_broker_error = False
        jobs = await self._claim_batch()
        if not jobs:
            return 0

        processed = 0
        for idx, job in enumerate(jobs):
            if self._stop_event.is_set():
                await self._release_unstarted_jobs(jobs[idx:])
                break

            trace_token = trace_id_var.set(job.trace_id)
            try:
                should_continue = await self._process_claimed_job(job, remaining_jobs=jobs[idx + 1 :])
                processed += 1
                if not should_continue:
                    break
            finally:
                trace_id_var.reset(trace_token)

        self.touch_heartbeat()
        return processed

    async def _process_claimed_job(
        self,
        job: ClaimedOutboxRow,
        *,
        remaining_jobs: list[ClaimedOutboxRow],
    ) -> bool:
        """선점한 아웃박스 1건을 검증·발행·확정한다. 브로커 장애로 배치를 중단해야 하면 False를 반환한다."""
        try:
            event = self._build_event(job)
            serialize_event_checked(event)
        except (EventPayloadTooLargeError, ValidationError, ValueError) as payload_exc:
            logger.error(
                "아웃박스 페이로드 검증 실패 (id=%d, event_id=%s); 즉시 DEAD_LETTER 전환: %s",
                job.id,
                job.event_id,
                payload_exc,
                extra={"event": "relay_payload_dead_letter", "outbox_id": job.id},
            )
            await self._mark_dead_letter(job, str(payload_exc))
            return True

        try:
            await self._publisher.publish(event)
        except EventPayloadTooLargeError as size_exc:
            logger.error(
                "아웃박스 이벤트가 발행 시점 200 KiB 초과 (id=%d, event_id=%s); 즉시 DEAD_LETTER 전환: %s",
                job.id,
                job.event_id,
                size_exc,
                extra={"event": "relay_payload_dead_letter", "outbox_id": job.id},
            )
            await self._mark_dead_letter(job, str(size_exc))
            return True
        except Exception as pub_exc:  # noqa: BLE001
            self.last_batch_had_broker_error = True
            logger.warning(
                "브로커 발행 실패 (outbox_id=%d, event_id=%s, retry=%d/%d): %s",
                job.id,
                job.event_id,
                job.retry_count + 1,
                job.max_retries,
                pub_exc,
                extra={"event": "relay_publish_failed", "outbox_id": job.id},
            )
            with suppress(Exception):
                await self._record_publish_failure(job, str(pub_exc))
            if remaining_jobs:
                with suppress(Exception):
                    await self._release_unstarted_jobs(remaining_jobs)
            return False

        try:
            marked = await self._mark_published(job)
            if not marked:
                logger.warning(
                    "PUBLISHED 확정 전 lock_token 상실 (outbox_id=%d, event_id=%s)",
                    job.id,
                    job.event_id,
                    extra={"event": "relay_lease_lost", "outbox_id": job.id},
                )
        except Exception:
            if remaining_jobs:
                with suppress(Exception):
                    await self._release_unstarted_jobs(remaining_jobs)
            raise

        return True

    @staticmethod
    def _build_event(job: ClaimedOutboxRow) -> KnowledgeSyncEvent:
        occurred_at = (
            job.created_at.astimezone(UTC) if job.created_at.tzinfo is not None else job.created_at.replace(tzinfo=UTC)
        )
        source_type = SourceType(job.source_type)
        op_type = OpType(job.op_type)
        if op_type == OpType.DELETE:
            return KnowledgeSyncEvent(
                event_id=job.event_id,
                source_type=source_type,
                source_key=job.source_key,
                source_record_id=job.source_record_id,
                source_version=job.source_version,
                op_type=OpType.DELETE,
                op_rank=1,
                content_hash=None,
                trace_id=job.trace_id,
                occurred_at=occurred_at,
                payload=None,
            )

        if job.payload_json is None:
            raise ValueError(f"UPSERT outbox row id={job.id} has NULL payload_json.")
        payload = EventPayload.model_validate(job.payload_json)
        return KnowledgeSyncEvent(
            event_id=job.event_id,
            source_type=source_type,
            source_key=job.source_key,
            source_record_id=job.source_record_id,
            source_version=job.source_version,
            op_type=OpType.UPSERT,
            op_rank=0,
            content_hash=job.content_hash,
            trace_id=job.trace_id,
            occurred_at=occurred_at,
            payload=payload,
        )

    async def _claim_batch(self) -> list[ClaimedOutboxRow]:
        lease_interval = func.make_interval(0, 0, 0, 0, 0, 0, self._lease_timeout_sec)

        async with self._session_factory() as session, session.begin():
            # 최대 재시도 횟수에 도달한 채 리스가 만료된 PUBLISHING 행을 DEAD_LETTER로 전환한다.
            expired_subq = (
                select(DomainOutbox.id)
                .where(
                    DomainOutbox.status == OutboxStatus.PUBLISHING,
                    DomainOutbox.locked_at < func.now() - lease_interval,
                    DomainOutbox.retry_count + 1 >= DomainOutbox.max_retries,
                )
                .order_by(DomainOutbox.id.asc())
                .with_for_update(skip_locked=True)
            )
            await session.execute(
                update(DomainOutbox)
                .where(DomainOutbox.id.in_(expired_subq))
                .values(
                    status=OutboxStatus.DEAD_LETTER,
                    retry_count=DomainOutbox.retry_count + 1,
                    lock_token=None,
                    locked_at=None,
                    last_error=func.coalesce(
                        DomainOutbox.last_error,
                        "Lease expired after maximum retries",
                    ),
                )
            )

            # 즉시 실행 가능한 PENDING 행과 리스가 만료된 복구 가능 PUBLISHING 행을 선점한다.
            claimable_cte = (
                select(DomainOutbox.id)
                .where(
                    or_(
                        and_(
                            DomainOutbox.status == OutboxStatus.PENDING,
                            DomainOutbox.next_retry_at <= func.now(),
                        ),
                        and_(
                            DomainOutbox.status == OutboxStatus.PUBLISHING,
                            DomainOutbox.locked_at < func.now() - lease_interval,
                            DomainOutbox.retry_count + 1 < DomainOutbox.max_retries,
                        ),
                    )
                )
                .order_by(DomainOutbox.next_retry_at.asc(), DomainOutbox.id.asc())
                .with_for_update(skip_locked=True)
                .limit(self._batch_size)
                .cte("claimable")
            )

            claim_stmt = (
                update(DomainOutbox)
                .where(DomainOutbox.id == claimable_cte.c.id)
                .values(
                    status=OutboxStatus.PUBLISHING,
                    retry_count=case(
                        (DomainOutbox.status == OutboxStatus.PUBLISHING, DomainOutbox.retry_count + 1),
                        else_=DomainOutbox.retry_count,
                    ),
                    lock_token=func.gen_random_uuid(),
                    locked_at=func.now(),
                )
                .returning(
                    DomainOutbox.id,
                    DomainOutbox.event_id,
                    DomainOutbox.source_type,
                    DomainOutbox.source_key,
                    DomainOutbox.source_record_id,
                    DomainOutbox.source_version,
                    DomainOutbox.op_type,
                    DomainOutbox.routing_key,
                    DomainOutbox.trace_id,
                    DomainOutbox.payload_json,
                    DomainOutbox.content_hash,
                    DomainOutbox.retry_count,
                    DomainOutbox.max_retries,
                    DomainOutbox.lock_token,
                    DomainOutbox.created_at,
                    DomainOutbox.next_retry_at,
                )
            )
            rows = list((await session.execute(claim_stmt)).mappings().all())

        rows.sort(key=lambda row: (row["next_retry_at"], int(row["id"])))
        return [
            ClaimedOutboxRow(
                id=int(row["id"]),
                event_id=row["event_id"],
                source_type=str(row["source_type"]),
                source_key=str(row["source_key"]),
                source_record_id=int(row["source_record_id"]),
                source_version=int(row["source_version"]),
                op_type=str(row["op_type"]),
                routing_key=str(row["routing_key"]),
                trace_id=str(row["trace_id"]),
                payload_json=dict(row["payload_json"]) if row["payload_json"] is not None else None,
                content_hash=str(row["content_hash"]) if row["content_hash"] is not None else None,
                retry_count=int(row["retry_count"]),
                max_retries=int(row["max_retries"]),
                lock_token=row["lock_token"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    async def _release_unstarted_jobs(self, jobs: list[ClaimedOutboxRow]) -> None:
        if not jobs:
            return
        pairs = [(job.id, job.lock_token) for job in jobs]
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(DomainOutbox)
                .where(
                    tuple_(DomainOutbox.id, DomainOutbox.lock_token).in_(pairs),
                    DomainOutbox.status == OutboxStatus.PUBLISHING,
                )
                .values(
                    status=OutboxStatus.PENDING,
                    lock_token=None,
                    locked_at=None,
                )
            )

    async def _mark_published(self, job: ClaimedOutboxRow) -> bool:
        """행을 PUBLISHED로 확정하고 PostgreSQL TOAST 비대화를 막기 위해 payload_json을 비운다."""
        async with self._session_factory() as session, session.begin():
            result = await session.execute(
                update(DomainOutbox)
                .where(
                    DomainOutbox.id == job.id,
                    DomainOutbox.status == OutboxStatus.PUBLISHING,
                    DomainOutbox.lock_token == job.lock_token,
                )
                .values(
                    status=OutboxStatus.PUBLISHED,
                    published_at=func.now(),
                    payload_json=None,
                    lock_token=None,
                    locked_at=None,
                    last_error=None,
                )
            )
            return int(cast(CursorResult[Any], result).rowcount or 0) == 1

    async def _mark_dead_letter(self, job: ClaimedOutboxRow, error_message: str) -> None:
        truncated_err = error_message[:2000]
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(DomainOutbox)
                .where(
                    DomainOutbox.id == job.id,
                    DomainOutbox.status == OutboxStatus.PUBLISHING,
                    DomainOutbox.lock_token == job.lock_token,
                )
                .values(
                    status=OutboxStatus.DEAD_LETTER,
                    lock_token=None,
                    locked_at=None,
                    last_error=truncated_err,
                )
            )

    async def _record_publish_failure(self, job: ClaimedOutboxRow, error_message: str) -> None:
        next_retry = job.retry_count + 1
        truncated_err = error_message[:2000]

        async with self._session_factory() as session, session.begin():
            if next_retry >= job.max_retries:
                await session.execute(
                    update(DomainOutbox)
                    .where(
                        DomainOutbox.id == job.id,
                        DomainOutbox.status == OutboxStatus.PUBLISHING,
                        DomainOutbox.lock_token == job.lock_token,
                    )
                    .values(
                        status=OutboxStatus.DEAD_LETTER,
                        retry_count=next_retry,
                        lock_token=None,
                        locked_at=None,
                        last_error=truncated_err,
                    )
                )
            else:
                backoff_secs = min(
                    self._backoff_max_sec,
                    self._backoff_min_sec * (2**job.retry_count),
                )
                await session.execute(
                    update(DomainOutbox)
                    .where(
                        DomainOutbox.id == job.id,
                        DomainOutbox.status == OutboxStatus.PUBLISHING,
                        DomainOutbox.lock_token == job.lock_token,
                    )
                    .values(
                        status=OutboxStatus.PENDING,
                        retry_count=next_retry,
                        lock_token=None,
                        locked_at=None,
                        next_retry_at=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, backoff_secs),
                        last_error=truncated_err,
                    )
                )

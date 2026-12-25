from __future__ import annotations

import asyncio
import logging
import math
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ops.worker.repository import (
    ClaimedOutboxRow,
    DeadLetteredOutboxRow,
    claim_outbox_batch,
    mark_outbox_dead_letter,
    mark_outbox_published,
    release_claimed_rows,
    schedule_outbox_retry,
)
from app.shared.broker.protocol import EventPublisher
from app.shared.contracts.enums import OpType, SourceType
from app.shared.contracts.events import (
    EventPayload,
    EventPayloadTooLargeError,
    KnowledgeSyncEvent,
    serialize_event_checked,
)
from app.shared.runtime.heartbeat import touch_heartbeat_file
from app.shared.runtime.logging import trace_id_var

logger = logging.getLogger(__name__)

MAX_OUTBOX_ERROR_CHARS = 2000


@dataclass(frozen=True, slots=True)
class OutboxFailureDecision:
    dead_letter: bool
    next_retry_count: int
    backoff_sec: float | None
    truncated_error: str


def compute_exponential_backoff(*, attempt_index: int, min_sec: float, max_sec: float) -> float:
    if not (math.isfinite(min_sec) and math.isfinite(max_sec)):
        raise ValueError("Backoff bounds must be finite numbers.")
    if min_sec <= 0.0 or max_sec <= 0.0:
        return 0.0
    if min_sec >= max_sec:
        return float(max_sec)
    exponent = max(0, attempt_index)
    try:
        scaled = math.ldexp(min_sec, exponent)
    except OverflowError:
        return float(max_sec)
    return float(min(max_sec, scaled))


def decide_outbox_publish_failure(
    *,
    retry_count: int,
    max_retries: int,
    error_message: str,
    backoff_min_sec: float,
    backoff_max_sec: float,
) -> OutboxFailureDecision:
    next_retry = retry_count + 1
    truncated_error = error_message.strip()[:MAX_OUTBOX_ERROR_CHARS]
    if next_retry >= max_retries:
        return OutboxFailureDecision(
            dead_letter=True,
            next_retry_count=next_retry,
            backoff_sec=None,
            truncated_error=truncated_error,
        )
    backoff_sec = compute_exponential_backoff(
        attempt_index=retry_count,
        min_sec=backoff_min_sec,
        max_sec=backoff_max_sec,
    )
    return OutboxFailureDecision(
        dead_letter=False,
        next_retry_count=next_retry,
        backoff_sec=backoff_sec,
        truncated_error=truncated_error,
    )


def build_sync_event_from_outbox(job: ClaimedOutboxRow) -> KnowledgeSyncEvent:
    occurred_at = (
        job.created_at.astimezone(UTC) if job.created_at.tzinfo is not None else job.created_at.replace(tzinfo=UTC)
    )
    source_type = SourceType(job.source_type)
    op_type = OpType(job.op_type)
    if op_type == OpType.DELETE:
        return KnowledgeSyncEvent(
            event_id=job.id,
            source_type=source_type,
            source_key=job.source_key,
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
        event_id=job.id,
        source_type=source_type,
        source_key=job.source_key,
        source_version=job.source_version,
        op_type=OpType.UPSERT,
        op_rank=0,
        content_hash=job.content_hash,
        trace_id=job.trace_id,
        occurred_at=occurred_at,
        payload=payload,
    )


def _format_error_message(exc: Exception) -> str:
    msg = str(exc).strip()
    return msg if msg else type(exc).__name__


class OutboxRelay:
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
        touch_heartbeat_file(self._heartbeat_path, label="릴레이")

    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run_forever(), name="outbox-relay")
        return self._task

    async def stop(self, *, drain_timeout_sec: float = 13.0) -> None:
        self._stop_event.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=drain_timeout_sec)
        except TimeoutError:
            logger.warning(
                "OutboxRelay가 %.1f초 안에 종료되지 않아 태스크를 강제 취소함",
                drain_timeout_sec,
                extra={"event": "relay_stop_timeout"},
            )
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
        return compute_exponential_backoff(
            attempt_index=consecutive_errors - 1,
            min_sec=self._backoff_min_sec,
            max_sec=self._backoff_max_sec,
        )

    async def drain_until_empty(self, *, max_batches: int = 100) -> int:
        total = 0
        for _ in range(max_batches):
            count = await self.process_once()
            total += count
            if count == 0 or self.last_batch_had_broker_error:
                break
        return total

    async def process_once(self) -> int:
        # DB 트랜잭션 안에서 배치만 선점하고, 브로커 발행은 트랜잭션 밖에서 처리한다.
        self.last_batch_had_broker_error = False
        jobs, dead_lettered = await self._claim_batch()
        for row in dead_lettered:
            logger.error(
                "아웃박스 리스 만료 한도 초과로 DEAD_LETTER 전환 (outbox_id=%s, source=%s:%s, trace_id=%s): %s",
                row.id,
                row.source_type,
                row.source_key,
                row.trace_id,
                row.last_error,
                extra={
                    "event": "relay_lease_expired_dead_letter",
                    "outbox_id": str(row.id),
                    "source_type": row.source_type,
                    "source_key": row.source_key,
                    "trace_id": row.trace_id,
                    "last_error": row.last_error,
                },
            )

        if not jobs and not dead_lettered:
            return 0

        processed = len(dead_lettered)
        for idx, job in enumerate(jobs):
            if self._stop_event.is_set():
                await self._safe_release_unstarted_jobs(jobs[idx:])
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

    async def _safe_record_publish_failure(self, job: ClaimedOutboxRow, error_message: str) -> None:
        try:
            await self._record_publish_failure(job, error_message)
        except Exception:
            logger.exception(
                "브로커 발행 실패 상태 DB 기록 실패 (outbox_id=%s)",
                job.id,
                extra={"event": "relay_record_failure_db_error", "outbox_id": str(job.id)},
            )

    async def _safe_release_unstarted_jobs(self, remaining_jobs: list[ClaimedOutboxRow]) -> None:
        if not remaining_jobs:
            return
        try:
            await self._release_unstarted_jobs(remaining_jobs)
        except Exception:
            logger.exception(
                "미착수 아웃박스 배치 반납 실패 (count=%d)",
                len(remaining_jobs),
                extra={"event": "relay_release_jobs_db_error", "count": len(remaining_jobs)},
            )

    async def _mark_dead_letter_or_release(
        self,
        job: ClaimedOutboxRow,
        error_message: str,
        *,
        remaining_jobs: list[ClaimedOutboxRow],
    ) -> None:
        try:
            await self._mark_dead_letter(job, error_message)
        except Exception:
            await self._safe_release_unstarted_jobs(remaining_jobs)
            raise

    async def _process_claimed_job(
        self,
        job: ClaimedOutboxRow,
        *,
        remaining_jobs: list[ClaimedOutboxRow],
    ) -> bool:
        # 브로커 장애로 배치를 중단해야 하면 False를 반환한다.
        try:
            event = build_sync_event_from_outbox(job)
            serialize_event_checked(event)
        except (EventPayloadTooLargeError, ValidationError, ValueError) as payload_exc:
            err_msg = _format_error_message(payload_exc)
            logger.error(
                "아웃박스 페이로드 검증 실패 (outbox_id=%s); 즉시 DEAD_LETTER 전환: %s",
                job.id,
                err_msg,
                extra={"event": "relay_payload_dead_letter", "outbox_id": str(job.id)},
            )
            await self._mark_dead_letter_or_release(job, err_msg, remaining_jobs=remaining_jobs)
            return True

        try:
            await self._publisher.publish(event)
        except EventPayloadTooLargeError as size_exc:
            err_msg = _format_error_message(size_exc)
            logger.error(
                "아웃박스 이벤트가 발행 시점 200 KiB 초과 (outbox_id=%s); 즉시 DEAD_LETTER 전환: %s",
                job.id,
                err_msg,
                extra={"event": "relay_payload_dead_letter", "outbox_id": str(job.id)},
            )
            await self._mark_dead_letter_or_release(job, err_msg, remaining_jobs=remaining_jobs)
            return True
        except Exception as pub_exc:  # noqa: BLE001 - 브로커 발행 실패를 아웃박스 재시도로 격리
            self.last_batch_had_broker_error = True
            err_msg = _format_error_message(pub_exc)
            logger.warning(
                "브로커 발행 실패 (outbox_id=%s, retry=%d/%d): %s",
                job.id,
                job.retry_count + 1,
                job.max_retries,
                err_msg,
                extra={"event": "relay_publish_failed", "outbox_id": str(job.id)},
            )
            # WHY: 한쪽 DB 오류가 나머지 미착수 배치 반납을 막지 않도록 독립 격리한다.
            await self._safe_record_publish_failure(job, err_msg)
            await self._safe_release_unstarted_jobs(remaining_jobs)
            return False

        try:
            marked = await self._mark_published(job)
            if not marked:
                logger.warning(
                    "PUBLISHED 확정 전 lock_token 상실 (outbox_id=%s)",
                    job.id,
                    extra={"event": "relay_lease_lost", "outbox_id": str(job.id)},
                )
        except Exception:
            await self._safe_release_unstarted_jobs(remaining_jobs)
            raise

        return True

    async def _claim_batch(self) -> tuple[list[ClaimedOutboxRow], list[DeadLetteredOutboxRow]]:
        async with self._session_factory() as session, session.begin():
            return await claim_outbox_batch(
                session,
                batch_size=self._batch_size,
                lease_timeout_sec=self._lease_timeout_sec,
            )

    async def _release_unstarted_jobs(self, jobs: list[ClaimedOutboxRow]) -> None:
        if not jobs:
            return
        pairs = [(job.id, job.lock_token) for job in jobs]
        async with self._session_factory() as session, session.begin():
            await release_claimed_rows(session, pairs)

    async def _mark_published(self, job: ClaimedOutboxRow) -> bool:
        async with self._session_factory() as session, session.begin():
            return await mark_outbox_published(
                session,
                outbox_id=job.id,
                lock_token=job.lock_token,
            )

    async def _mark_dead_letter(self, job: ClaimedOutboxRow, error_message: str) -> None:
        truncated_err = error_message.strip()[:MAX_OUTBOX_ERROR_CHARS]
        async with self._session_factory() as session, session.begin():
            await mark_outbox_dead_letter(
                session,
                outbox_id=job.id,
                lock_token=job.lock_token,
                last_error=truncated_err,
            )

    async def _record_publish_failure(self, job: ClaimedOutboxRow, error_message: str) -> None:
        decision = decide_outbox_publish_failure(
            retry_count=job.retry_count,
            max_retries=job.max_retries,
            error_message=error_message,
            backoff_min_sec=self._backoff_min_sec,
            backoff_max_sec=self._backoff_max_sec,
        )

        async with self._session_factory() as session, session.begin():
            if decision.dead_letter:
                await mark_outbox_dead_letter(
                    session,
                    outbox_id=job.id,
                    lock_token=job.lock_token,
                    last_error=decision.truncated_error,
                    retry_count=decision.next_retry_count,
                )
            else:
                await schedule_outbox_retry(
                    session,
                    outbox_id=job.id,
                    lock_token=job.lock_token,
                    next_retry_count=decision.next_retry_count,
                    backoff_sec=decision.backoff_sec if decision.backoff_sec is not None else 0.0,
                    last_error=decision.truncated_error,
                )

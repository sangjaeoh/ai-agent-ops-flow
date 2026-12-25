from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from psycopg import OperationalError as PsycopgOperationalError
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError

from app.knowledge.common.ml_client import MLServiceUnavailableError
from app.knowledge.worker.repository import (
    FailureAttemptUpdate,
    decide_failure_attempt_update,
    is_stale_for_serving,
)
from app.knowledge.worker.service import (
    build_canonical_document,
    classify_indexing_error,
)
from app.ops.worker.repository import ClaimedOutboxRow
from app.ops.worker.service import (
    MAX_OUTBOX_ERROR_CHARS,
    build_sync_event_from_outbox,
    compute_exponential_backoff,
    decide_outbox_publish_failure,
)
from app.shared.broker.protocol import (
    QUEUE_DELETE,
    QUEUE_DELETE_RETRY,
    QUEUE_DLQ,
    QUEUE_UPSERT,
    QUEUE_UPSERT_RETRY,
    DeliveryContext,
    NonRetryableConsumerError,
    RequeueMessageError,
    RetryableConsumerError,
)
from app.shared.broker.rabbitmq import (
    ConsumerRequeueDecision,
    ConsumerRouteDecision,
    _decode_header_str,
    _parse_retry_count,
    decide_consumer_failure_action,
)
from app.shared.contracts.content import compute_content_hash
from app.shared.contracts.enums import OpType, SourceType, SyncErrorCode, SyncStatus
from app.shared.contracts.events import EventMetadata, EventPayload, KnowledgeSyncEvent
from app.shared.contracts.ids import new_uuidv7


class TestKnowledgeWorkerSyncRules:
    def test_is_stale_for_serving_respects_version_and_op_rank_ordering(self) -> None:
        assert is_stale_for_serving((1, 0), None) is False
        assert is_stale_for_serving((1, 0), (1, 0)) is True
        assert is_stale_for_serving((1, 1), (1, 0)) is False
        assert is_stale_for_serving((1, 0), (1, 1)) is True
        assert is_stale_for_serving((2, 0), (1, 1)) is False

    def test_decide_failure_attempt_update_enforces_dual_axis_and_sticky_dead_letter(self) -> None:
        # Stale vs serving watermark -> ignored
        assert (
            decide_failure_attempt_update(
                incoming=(1, 0),
                serving=(1, 0),
                last_attempt=(1, 0),
                current_attempt_status=SyncStatus.SYNCED,
                current_retry_count=0,
                delivery_retry_count=0,
                will_dead_letter=False,
                non_retryable=False,
            )
            is None
        )

        # Older than latest recorded attempt -> ignored
        assert (
            decide_failure_attempt_update(
                incoming=(2, 0),
                serving=(1, 0),
                last_attempt=(3, 0),
                current_attempt_status=SyncStatus.FAILED,
                current_retry_count=4,
                delivery_retry_count=0,
                will_dead_letter=False,
                non_retryable=False,
            )
            is None
        )

        # Newer attempt does NOT inherit previous attempt's retry_count
        newer = decide_failure_attempt_update(
            incoming=(3, 0),
            serving=(1, 0),
            last_attempt=(2, 0),
            current_attempt_status=SyncStatus.DEAD_LETTER,
            current_retry_count=5,
            delivery_retry_count=0,
            will_dead_letter=False,
            non_retryable=False,
        )
        assert newer == FailureAttemptUpdate(
            effective_status=SyncStatus.FAILED,
            retry_count=1,
            preserve_max_retry=False,
        )

        # Same attempt: existing DEAD_LETTER is sticky and retry_count never regresses
        sticky = decide_failure_attempt_update(
            incoming=(3, 0),
            serving=(1, 0),
            last_attempt=(3, 0),
            current_attempt_status=SyncStatus.DEAD_LETTER,
            current_retry_count=5,
            delivery_retry_count=1,
            will_dead_letter=False,
            non_retryable=False,
        )
        assert sticky == FailureAttemptUpdate(
            effective_status=SyncStatus.DEAD_LETTER,
            retry_count=5,
            preserve_max_retry=True,
        )

        # Non-retryable or will_dead_letter transitions directly to DEAD_LETTER
        non_retry = decide_failure_attempt_update(
            incoming=(4, 0),
            serving=(1, 0),
            last_attempt=(3, 0),
            current_attempt_status=SyncStatus.FAILED,
            current_retry_count=2,
            delivery_retry_count=-3,
            will_dead_letter=False,
            non_retryable=True,
        )
        assert non_retry == FailureAttemptUpdate(
            effective_status=SyncStatus.DEAD_LETTER,
            retry_count=1,
            preserve_max_retry=False,
        )

        exhausted = decide_failure_attempt_update(
            incoming=(4, 0),
            serving=(1, 0),
            last_attempt=(4, 0),
            current_attempt_status=SyncStatus.FAILED,
            current_retry_count=3,
            delivery_retry_count=4,
            will_dead_letter=True,
            non_retryable=False,
        )
        assert exhausted == FailureAttemptUpdate(
            effective_status=SyncStatus.DEAD_LETTER,
            retry_count=5,
            preserve_max_retry=True,
        )

    def test_classify_indexing_error_maps_all_exception_classes_and_rejects_requeue(self) -> None:
        with pytest.raises(RequeueMessageError, match="shutting down"):
            classify_indexing_error(RequeueMessageError("shutting down"))

        non_retry_exc = NonRetryableConsumerError("CUSTOM_BAD_DATA", "bad payload")
        non_retry_decision = classify_indexing_error(non_retry_exc)
        assert non_retry_decision.error_code == "CUSTOM_BAD_DATA"
        assert non_retry_decision.non_retryable is True
        assert non_retry_decision.translated is non_retry_exc

        retry_exc = RetryableConsumerError("CUSTOM_TEMP", "temporary")
        retry_decision = classify_indexing_error(retry_exc)
        assert retry_decision.error_code == "CUSTOM_TEMP"
        assert retry_decision.non_retryable is False
        assert retry_decision.translated is retry_exc

        ml_decision = classify_indexing_error(MLServiceUnavailableError("embed down"))
        assert ml_decision.error_code == SyncErrorCode.ML_SERVICE_UNAVAILABLE
        assert ml_decision.non_retryable is False
        assert isinstance(ml_decision.translated, RetryableConsumerError)

        sa_decision = classify_indexing_error(SQLAlchemyOperationalError("SELECT 1", {}, Exception("db down")))
        assert sa_decision.error_code == SyncErrorCode.DB_ERROR
        assert sa_decision.non_retryable is False
        assert isinstance(sa_decision.translated, RetryableConsumerError)

        pg_decision = classify_indexing_error(PsycopgOperationalError("pg closed"))
        assert pg_decision.error_code == SyncErrorCode.DB_ERROR
        assert pg_decision.non_retryable is False
        assert isinstance(pg_decision.translated, RetryableConsumerError)

        val_decision = classify_indexing_error(ValueError("bad value"))
        assert val_decision.error_code == SyncErrorCode.INVALID_EVENT_PAYLOAD
        assert val_decision.non_retryable is True
        assert isinstance(val_decision.translated, NonRetryableConsumerError)

        unknown_decision = classify_indexing_error(RuntimeError("unexpected"))
        assert unknown_decision.error_code == SyncErrorCode.WORKER_ERROR
        assert unknown_decision.non_retryable is False
        assert isinstance(unknown_decision.translated, RetryableConsumerError)

    def test_build_canonical_document_normalizes_board_post_policy_and_rejects_missing_fields(self) -> None:
        board_event = KnowledgeSyncEvent(
            source_type=SourceType.BOARD_POST,
            source_key=str(new_uuidv7()),
            source_version=1,
            op_type=OpType.UPSERT,
            op_rank=0,
            content_hash="a" * 64,
            trace_id="0" * 32,
            payload=EventPayload(
                title="점검 안내",
                body="오후 6시 점검",
                metadata=EventMetadata(dept_code="   ", department_name=" 총무팀 ", category=" NOTICE "),
            ),
        )
        board_doc = build_canonical_document(board_event)
        assert board_doc.canonical_text == "점검 안내\n[총무팀/NOTICE]\n오후 6시 점검"
        assert board_doc.metadata == {"dept_code": None, "department_name": "총무팀", "category": "NOTICE"}
        assert board_doc.content_hash == "a" * 64

        missing_dept = board_event.model_copy(
            update={
                "payload": EventPayload(
                    title="제목",
                    body="본문",
                    metadata=EventMetadata(department_name="   ", category="NOTICE"),
                )
            }
        )
        with pytest.raises(NonRetryableConsumerError) as dept_err:
            build_canonical_document(missing_dept)
        assert dept_err.value.error_code == SyncErrorCode.INVALID_EVENT_PAYLOAD

        missing_cat = board_event.model_copy(
            update={
                "payload": EventPayload(
                    title="제목",
                    body="본문",
                    metadata=EventMetadata(department_name="총무팀", category=""),
                )
            }
        )
        with pytest.raises(NonRetryableConsumerError) as cat_err:
            build_canonical_document(missing_cat)
        assert cat_err.value.error_code == SyncErrorCode.INVALID_EVENT_PAYLOAD

        # Policy doc falls back to source_key when doc_code is blank, and computes hash when absent
        policy_no_hash = KnowledgeSyncEvent.model_construct(
            event_id=new_uuidv7(),
            source_type=SourceType.POLICY_DOC,
            source_key="POL-EXPENSE",
            source_version=2,
            op_type=OpType.UPSERT,
            op_rank=0,
            content_hash=None,
            trace_id="b" * 32,
            payload=EventPayload(
                title="경비 규정",
                body="제1조 경비",
                metadata=EventMetadata(doc_code="  ", effective_date="2026-01-01"),
            ),
        )
        policy_doc = build_canonical_document(policy_no_hash)
        assert policy_doc.canonical_text == "제1조 경비"
        assert policy_doc.metadata == {"doc_code": "POL-EXPENSE", "effective_date": "2026-01-01"}
        assert policy_doc.content_hash == compute_content_hash("제1조 경비")

        missing_payload = KnowledgeSyncEvent.model_construct(
            event_id=new_uuidv7(),
            source_type=SourceType.POLICY_DOC,
            source_key="POL-EXPENSE",
            source_version=1,
            op_type=OpType.UPSERT,
            op_rank=0,
            content_hash="c" * 64,
            trace_id="c" * 32,
            payload=None,
        )
        with pytest.raises(NonRetryableConsumerError) as payload_err:
            build_canonical_document(missing_payload)
        assert payload_err.value.error_code == SyncErrorCode.INVALID_EVENT_PAYLOAD


class TestOutboxRelayAndRabbitMQBrokerRules:
    def test_compute_exponential_backoff_progresses_caps_and_prevents_overflow(self) -> None:
        assert compute_exponential_backoff(attempt_index=-5, min_sec=1.0, max_sec=15.0) == 1.0
        assert compute_exponential_backoff(attempt_index=0, min_sec=1.0, max_sec=15.0) == 1.0
        assert compute_exponential_backoff(attempt_index=1, min_sec=1.0, max_sec=15.0) == 2.0
        assert compute_exponential_backoff(attempt_index=3, min_sec=1.0, max_sec=15.0) == 8.0
        assert compute_exponential_backoff(attempt_index=4, min_sec=1.0, max_sec=15.0) == 15.0
        assert compute_exponential_backoff(attempt_index=10_000_000, min_sec=1.0, max_sec=15.0) == 15.0

        assert compute_exponential_backoff(attempt_index=2, min_sec=0.0, max_sec=15.0) == 0.0
        assert compute_exponential_backoff(attempt_index=2, min_sec=-1.0, max_sec=15.0) == 0.0
        assert compute_exponential_backoff(attempt_index=2, min_sec=1.0, max_sec=0.0) == 0.0
        assert compute_exponential_backoff(attempt_index=0, min_sec=20.0, max_sec=15.0) == 15.0

        with pytest.raises(ValueError, match="finite"):
            compute_exponential_backoff(attempt_index=0, min_sec=float("nan"), max_sec=15.0)
        with pytest.raises(ValueError, match="finite"):
            compute_exponential_backoff(attempt_index=0, min_sec=1.0, max_sec=float("inf"))

    def test_decide_outbox_publish_failure_schedules_retry_or_dead_letters_with_truncation(self) -> None:
        padded_long_error = "   " + ("E" * (MAX_OUTBOX_ERROR_CHARS + 250))

        retry_decision = decide_outbox_publish_failure(
            retry_count=2,
            max_retries=5,
            error_message=padded_long_error,
            backoff_min_sec=1.0,
            backoff_max_sec=15.0,
        )
        assert retry_decision.dead_letter is False
        assert retry_decision.next_retry_count == 3
        assert retry_decision.backoff_sec == 4.0
        assert len(retry_decision.truncated_error) == MAX_OUTBOX_ERROR_CHARS
        assert retry_decision.truncated_error.startswith("EEE")

        dlq_decision = decide_outbox_publish_failure(
            retry_count=4,
            max_retries=5,
            error_message="  broker down  ",
            backoff_min_sec=1.0,
            backoff_max_sec=15.0,
        )
        assert dlq_decision.dead_letter is True
        assert dlq_decision.next_retry_count == 5
        assert dlq_decision.backoff_sec is None
        assert dlq_decision.truncated_error == "broker down"

    def test_build_sync_event_from_outbox_handles_utc_upsert_delete_and_null_payload(self) -> None:
        kst = timezone(timedelta(hours=9))
        upsert_row = ClaimedOutboxRow(
            id=new_uuidv7(),
            source_type=SourceType.POLICY_DOC,
            source_key="POL-LEAVE",
            source_version=3,
            op_type=OpType.UPSERT,
            trace_id="d" * 32,
            payload_json={
                "title": "휴가 규정",
                "body": "연차 15일",
                "metadata": {"doc_code": "POL-LEAVE", "effective_date": "2026-01-01"},
            },
            content_hash="e" * 64,
            retry_count=0,
            max_retries=5,
            lock_token=new_uuidv7(),
            created_at=datetime(2026, 1, 1, 9, 0, 0, tzinfo=kst),
        )
        upsert_event = build_sync_event_from_outbox(upsert_row)
        assert upsert_event.op_type == OpType.UPSERT
        assert upsert_event.op_rank == 0
        assert upsert_event.occurred_at == datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        assert upsert_event.payload is not None and upsert_event.payload.title == "휴가 규정"

        delete_row = ClaimedOutboxRow(
            id=new_uuidv7(),
            source_type=SourceType.BOARD_POST,
            source_key=str(new_uuidv7()),
            source_version=2,
            op_type=OpType.DELETE,
            trace_id="f" * 32,
            payload_json=None,
            content_hash=None,
            retry_count=1,
            max_retries=5,
            lock_token=new_uuidv7(),
            created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC).replace(tzinfo=None),
        )
        delete_event = build_sync_event_from_outbox(delete_row)
        assert delete_event.op_type == OpType.DELETE
        assert delete_event.op_rank == 1
        assert delete_event.payload is None
        assert delete_event.content_hash is None
        assert delete_event.occurred_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

        broken_upsert = ClaimedOutboxRow(
            id=new_uuidv7(),
            source_type=SourceType.POLICY_DOC,
            source_key="POL-LEAVE",
            source_version=4,
            op_type=OpType.UPSERT,
            trace_id="1" * 32,
            payload_json=None,
            content_hash="2" * 64,
            retry_count=0,
            max_retries=5,
            lock_token=new_uuidv7(),
            created_at=datetime(2026, 1, 2, 0, 0, 0, tzinfo=UTC),
        )
        with pytest.raises(ValueError, match="NULL payload_json"):
            build_sync_event_from_outbox(broken_upsert)

    def test_decide_consumer_failure_action_routes_requeue_retry_dlq_and_header_helpers(self) -> None:
        upsert_ctx = DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=1, max_retries=4)
        delete_ctx = DeliveryContext(queue_name=QUEUE_DELETE, retry_count=1, max_retries=4)
        exhausted_ctx = DeliveryContext(queue_name=QUEUE_UPSERT, retry_count=4, max_retries=4)

        requeue = decide_consumer_failure_action(RequeueMessageError("drain"), upsert_ctx)
        assert isinstance(requeue, ConsumerRequeueDecision)
        assert requeue.detail == "drain"

        non_retry = decide_consumer_failure_action(
            NonRetryableConsumerError(SyncErrorCode.INVALID_EVENT_PAYLOAD, "bad"),
            upsert_ctx,
        )
        assert non_retry == ConsumerRouteDecision(
            reason="non_retryable",
            target_queue=QUEUE_DLQ,
            error_code=SyncErrorCode.INVALID_EVENT_PAYLOAD,
            detail="bad",
        )

        retry_upsert = decide_consumer_failure_action(
            RetryableConsumerError(SyncErrorCode.DB_ERROR, "timeout"),
            upsert_ctx,
        )
        assert retry_upsert == ConsumerRouteDecision(
            reason="retryable",
            target_queue=QUEUE_UPSERT_RETRY,
            error_code=SyncErrorCode.DB_ERROR,
            detail="timeout",
        )

        retry_delete = decide_consumer_failure_action(
            RetryableConsumerError(SyncErrorCode.DB_ERROR, "timeout"),
            delete_ctx,
        )
        assert retry_delete.target_queue == QUEUE_DELETE_RETRY

        retry_exhausted = decide_consumer_failure_action(
            RetryableConsumerError(SyncErrorCode.ML_SERVICE_UNAVAILABLE, "down"),
            exhausted_ctx,
        )
        assert retry_exhausted == ConsumerRouteDecision(
            reason="retryable",
            target_queue=QUEUE_DLQ,
            error_code=SyncErrorCode.ML_SERVICE_UNAVAILABLE,
            detail="down",
        )

        unexpected_retry = decide_consumer_failure_action(RuntimeError("boom"), upsert_ctx)
        assert unexpected_retry == ConsumerRouteDecision(
            reason="unexpected",
            target_queue=QUEUE_UPSERT_RETRY,
            error_code=SyncErrorCode.WORKER_ERROR.value,
            detail="boom",
        )

        unexpected_dlq = decide_consumer_failure_action(RuntimeError("boom"), exhausted_ctx)
        assert unexpected_dlq == ConsumerRouteDecision(
            reason="unexpected",
            target_queue=QUEUE_DLQ,
            error_code=SyncErrorCode.WORKER_ERROR.value,
            detail="boom",
        )

        with pytest.raises(ValueError, match="Unsupported main consumption queue"):
            decide_consumer_failure_action(
                RuntimeError("boom"),
                DeliveryContext(queue_name="rag.index.unknown", retry_count=0, max_retries=4),
            )

        assert _parse_retry_count(True) == 0
        assert _parse_retry_count(-2) == 0
        assert _parse_retry_count("3") == 3
        assert _parse_retry_count("bad") == 0
        assert _decode_header_str(None, "fallback") == "fallback"
        assert _decode_header_str(b"  trace-1  ", "") == "trace-1"
        assert _decode_header_str("   ", "default") == "default"

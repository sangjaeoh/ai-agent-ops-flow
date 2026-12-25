from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ops_outbox_publisher.repository import ClaimedOutboxRow
from ops_outbox_publisher.service import (
    MAX_OUTBOX_ERROR_CHARS,
    build_sync_event_from_outbox,
    compute_exponential_backoff,
    decide_outbox_publish_failure,
)
from shared.contracts.enums import OpType, SourceType
from shared.contracts.ids import new_uuidv7


class TestOutboxPublisherRules:
    def test_exponential_backoff_caps_at_maximum(self) -> None:
        assert compute_exponential_backoff(attempt_index=0, min_sec=1.0, max_sec=15.0) == 1.0
        assert compute_exponential_backoff(attempt_index=2, min_sec=1.0, max_sec=15.0) == 4.0
        assert compute_exponential_backoff(attempt_index=10, min_sec=1.0, max_sec=15.0) == 15.0

    def test_publish_failure_transitions_to_dead_letter_at_max_retries(self) -> None:
        retry_decision = decide_outbox_publish_failure(
            retry_count=1,
            max_retries=5,
            backoff_min_sec=1.0,
            backoff_max_sec=15.0,
            error_message="x" * (MAX_OUTBOX_ERROR_CHARS + 50),
        )
        assert retry_decision.dead_letter is False
        assert retry_decision.next_retry_count == 2
        assert len(retry_decision.truncated_error) <= MAX_OUTBOX_ERROR_CHARS

        dlq_decision = decide_outbox_publish_failure(
            retry_count=4,
            max_retries=5,
            backoff_min_sec=1.0,
            backoff_max_sec=15.0,
            error_message="broker down",
        )
        assert dlq_decision.dead_letter is True
        assert dlq_decision.next_retry_count == 5

    def test_build_sync_event_rejects_upsert_without_payload(self) -> None:
        bad_row = ClaimedOutboxRow(
            id=new_uuidv7(),
            source_type=SourceType.POLICY_DOC.value,
            source_key="POL-TEST",
            source_version=1,
            op_type=OpType.UPSERT.value,
            trace_id="a" * 32,
            payload_json=None,
            content_hash="b" * 64,
            retry_count=0,
            max_retries=5,
            lock_token=new_uuidv7(),
            created_at=datetime.now(UTC),
        )
        with pytest.raises(ValueError):
            build_sync_event_from_outbox(bad_row)

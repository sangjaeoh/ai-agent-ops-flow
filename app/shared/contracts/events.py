from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, model_validator

from app.shared.contracts.enums import OpType, SourceType

ROUTING_KEY_UPSERT = "ops.knowledge.upsert"
ROUTING_KEY_DELETE = "ops.knowledge.delete"
MAX_EVENT_PAYLOAD_BYTES = 204_800  # 200 KiB UTF-8 이벤트 크기 상한


class EventPayloadTooLargeError(ValueError):
    """직렬화한 KnowledgeSyncEvent가 200 KiB UTF-8 제한을 초과할 때 발생한다."""

    def __init__(self, actual_bytes: int, max_bytes: int = MAX_EVENT_PAYLOAD_BYTES) -> None:
        self.actual_bytes = actual_bytes
        self.max_bytes = max_bytes
        kib_text = f"{max_bytes // 1024} KiB" if max_bytes % 1024 == 0 else f"{max_bytes / 1024:.1f} KiB"
        super().__init__(
            f"Serialized event envelope size ({actual_bytes} bytes) exceeds "
            f"the maximum allowed {max_bytes} bytes ({kib_text})."
        )


class EventMetadata(BaseModel):
    department: str | None = None
    category: str | None = None
    doc_code: str | None = None
    effective_date: str | None = None
    seed_key: str | None = None


class EventPayload(BaseModel):
    title: str
    body: str
    metadata: EventMetadata = Field(default_factory=EventMetadata)


class KnowledgeSyncEvent(BaseModel):
    """Ops 아웃박스와 Knowledge 워커가 주고받는 표준 이벤트 모델."""

    event_id: UUID = Field(default_factory=uuid4)
    source_type: SourceType
    source_key: str = Field(min_length=1, max_length=64)
    source_record_id: int = Field(ge=1)
    source_version: int = Field(ge=1)
    op_type: OpType
    op_rank: Literal[0, 1]
    content_hash: str | None = None
    trace_id: str = Field(min_length=1, max_length=64)
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(tz=UTC))
    payload: EventPayload | None = None

    @model_validator(mode="after")
    def validate_operation_invariants(self) -> KnowledgeSyncEvent:
        if self.op_type == OpType.DELETE:
            if self.op_rank != 1:
                raise ValueError("DELETE event must have op_rank=1")
            if self.payload is not None:
                raise ValueError("DELETE event must have payload=None")
            if self.content_hash is not None:
                raise ValueError("DELETE event must have content_hash=None")
        else:
            if self.op_rank != 0:
                raise ValueError("UPSERT event must have op_rank=0")
            if self.payload is None:
                raise ValueError("UPSERT event must include payload")
            if not self.content_hash or not self.content_hash.strip():
                raise ValueError("UPSERT event must include non-empty content_hash")
        return self

    @property
    def routing_key(self) -> str:
        return ROUTING_KEY_UPSERT if self.op_type == OpType.UPSERT else ROUTING_KEY_DELETE


def serialize_event_checked(
    event: KnowledgeSyncEvent,
    *,
    max_bytes: int = MAX_EVENT_PAYLOAD_BYTES,
) -> bytes:
    """KnowledgeSyncEvent를 UTF-8 JSON으로 직렬화하고 200 KiB 상한을 검증한다."""
    encoded = json.dumps(event.model_dump(mode="json"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_bytes:
        raise EventPayloadTooLargeError(actual_bytes=len(encoded), max_bytes=max_bytes)
    return encoded

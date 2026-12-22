from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    """Ops 도메인과 Knowledge 인덱서가 공유하는 문서 원천 구분."""

    BOARD_POST = "BOARD_POST"
    POLICY_DOC = "POLICY_DOC"


class OpType(StrEnum):
    """Outbox 및 Knowledge 인덱싱 이벤트의 작업 유형."""

    UPSERT = "UPSERT"
    DELETE = "DELETE"


class OutboxStatus(StrEnum):
    """`ops.domain_outbox` 발행 상태 전이 값."""

    PENDING = "PENDING"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    DEAD_LETTER = "DEAD_LETTER"


class SyncStatus(StrEnum):
    """`knowledge.source_sync_state` 동기화 상태 값."""

    SYNCED = "SYNCED"
    FAILED = "FAILED"
    DEAD_LETTER = "DEAD_LETTER"


class SyncErrorCode(StrEnum):
    """외부 API에 안전하게 노출하는 표준 Knowledge 동기화 오류 코드."""

    ML_SERVICE_UNAVAILABLE = "ml_service_unavailable"
    DB_ERROR = "db_error"
    INVALID_EVENT_PAYLOAD = "invalid_event_payload"
    WORKER_ERROR = "worker_error"


class SearchMode(StrEnum):
    """`retrieval-service`가 지원하는 검색 실행 모드."""

    VECTOR = "vector"
    LEXICAL = "lexical"
    HYBRID_RERANK = "hybrid_rerank"


class RetrievalSignal(StrEnum):
    """검색 결과의 근거 충족 여부 시그널."""

    OK = "OK"
    NO_RELEVANT_DOCUMENTS = "NO_RELEVANT_DOCUMENTS"

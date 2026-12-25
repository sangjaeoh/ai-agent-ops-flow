from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    BOARD_POST = "BOARD_POST"
    POLICY_DOC = "POLICY_DOC"


class OpType(StrEnum):
    UPSERT = "UPSERT"
    DELETE = "DELETE"


class OutboxStatus(StrEnum):
    PENDING = "PENDING"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    DEAD_LETTER = "DEAD_LETTER"


class SyncStatus(StrEnum):
    SYNCED = "SYNCED"
    FAILED = "FAILED"
    DEAD_LETTER = "DEAD_LETTER"


class ServingStatus(StrEnum):
    NONE = "NONE"
    ACTIVE = "ACTIVE"
    DELETED = "DELETED"


class SyncErrorCode(StrEnum):
    ML_SERVICE_UNAVAILABLE = "ml_service_unavailable"
    DB_ERROR = "db_error"
    INVALID_EVENT_PAYLOAD = "invalid_event_payload"
    WORKER_ERROR = "worker_error"


class SearchMode(StrEnum):
    VECTOR = "vector"
    LEXICAL = "lexical"
    HYBRID_RERANK = "hybrid_rerank"


class RetrievalSignal(StrEnum):
    OK = "OK"
    NO_RELEVANT_DOCUMENTS = "NO_RELEVANT_DOCUMENTS"

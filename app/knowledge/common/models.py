"""`knowledge` 도메인 공용 ORM 모델(`rag-worker` · `retrieval-service` 공유).

Alembic은 `ops` 스키마만 관리하며, 이 모델과 실제 DB 스키마의 정합성은 통합 테스트가 검증한다.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import (
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    desc,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

KNOWLEDGE_NAMING_CONVENTION: dict[str, str] = {
    "pk": "pk_%(table_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "ix": "idx_%(table_name)s_%(column_0_N_name)s",
}

_AUTOVACUUM_STORAGE_PARAMS: dict[str, Any] = {
    "postgresql_with": {
        "autovacuum_vacuum_scale_factor": 0.05,
        "autovacuum_vacuum_threshold": 50,
        "autovacuum_analyze_scale_factor": 0.05,
    }
}


class KnowledgeBase(DeclarativeBase):
    metadata = MetaData(schema="knowledge", naming_convention=KNOWLEDGE_NAMING_CONVENTION)


class SourceDocument(KnowledgeBase):
    __tablename__ = "source_documents"
    __table_args__ = (
        UniqueConstraint("source_type", "source_key"),
        CheckConstraint("serving_status IN ('NONE', 'ACTIVE', 'DELETED')", name="serving_status"),
        CheckConstraint("serving_version >= 0", name="serving_version_non_negative"),
        CheckConstraint("serving_op_rank IN (0, 1)", name="serving_op_rank"),
        CheckConstraint("last_attempt_version >= 0", name="attempt_version_non_negative"),
        CheckConstraint("last_attempt_op_rank IN (0, 1)", name="attempt_op_rank"),
        CheckConstraint(
            "last_attempt_status IS NULL OR last_attempt_status IN ('SYNCED', 'FAILED', 'DEAD_LETTER')",
            name="attempt_status",
        ),
        CheckConstraint("retry_count >= 0", name="retry_count_non_negative"),
        CheckConstraint("jsonb_typeof(metadata) = 'object'", name="metadata_object"),
        Index(
            "idx_source_documents_updated",
            desc("updated_at"),
            "source_type",
            "source_key",
            postgresql_where=text("last_attempt_status IS NOT NULL"),
        ),
        Index(
            "idx_source_documents_attempt_status",
            "last_attempt_status",
            postgresql_where=text("last_attempt_status IS NOT NULL"),
        ),
        _AUTOVACUUM_STORAGE_PARAMS,
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_key: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    raw_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB(none_as_null=True),
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    serving_status: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'NONE'"))
    serving_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    serving_op_rank: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    serving_content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    serving_event_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    serving_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_attempt_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_attempt_op_rank: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    last_attempt_event_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    last_attempt_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    last_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


class RagChunk(KnowledgeBase):
    __tablename__ = "rag_chunks"
    __table_args__ = (
        UniqueConstraint("source_document_id", "chunk_index"),
        CheckConstraint("chunk_index >= 0", name="chunk_index_non_negative"),
        _AUTOVACUUM_STORAGE_PARAMS,
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    source_document_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("knowledge.source_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    section_title: Mapped[str] = mapped_column(String(200), nullable=False, server_default=text("''"))
    content: Mapped[str] = mapped_column(Text, nullable=False)
    tokenized_content: Mapped[str] = mapped_column(Text, nullable=False)
    tsv_content: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('simple', tokenized_content)", persisted=True),
        nullable=True,
    )
    embedding: Mapped[Any] = mapped_column(HALFVEC(1024), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

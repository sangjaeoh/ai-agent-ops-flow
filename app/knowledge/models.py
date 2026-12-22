"""`knowledge` 스키마용 SQLAlchemy 2.0 ORM 모델(`rag-worker` 전용).

주의: `app/knowledge/__init__.py`에서 이 모듈을 임포트하면 안 된다.
`retrieval-service`는 `sqlalchemy` 의존성 격리를 유지해야 한다.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class KnowledgeBase(DeclarativeBase):
    """`rag-worker`가 사용하는 `knowledge` 스키마 선언적 베이스."""

    metadata = MetaData(schema="knowledge")


class SourceSyncState(KnowledgeBase):
    __tablename__ = "source_sync_state"
    __table_args__ = (
        CheckConstraint("source_type IN ('BOARD_POST', 'POLICY_DOC')", name="source_sync_state_source_type_check"),
        CheckConstraint("last_source_version >= 0", name="source_sync_state_last_source_version_check"),
        CheckConstraint("last_op_rank IN (0, 1)", name="source_sync_state_last_op_rank_check"),
        CheckConstraint(
            "last_status IN ('SYNCED', 'FAILED', 'DEAD_LETTER')",
            name="source_sync_state_last_status_check",
        ),
    )

    source_type: Mapped[str] = mapped_column(String(20), primary_key=True)
    source_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_source_version: Mapped[int] = mapped_column(Integer, nullable=False)
    last_op_rank: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    last_content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_event_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    last_status: Mapped[str] = mapped_column(String(20), nullable=False)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class RagChunk(KnowledgeBase):
    __tablename__ = "rag_chunks"
    __table_args__ = (
        CheckConstraint("source_type IN ('BOARD_POST', 'POLICY_DOC')", name="rag_chunks_source_type_check"),
        UniqueConstraint(
            "source_type",
            "source_key",
            "source_version",
            "chunk_index",
            name="rag_chunks_source_type_source_key_source_version_chunk_inde_key",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_key: Mapped[str] = mapped_column(String(64), nullable=False)
    source_record_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_version: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    section_title: Mapped[str] = mapped_column(String(200), nullable=False, server_default=text("''"))
    content: Mapped[str] = mapped_column(Text, nullable=False)
    tokenized_content: Mapped[str] = mapped_column(Text, nullable=False)
    tsv_content: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('simple', tokenized_content)", persisted=True),
        nullable=True,
    )
    embedding: Mapped[Any] = mapped_column(Vector(1024), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB(none_as_null=True),
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

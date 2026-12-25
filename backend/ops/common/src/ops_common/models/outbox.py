"""ops 도메인(ops-api, outbox-publisher, db-migrations) 공용 SQLAlchemy 기반 및 아웃박스 ORM 모델.

outbox-publisher가 ops_common.models.entities 전체 도메인 모델을 임포트하지 않고 아웃박스만 참조하도록 분리한 모듈.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

OPS_NAMING_CONVENTION: dict[str, str] = {
    "pk": "pk_%(table_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "ix": "idx_%(table_name)s_%(column_0_N_name)s",
}


class OpsBase(DeclarativeBase):
    metadata = MetaData(schema="ops", naming_convention=OPS_NAMING_CONVENTION)


class DomainOutbox(OpsBase):
    __tablename__ = "domain_outbox"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy 스텁 제약으로 ClassVar 불가
    __table_args__ = (
        CheckConstraint("op_type IN ('UPSERT', 'DELETE')", name="op_type"),
        CheckConstraint(
            "status IN ('PENDING', 'PUBLISHING', 'PUBLISHED', 'DEAD_LETTER')",
            name="status",
        ),
        CheckConstraint("source_version >= 1", name="source_version_positive"),
        CheckConstraint("retry_count >= 0", name="retry_count_non_negative"),
        CheckConstraint("max_retries >= 1", name="max_retries_positive"),
        Index(
            "idx_domain_outbox_claimable",
            "available_at",
            "id",
            postgresql_where=text("status IN ('PENDING', 'PUBLISHING')"),
        ),
        Index(
            "idx_domain_outbox_dead_letter",
            "id",
            postgresql_where=text("status = 'DEAD_LETTER'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_key: Mapped[str] = mapped_column(String(64), nullable=False)
    source_version: Mapped[int] = mapped_column(Integer, nullable=False)
    op_type: Mapped[str] = mapped_column(String(16), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'PENDING'"))
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_retries: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("5"))
    lock_token: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


__all__ = ["OPS_NAMING_CONVENTION", "DomainOutbox", "OpsBase"]

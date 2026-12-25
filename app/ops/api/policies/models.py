from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.ops.common.models import OpsBase


class Policy(OpsBase):
    __tablename__ = "policies"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy 스텁 제약으로 ClassVar 불가
    __table_args__ = (
        CheckConstraint("btrim(doc_code) = doc_code AND doc_code <> ''", name="doc_code_non_blank"),
        CheckConstraint("latest_version >= 1", name="latest_version_positive"),
        CheckConstraint(
            "current_version IS NULL OR (current_version >= 1 AND current_version <= latest_version)",
            name="current_version_range",
        ),
        Index(
            "idx_policies_active_doc_code",
            "doc_code",
            postgresql_where=text("current_version IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    doc_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    latest_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    current_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ops.users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    updated_by_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ops.users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


class PolicyRevision(OpsBase):
    __tablename__ = "policy_revisions"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy 스텁 제약으로 ClassVar 불가
    __table_args__ = (
        UniqueConstraint("policy_id", "version"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    policy_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ops.policies.id", ondelete="RESTRICT"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    content_md: Mapped[str] = mapped_column(Text, nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False, server_default=text("CURRENT_DATE"))
    created_by_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ops.users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.ops.common.models import OpsBase


class Department(OpsBase):
    __tablename__ = "departments"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy 스텁 제약으로 ClassVar 불가
    __table_args__ = (
        CheckConstraint("btrim(dept_code) = dept_code AND dept_code <> ''", name="dept_code_non_blank"),
        CheckConstraint("btrim(name) = name AND name <> ''", name="name_non_blank"),
        Index(
            "uq_departments_active_name",
            "name",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    dept_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


class Employee(OpsBase):
    __tablename__ = "employees"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy 스텁 제약으로 ClassVar 불가
    __table_args__ = (
        CheckConstraint("btrim(emp_code) = emp_code AND emp_code <> ''", name="emp_code_non_blank"),
        CheckConstraint("employment_status IN ('ACTIVE', 'TERMINATED')", name="employment_status"),
        CheckConstraint("remaining_leave_days >= 0", name="leave_non_negative"),
        CheckConstraint("monthly_expense_limit >= 0", name="expense_limit_non_negative"),
        CheckConstraint("monthly_expense_used >= 0", name="expense_used_non_negative"),
        Index("idx_employees_department_id", "department_id"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    emp_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    department_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ops.departments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    role_title: Mapped[str] = mapped_column(String(64), nullable=False)
    employment_status: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'ACTIVE'"))
    remaining_leave_days: Mapped[Decimal] = mapped_column(Numeric(4, 1), nullable=False)
    monthly_expense_limit: Mapped[int] = mapped_column(BigInteger, nullable=False)
    monthly_expense_used: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


class User(OpsBase):
    __tablename__ = "users"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy 스텁 제약으로 ClassVar 불가
    __table_args__ = (
        CheckConstraint("btrim(user_key) = user_key AND user_key <> ''", name="user_key_non_blank"),
        CheckConstraint("actor_role IN ('MEMBER', 'OPERATOR')", name="actor_role"),
        CheckConstraint("status IN ('ACTIVE', 'INACTIVE')", name="status"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    user_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(64), nullable=False)
    employee_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ops.employees.id", ondelete="RESTRICT"),
        unique=True,
        nullable=True,
    )
    actor_role: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'MEMBER'"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'ACTIVE'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


__all__ = ["Department", "Employee", "User"]

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import BigInteger, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.ops.common.models import OpsBase


class Employee(OpsBase):
    __tablename__ = "employees"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - SQLAlchemy 스텁 제약으로 ClassVar 불가

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    emp_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    department: Mapped[str] = mapped_column(String(64), nullable=False)
    role_title: Mapped[str] = mapped_column(String(64), nullable=False)
    remaining_leave_days: Mapped[Decimal] = mapped_column(Numeric(4, 1), nullable=False)
    monthly_expense_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    monthly_expense_used: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

ops_views_metadata = MetaData(schema="ops")

v_active_board_posts = Table(
    "v_active_board_posts",
    ops_views_metadata,
    Column("id", PG_UUID(as_uuid=True)),
    Column("title", String(200)),
    Column("category", String(20)),
    Column("department", String(64)),
    Column("version", Integer),
    Column("created_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
)

v_active_policies = Table(
    "v_active_policies",
    ops_views_metadata,
    Column("id", PG_UUID(as_uuid=True)),
    Column("doc_code", String(32)),
    Column("title", String(200)),
    Column("version", Integer),
    Column("effective_date", Date),
    Column("created_at", DateTime(timezone=True)),
)

v_employee_ops_profile = Table(
    "v_employee_ops_profile",
    ops_views_metadata,
    Column("emp_code", String(32)),
    Column("name", String(64)),
    Column("department", String(64)),
    Column("role_title", String(64)),
    Column("remaining_leave_days", Numeric(4, 1)),
    Column("monthly_expense_limit", BigInteger),
    Column("monthly_expense_used", BigInteger),
    Column("remaining_expense_budget", BigInteger),
)

from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from mcp_server.views import (
    v_active_board_posts,
    v_active_policies,
    v_employee_ops_profile,
)

logger = logging.getLogger(__name__)

ALLOWED_BOARD_CATEGORIES: frozenset[str] = frozenset({"NOTICE", "QNA", "OPS"})
DEFAULT_POLICIES_LIMIT = 500


def _to_float(value: Any) -> float:
    if isinstance(value, Decimal):
        return float(value)
    return float(value)


def _to_iso(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


async def get_employee_profile_impl(
    engine: AsyncEngine,
    *,
    emp_code: str,
) -> dict[str, Any]:
    """기본 테이블에 접근하지 않고 `ops.v_employee_ops_profile` 뷰만 조회한다."""
    code = emp_code.strip()
    if not code:
        raise ValueError("emp_code must not be blank.")

    stmt = select(
        v_employee_ops_profile.c.emp_code,
        v_employee_ops_profile.c.name,
        v_employee_ops_profile.c.department,
        v_employee_ops_profile.c.role_title,
        v_employee_ops_profile.c.remaining_leave_days,
        v_employee_ops_profile.c.monthly_expense_limit,
        v_employee_ops_profile.c.monthly_expense_used,
        v_employee_ops_profile.c.remaining_expense_budget,
    ).where(v_employee_ops_profile.c.emp_code == code)

    async with engine.connect() as conn:
        row = (await conn.execute(stmt)).mappings().one_or_none()

    if row is None:
        return {
            "found": False,
            "emp_code": code,
            "error": "EMPLOYEE_NOT_FOUND",
        }

    return {
        "found": True,
        "emp_code": str(row["emp_code"]),
        "name": str(row["name"]),
        "department": str(row["department"]),
        "role_title": str(row["role_title"]),
        "remaining_leave_days": _to_float(row["remaining_leave_days"]),
        "monthly_expense_limit": int(row["monthly_expense_limit"]),
        "monthly_expense_used": int(row["monthly_expense_used"]),
        "remaining_expense_budget": int(row["remaining_expense_budget"]),
    }


async def get_board_stats_impl(
    engine: AsyncEngine,
    *,
    days: int = 30,
    category: str | None = None,
) -> dict[str, Any]:
    """`ops.v_active_board_posts` 뷰에서만 활성 게시글 통계를 집계한다."""
    if days < 1 or days > 365:
        raise ValueError("days must be between 1 and 365.")

    normalized_category: str | None = None
    if category is not None and category.strip():
        normalized_category = category.strip().upper()
        if normalized_category not in ALLOWED_BOARD_CATEGORIES:
            raise ValueError(
                f"Unsupported board category '{category}'. Allowed: {sorted(ALLOWED_BOARD_CATEGORIES)}"
            )

    cutoff_expr = func.now() - func.make_interval(0, 0, 0, days)
    filters = [v_active_board_posts.c.created_at >= cutoff_expr]
    if normalized_category is not None:
        filters.append(v_active_board_posts.c.category == normalized_category)

    category_stmt = (
        select(
            v_active_board_posts.c.category,
            func.count().label("cnt"),
        )
        .where(*filters)
        .group_by(v_active_board_posts.c.category)
        .order_by(v_active_board_posts.c.category.asc())
    )
    recent_stmt = (
        select(v_active_board_posts.c.title)
        .where(*filters)
        .order_by(
            v_active_board_posts.c.created_at.desc(),
            v_active_board_posts.c.id.desc(),
        )
        .limit(10)
    )

    async with engine.connect() as conn:
        category_rows = (await conn.execute(category_stmt)).mappings().all()
        recent_rows = (await conn.execute(recent_stmt)).mappings().all()

    by_category = {str(r["category"]): int(r["cnt"]) for r in category_rows}
    total_posts = sum(by_category.values())
    recent_titles = [str(r["title"]) for r in recent_rows]

    return {
        "days": days,
        "category": normalized_category,
        "total_posts": total_posts,
        "by_category": by_category,
        "recent_titles": recent_titles,
    }


async def list_active_policies_impl(
    engine: AsyncEngine,
    *,
    limit: int = DEFAULT_POLICIES_LIMIT,
) -> list[dict[str, Any]]:
    """`ops.v_active_policies` 뷰에서만 활성 사내 규정 목록을 조회한다(안전 상한 적용)."""
    capped_limit = max(1, limit)
    stmt = (
        select(
            v_active_policies.c.doc_code,
            v_active_policies.c.title,
            v_active_policies.c.version,
            v_active_policies.c.effective_date,
        )
        .order_by(v_active_policies.c.doc_code.asc())
        .limit(capped_limit)
    )

    async with engine.connect() as conn:
        rows = (await conn.execute(stmt)).mappings().all()

    if len(rows) >= capped_limit:
        logger.warning(
            "MCP 활성 규정 조회가 안전 상한(%d건)에 도달함",
            capped_limit,
            extra={"event": "mcp_policies_list_limit_reached", "limit": capped_limit},
        )

    return [
        {
            "doc_code": str(row["doc_code"]),
            "title": str(row["title"]),
            "version": int(row["version"]),
            "effective_date": _to_iso(row["effective_date"]),
        }
        for row in rows
    ]

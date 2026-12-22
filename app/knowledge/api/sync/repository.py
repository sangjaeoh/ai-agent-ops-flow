from __future__ import annotations

from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

DEFAULT_DB_STATEMENT_TIMEOUT_MS = 3000


async def fetch_sync_status_snapshot(
    pool: AsyncConnectionPool[Any],
    *,
    limit: int,
    statement_timeout_ms: int = DEFAULT_DB_STATEMENT_TIMEOUT_MS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    timeout_ms = max(1, int(statement_timeout_ms))
    async with pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"SET LOCAL statement_timeout = '{timeout_ms}ms'")
        await cur.execute(
            """
            SELECT last_status, COUNT(*)::int AS cnt
            FROM knowledge.source_sync_state
            GROUP BY last_status
            """
        )
        count_rows = list(await cur.fetchall())

        await cur.execute(
            """
            SELECT source_type,
                   source_key,
                   last_source_version,
                   last_op_rank,
                   last_status,
                   last_error_code,
                   retry_count,
                   updated_at
            FROM knowledge.source_sync_state
            ORDER BY updated_at DESC, source_type ASC, source_key ASC
            LIMIT %(limit)s
            """,
            {"limit": limit},
        )
        recent_rows = list(await cur.fetchall())
    return count_rows, recent_rows

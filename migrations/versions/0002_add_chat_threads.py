"""채팅 스레드 마스터 테이블(`ops.chat_threads`) 추가 및 기존 감사 로그 백필.

`ops.chat_audit_logs`에 DDL 변경·락이나 테이블 간 FK를 두지 않고,
소유권·정규화·단조 갱신 정책은 애플리케이션 계층에서 관리한다.

Revision ID: 0002_add_chat_threads
Revises: 0001_v0_1_0_initial
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_add_chat_threads"
down_revision: str | Sequence[str] | None = "0001_v0_1_0_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CREATE_CHAT_THREADS_SQL = """
CREATE TABLE ops.chat_threads (
    thread_id VARCHAR(64) PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL,
    title VARCHAR(120) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""

_BACKFILL_CHAT_THREADS_SQL = r"""
WITH thread_stats AS (
    SELECT
        thread_id,
        MIN(created_at) AS created_at,
        MAX(created_at) AS updated_at
    FROM ops.chat_audit_logs
    GROUP BY thread_id
),
thread_owners AS (
    SELECT DISTINCT ON (thread_id)
        thread_id,
        user_id
    FROM ops.chat_audit_logs
    ORDER BY thread_id, id ASC
),
thread_titles AS (
    SELECT DISTINCT ON (thread_id)
        thread_id,
        BTRIM(LEFT(BTRIM(REGEXP_REPLACE(content, '\s+', ' ', 'g')), 120)) AS title
    FROM ops.chat_audit_logs
    WHERE content ~ '\S'
    ORDER BY thread_id, CASE WHEN role = 'user' THEN 0 ELSE 1 END, created_at ASC, id ASC
)
INSERT INTO ops.chat_threads (thread_id, user_id, title, created_at, updated_at)
SELECT
    stats.thread_id,
    owners.user_id,
    COALESCE(
        NULLIF(titles.title, ''),
        NULLIF(BTRIM(LEFT(BTRIM(REGEXP_REPLACE(stats.thread_id, '\s+', ' ', 'g')), 120)), ''),
        '새 대화'
    ) AS title,
    stats.created_at,
    stats.updated_at
FROM thread_stats AS stats
JOIN thread_owners AS owners
    ON owners.thread_id = stats.thread_id
LEFT JOIN thread_titles AS titles
    ON titles.thread_id = stats.thread_id
ON CONFLICT (thread_id) DO NOTHING
"""

_CREATE_CHAT_THREADS_INDEX_SQL = """
CREATE INDEX idx_chat_threads_user_updated
    ON ops.chat_threads (user_id, updated_at, thread_id)
"""


def upgrade() -> None:
    op.execute(_CREATE_CHAT_THREADS_SQL)
    op.execute(_BACKFILL_CHAT_THREADS_SQL)
    op.execute(_CREATE_CHAT_THREADS_INDEX_SQL)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ops.idx_chat_threads_user_updated")
    op.execute("DROP TABLE IF EXISTS ops.chat_threads")

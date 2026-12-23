"""v0.1.0 초기 스키마(`ops`, `knowledge` DDL).

권한 중복 적용이나 일시적 권한 누출 구간을 없애기 위해 역할 GRANT·REVOKE는
여기서 실행하지 않고 `migrations/runner.py`에서 일괄 적용한다.

Revision ID: 0001_v0_1_0_initial
Revises:
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0001_v0_1_0_initial"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INITIAL_DDL_STATEMENTS: tuple[str, ...] = (
    # Ops 도메인 스키마 (ops_api_rw 전체 DML, mcp_readonly는 활성 VIEW만 조회)
    """
    CREATE TABLE ops.employees (
        id BIGSERIAL PRIMARY KEY,
        emp_code VARCHAR(32) UNIQUE NOT NULL,
        name VARCHAR(64) NOT NULL,
        department VARCHAR(64) NOT NULL,
        role_title VARCHAR(64) NOT NULL,
        remaining_leave_days NUMERIC(4, 1) NOT NULL,
        monthly_expense_limit INT NOT NULL,
        monthly_expense_used INT NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE ops.board_posts (
        id BIGSERIAL PRIMARY KEY,
        seed_key VARCHAR(64) UNIQUE NULL,
        title VARCHAR(200) NOT NULL,
        content TEXT NOT NULL,
        category VARCHAR(20) NOT NULL CHECK (category IN ('NOTICE', 'QNA', 'OPS')),
        department VARCHAR(64) NOT NULL DEFAULT '총무팀',
        version INT NOT NULL DEFAULT 1,
        is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE ops.policy_docs (
        id BIGSERIAL PRIMARY KEY,
        doc_code VARCHAR(32) NOT NULL,
        title VARCHAR(200) NOT NULL,
        version INT NOT NULL,
        content_md TEXT NOT NULL,
        effective_date DATE NOT NULL DEFAULT CURRENT_DATE,
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (doc_code, version)
    )
    """,
    """
    CREATE UNIQUE INDEX uq_policy_docs_active
        ON ops.policy_docs (doc_code)
        WHERE is_active = TRUE
    """,
    """
    CREATE TABLE ops.domain_outbox (
        id BIGSERIAL PRIMARY KEY,
        event_id UUID UNIQUE NOT NULL,
        source_type VARCHAR(20) NOT NULL CHECK (source_type IN ('BOARD_POST', 'POLICY_DOC')),
        source_key VARCHAR(64) NOT NULL,
        source_record_id BIGINT NOT NULL,
        source_version INT NOT NULL,
        op_type VARCHAR(16) NOT NULL CHECK (op_type IN ('UPSERT', 'DELETE')),
        routing_key VARCHAR(64) NOT NULL,
        trace_id VARCHAR(64) NOT NULL,
        payload_json JSONB NULL,
        content_hash VARCHAR(64) NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'PUBLISHING', 'PUBLISHED', 'DEAD_LETTER')),
        retry_count INT NOT NULL DEFAULT 0,
        max_retries INT NOT NULL DEFAULT 5,
        lock_token UUID NULL,
        locked_at TIMESTAMPTZ NULL,
        next_retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        published_at TIMESTAMPTZ NULL,
        last_error TEXT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX idx_domain_outbox_pending
        ON ops.domain_outbox (next_retry_at, id)
        WHERE status IN ('PENDING', 'PUBLISHING')
    """,
    """
    CREATE TABLE ops.chat_audit_logs (
        id BIGSERIAL PRIMARY KEY,
        thread_id VARCHAR(64) NOT NULL,
        turn_id UUID NOT NULL,
        user_id VARCHAR(64) NOT NULL,
        role VARCHAR(16) NOT NULL CHECK (role IN ('user', 'assistant')),
        content TEXT NOT NULL,
        route VARCHAR(32) NULL,
        trace_id VARCHAR(64) NULL,
        sources_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        latency_ms INT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (thread_id, turn_id, role)
    )
    """,
    """
    CREATE INDEX idx_chat_audit_logs_thread_created
        ON ops.chat_audit_logs (thread_id, created_at)
    """,
    # mcp_readonly 전용 읽기 활성 뷰
    """
    CREATE VIEW ops.v_active_board_posts AS
    SELECT id, title, category, department, version, created_at, updated_at
    FROM ops.board_posts
    WHERE is_deleted = FALSE
    """,
    """
    CREATE VIEW ops.v_active_policies AS
    SELECT id, doc_code, title, version, effective_date, created_at
    FROM ops.policy_docs
    WHERE is_active = TRUE
    """,
    """
    CREATE VIEW ops.v_employee_ops_profile AS
    SELECT emp_code,
           name,
           department,
           role_title,
           remaining_leave_days,
           monthly_expense_limit,
           monthly_expense_used,
           (monthly_expense_limit - monthly_expense_used) AS remaining_expense_budget
    FROM ops.employees
    """,
    # Knowledge 도메인 스키마 (knowledge_rw 전체 DML 및 extensions USAGE)
    """
    CREATE TABLE knowledge.source_sync_state (
        source_type VARCHAR(20) NOT NULL CHECK (source_type IN ('BOARD_POST', 'POLICY_DOC')),
        source_key VARCHAR(64) NOT NULL,
        last_source_version INT NOT NULL CHECK (last_source_version >= 0),
        last_op_rank SMALLINT NOT NULL CHECK (last_op_rank IN (0, 1)),
        last_content_hash VARCHAR(64) NULL,
        last_event_id UUID NOT NULL,
        last_status VARCHAR(20) NOT NULL CHECK (last_status IN ('SYNCED', 'FAILED', 'DEAD_LETTER')),
        last_error_code VARCHAR(64) NULL,
        retry_count INT NOT NULL DEFAULT 0,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (source_type, source_key)
    )
    """,
    """
    CREATE INDEX idx_source_sync_state_updated
        ON knowledge.source_sync_state (updated_at DESC)
    """,
    """
    CREATE TABLE knowledge.rag_chunks (
        id BIGSERIAL PRIMARY KEY,
        source_type VARCHAR(20) NOT NULL CHECK (source_type IN ('BOARD_POST', 'POLICY_DOC')),
        source_key VARCHAR(64) NOT NULL,
        source_record_id BIGINT NOT NULL,
        source_version INT NOT NULL,
        chunk_index INT NOT NULL,
        section_title VARCHAR(200) NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        tokenized_content TEXT NOT NULL,
        tsv_content TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', tokenized_content)) STORED,
        embedding extensions.vector(1024) NOT NULL,
        content_hash VARCHAR(64) NOT NULL,
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (source_type, source_key, source_version, chunk_index)
    )
    """,
    """
    CREATE INDEX idx_rag_chunks_embedding_hnsw
        ON knowledge.rag_chunks USING hnsw (embedding extensions.vector_cosine_ops)
        WITH (m = 16, ef_construction = 64)
        WHERE is_active = TRUE
    """,
    """
    CREATE INDEX idx_rag_chunks_tsv_gin
        ON knowledge.rag_chunks USING gin (tsv_content)
        WHERE is_active = TRUE
    """,
    """
    CREATE INDEX idx_rag_chunks_bigm_gin
        ON knowledge.rag_chunks USING gin (LOWER(content) extensions.gin_bigm_ops)
        WHERE is_active = TRUE
    """,
)


def upgrade() -> None:
    for statement in _INITIAL_DDL_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError(
        "Downgrading initial revision '0001_v0_1_0_initial' is disabled to prevent destructive data loss."
    )

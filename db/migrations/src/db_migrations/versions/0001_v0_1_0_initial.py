"""v0.1.0 클린 베이스라인 스키마(`ops`, `knowledge` DDL).

권한 중복 적용이나 일시적 권한 누출 구간을 없애기 위해 역할 GRANT·REVOKE는
여기서 실행하지 않고 `migrations/runner.py`에서 일괄 적용한다.

Revision ID: 0001_v0_1_0_initial
Revises:
Create Date: 2026-12-25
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
    CREATE TABLE ops.departments (
        id UUID CONSTRAINT pk_departments PRIMARY KEY,
        dept_code VARCHAR(32) NOT NULL,
        name VARCHAR(64) NOT NULL,
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT uq_departments_dept_code UNIQUE (dept_code),
        CONSTRAINT ck_departments_dept_code_non_blank CHECK (btrim(dept_code) = dept_code AND dept_code <> ''),
        CONSTRAINT ck_departments_name_non_blank CHECK (btrim(name) = name AND name <> '')
    )
    """,
    """
    CREATE UNIQUE INDEX uq_departments_active_name
        ON ops.departments (name)
        WHERE is_active = TRUE
    """,
    """
    CREATE TABLE ops.employees (
        id UUID CONSTRAINT pk_employees PRIMARY KEY,
        emp_code VARCHAR(32) NOT NULL,
        name VARCHAR(64) NOT NULL,
        department_id UUID NOT NULL,
        role_title VARCHAR(64) NOT NULL,
        employment_status VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
        remaining_leave_days NUMERIC(4, 1) NOT NULL,
        monthly_expense_limit BIGINT NOT NULL,
        monthly_expense_used BIGINT NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT uq_employees_emp_code UNIQUE (emp_code),
        CONSTRAINT fk_employees_department_id FOREIGN KEY (department_id)
            REFERENCES ops.departments(id) ON DELETE RESTRICT,
        CONSTRAINT ck_employees_emp_code_non_blank CHECK (btrim(emp_code) = emp_code AND emp_code <> ''),
        CONSTRAINT ck_employees_employment_status CHECK (employment_status IN ('ACTIVE', 'TERMINATED')),
        CONSTRAINT ck_employees_leave_non_negative CHECK (remaining_leave_days >= 0),
        CONSTRAINT ck_employees_expense_limit_non_negative CHECK (monthly_expense_limit >= 0),
        CONSTRAINT ck_employees_expense_used_non_negative CHECK (monthly_expense_used >= 0)
    )
    """,
    """
    CREATE INDEX idx_employees_department_id
        ON ops.employees (department_id)
    """,
    """
    CREATE TABLE ops.users (
        id UUID CONSTRAINT pk_users PRIMARY KEY,
        user_key VARCHAR(64) NOT NULL,
        display_name VARCHAR(64) NOT NULL,
        employee_id UUID NULL,
        actor_role VARCHAR(16) NOT NULL DEFAULT 'MEMBER',
        status VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT uq_users_user_key UNIQUE (user_key),
        CONSTRAINT uq_users_employee_id UNIQUE (employee_id),
        CONSTRAINT fk_users_employee_id FOREIGN KEY (employee_id)
            REFERENCES ops.employees(id) ON DELETE RESTRICT,
        CONSTRAINT ck_users_user_key_non_blank CHECK (btrim(user_key) = user_key AND user_key <> ''),
        CONSTRAINT ck_users_actor_role CHECK (actor_role IN ('MEMBER', 'OPERATOR')),
        CONSTRAINT ck_users_status CHECK (status IN ('ACTIVE', 'INACTIVE'))
    )
    """,
    """
    CREATE TABLE ops.board_posts (
        id UUID CONSTRAINT pk_board_posts PRIMARY KEY,
        title VARCHAR(200) NOT NULL,
        content TEXT NOT NULL,
        category VARCHAR(20) NOT NULL,
        department_id UUID NOT NULL,
        version INT NOT NULL DEFAULT 1,
        deleted_at TIMESTAMPTZ NULL,
        created_by_user_id UUID NOT NULL,
        updated_by_user_id UUID NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT fk_board_posts_department_id FOREIGN KEY (department_id)
            REFERENCES ops.departments(id) ON DELETE RESTRICT,
        CONSTRAINT fk_board_posts_created_by_user_id FOREIGN KEY (created_by_user_id)
            REFERENCES ops.users(id) ON DELETE RESTRICT,
        CONSTRAINT fk_board_posts_updated_by_user_id FOREIGN KEY (updated_by_user_id)
            REFERENCES ops.users(id) ON DELETE RESTRICT,
        CONSTRAINT ck_board_posts_version_positive CHECK (version >= 1)
    )
    """,
    """
    CREATE INDEX idx_board_posts_active_id
        ON ops.board_posts (id DESC)
        WHERE deleted_at IS NULL
    """,
    """
    CREATE INDEX idx_board_posts_active_category_id
        ON ops.board_posts (category, id DESC)
        WHERE deleted_at IS NULL
    """,
    """
    CREATE INDEX idx_board_posts_department_id
        ON ops.board_posts (department_id)
    """,
    """
    CREATE TABLE ops.policies (
        id UUID CONSTRAINT pk_policies PRIMARY KEY,
        doc_code VARCHAR(32) NOT NULL,
        latest_version INT NOT NULL DEFAULT 1,
        current_version INT NULL,
        created_by_user_id UUID NOT NULL,
        updated_by_user_id UUID NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT uq_policies_doc_code UNIQUE (doc_code),
        CONSTRAINT fk_policies_created_by_user_id FOREIGN KEY (created_by_user_id)
            REFERENCES ops.users(id) ON DELETE RESTRICT,
        CONSTRAINT fk_policies_updated_by_user_id FOREIGN KEY (updated_by_user_id)
            REFERENCES ops.users(id) ON DELETE RESTRICT,
        CONSTRAINT ck_policies_doc_code_non_blank CHECK (btrim(doc_code) = doc_code AND doc_code <> ''),
        CONSTRAINT ck_policies_latest_version_positive CHECK (latest_version >= 1),
        CONSTRAINT ck_policies_current_version_range CHECK (
            current_version IS NULL OR (current_version >= 1 AND current_version <= latest_version)
        )
    )
    """,
    """
    CREATE INDEX idx_policies_active_doc_code
        ON ops.policies (doc_code)
        WHERE current_version IS NOT NULL
    """,
    """
    CREATE TABLE ops.policy_revisions (
        id UUID CONSTRAINT pk_policy_revisions PRIMARY KEY,
        policy_id UUID NOT NULL,
        version INT NOT NULL,
        title VARCHAR(200) NOT NULL,
        content_md TEXT NOT NULL,
        effective_date DATE NOT NULL DEFAULT CURRENT_DATE,
        created_by_user_id UUID NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT uq_policy_revisions_policy_id_version UNIQUE (policy_id, version),
        CONSTRAINT fk_policy_revisions_policy_id FOREIGN KEY (policy_id)
            REFERENCES ops.policies(id) ON DELETE RESTRICT,
        CONSTRAINT fk_policy_revisions_created_by_user_id FOREIGN KEY (created_by_user_id)
            REFERENCES ops.users(id) ON DELETE RESTRICT,
        CONSTRAINT ck_policy_revisions_version_positive CHECK (version >= 1)
    )
    """,
    """
    CREATE TABLE ops.domain_outbox (
        id UUID CONSTRAINT pk_domain_outbox PRIMARY KEY,
        source_type VARCHAR(20) NOT NULL,
        source_key VARCHAR(64) NOT NULL,
        source_version INT NOT NULL,
        op_type VARCHAR(16) NOT NULL,
        trace_id VARCHAR(64) NOT NULL,
        payload_json JSONB NULL,
        content_hash VARCHAR(64) NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
        retry_count INT NOT NULL DEFAULT 0,
        max_retries INT NOT NULL DEFAULT 5,
        lock_token UUID NULL,
        available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        published_at TIMESTAMPTZ NULL,
        last_error TEXT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT ck_domain_outbox_op_type CHECK (op_type IN ('UPSERT', 'DELETE')),
        CONSTRAINT ck_domain_outbox_status CHECK (
            status IN ('PENDING', 'PUBLISHING', 'PUBLISHED', 'DEAD_LETTER')
        ),
        CONSTRAINT ck_domain_outbox_source_version_positive CHECK (source_version >= 1),
        CONSTRAINT ck_domain_outbox_retry_count_non_negative CHECK (retry_count >= 0),
        CONSTRAINT ck_domain_outbox_max_retries_positive CHECK (max_retries >= 1)
    )
    """,
    """
    CREATE INDEX idx_domain_outbox_claimable
        ON ops.domain_outbox (available_at, id)
        WHERE status IN ('PENDING', 'PUBLISHING')
    """,
    """
    CREATE INDEX idx_domain_outbox_dead_letter
        ON ops.domain_outbox (id)
        WHERE status = 'DEAD_LETTER'
    """,
    """
    CREATE TABLE ops.chat_threads (
        id UUID CONSTRAINT pk_chat_threads PRIMARY KEY,
        user_id UUID NOT NULL,
        title VARCHAR(120) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT fk_chat_threads_user_id FOREIGN KEY (user_id)
            REFERENCES ops.users(id) ON DELETE RESTRICT
    )
    """,
    """
    CREATE INDEX idx_chat_threads_user_updated
        ON ops.chat_threads (user_id, updated_at DESC, id DESC)
    """,
    """
    CREATE TABLE ops.chat_audit_logs (
        id UUID CONSTRAINT pk_chat_audit_logs PRIMARY KEY,
        thread_id UUID NOT NULL,
        turn_id UUID NOT NULL,
        user_id UUID NOT NULL,
        role VARCHAR(16) NOT NULL,
        content TEXT NOT NULL,
        trace_id VARCHAR(64) NULL,
        sources_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        latency_ms INT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT fk_chat_audit_logs_thread_id FOREIGN KEY (thread_id)
            REFERENCES ops.chat_threads(id) ON DELETE RESTRICT,
        CONSTRAINT fk_chat_audit_logs_user_id FOREIGN KEY (user_id)
            REFERENCES ops.users(id) ON DELETE RESTRICT,
        CONSTRAINT uq_chat_audit_logs_thread_id_turn_id_role UNIQUE (thread_id, turn_id, role),
        CONSTRAINT ck_chat_audit_logs_role CHECK (role IN ('user', 'assistant')),
        CONSTRAINT ck_chat_audit_logs_sources_array CHECK (jsonb_typeof(sources_json) = 'array'),
        CONSTRAINT ck_chat_audit_logs_latency_non_negative CHECK (latency_ms IS NULL OR latency_ms >= 0)
    )
    """,
    """
    CREATE INDEX idx_chat_audit_logs_thread_created
        ON ops.chat_audit_logs (thread_id, created_at DESC, id DESC)
    """,
    # mcp_readonly 전용 읽기 활성 뷰
    """
    CREATE VIEW ops.v_active_board_posts AS
    SELECT p.id, p.title, p.category, d.name AS department, p.version, p.created_at, p.updated_at
    FROM ops.board_posts AS p
    JOIN ops.departments AS d ON d.id = p.department_id
    WHERE p.deleted_at IS NULL
    """,
    """
    CREATE VIEW ops.v_active_policies AS
    SELECT p.id, p.doc_code, r.title, r.version, r.effective_date, r.created_at
    FROM ops.policies AS p
    JOIN ops.policy_revisions AS r
        ON r.policy_id = p.id AND r.version = p.current_version
    WHERE p.current_version IS NOT NULL
    """,
    """
    CREATE VIEW ops.v_employee_ops_profile AS
    SELECT e.emp_code,
           e.name,
           d.name AS department,
           e.role_title,
           e.remaining_leave_days,
           e.monthly_expense_limit,
           e.monthly_expense_used,
           (e.monthly_expense_limit - e.monthly_expense_used) AS remaining_expense_budget
    FROM ops.employees AS e
    JOIN ops.departments AS d ON d.id = e.department_id
    WHERE e.employment_status = 'ACTIVE'
    """,
    # Knowledge 도메인 스키마 (knowledge_rw 전체 DML 및 extensions USAGE)
    """
    CREATE TABLE knowledge.source_documents (
        id UUID CONSTRAINT pk_source_documents PRIMARY KEY,
        source_type VARCHAR(20) NOT NULL,
        source_key VARCHAR(64) NOT NULL,
        title VARCHAR(200) NULL,
        raw_body TEXT NULL,
        metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
        serving_status VARCHAR(16) NOT NULL DEFAULT 'NONE',
        serving_version INT NOT NULL DEFAULT 0,
        serving_op_rank SMALLINT NOT NULL DEFAULT 0,
        serving_content_hash VARCHAR(64) NULL,
        serving_event_id UUID NULL,
        serving_updated_at TIMESTAMPTZ NULL,
        last_attempt_version INT NOT NULL DEFAULT 0,
        last_attempt_op_rank SMALLINT NOT NULL DEFAULT 0,
        last_attempt_event_id UUID NULL,
        last_attempt_status VARCHAR(20) NULL,
        last_error_code VARCHAR(64) NULL,
        retry_count INT NOT NULL DEFAULT 0,
        last_attempted_at TIMESTAMPTZ NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT uq_source_documents_source_type_source_key UNIQUE (source_type, source_key),
        CONSTRAINT ck_source_documents_serving_status CHECK (serving_status IN ('NONE', 'ACTIVE', 'DELETED')),
        CONSTRAINT ck_source_documents_serving_version_non_negative CHECK (serving_version >= 0),
        CONSTRAINT ck_source_documents_serving_op_rank CHECK (serving_op_rank IN (0, 1)),
        CONSTRAINT ck_source_documents_attempt_version_non_negative CHECK (last_attempt_version >= 0),
        CONSTRAINT ck_source_documents_attempt_op_rank CHECK (last_attempt_op_rank IN (0, 1)),
        CONSTRAINT ck_source_documents_attempt_status CHECK (
            last_attempt_status IS NULL OR last_attempt_status IN ('SYNCED', 'FAILED', 'DEAD_LETTER')
        ),
        CONSTRAINT ck_source_documents_retry_count_non_negative CHECK (retry_count >= 0),
        CONSTRAINT ck_source_documents_metadata_object CHECK (jsonb_typeof(metadata) = 'object')
    ) WITH (
        autovacuum_vacuum_scale_factor = 0.05,
        autovacuum_vacuum_threshold = 50,
        autovacuum_analyze_scale_factor = 0.05
    )
    """,
    """
    CREATE INDEX idx_source_documents_updated
        ON knowledge.source_documents (updated_at DESC, source_type ASC, source_key ASC)
        WHERE last_attempt_status IS NOT NULL
    """,
    """
    CREATE INDEX idx_source_documents_attempt_status
        ON knowledge.source_documents (last_attempt_status)
        WHERE last_attempt_status IS NOT NULL
    """,
    """
    CREATE TABLE knowledge.rag_chunks (
        id UUID CONSTRAINT pk_rag_chunks PRIMARY KEY,
        source_document_id UUID NOT NULL,
        chunk_index INT NOT NULL,
        section_title VARCHAR(200) NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        tokenized_content TEXT NOT NULL,
        tsv_content TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', tokenized_content)) STORED,
        embedding extensions.halfvec(1024) NOT NULL,
        content_hash VARCHAR(64) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CONSTRAINT fk_rag_chunks_source_document_id FOREIGN KEY (source_document_id)
            REFERENCES knowledge.source_documents(id) ON DELETE CASCADE,
        CONSTRAINT uq_rag_chunks_source_document_id_chunk_index UNIQUE (source_document_id, chunk_index),
        CONSTRAINT ck_rag_chunks_chunk_index_non_negative CHECK (chunk_index >= 0)
    ) WITH (
        autovacuum_vacuum_scale_factor = 0.05,
        autovacuum_vacuum_threshold = 50,
        autovacuum_analyze_scale_factor = 0.05
    )
    """,
    """
    CREATE INDEX idx_rag_chunks_embedding_hnsw
        ON knowledge.rag_chunks USING hnsw (embedding extensions.halfvec_cosine_ops)
        WITH (m = 16, ef_construction = 64)
    """,
    """
    CREATE INDEX idx_rag_chunks_tsv_gin
        ON knowledge.rag_chunks USING gin (tsv_content)
    """,
    """
    CREATE INDEX idx_rag_chunks_bigm_gin
        ON knowledge.rag_chunks USING gin (LOWER(content) extensions.gin_bigm_ops)
    """,
)


def upgrade() -> None:
    for statement in _INITIAL_DDL_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError(
        "Downgrading initial revision '0001_v0_1_0_initial' is disabled to prevent destructive data loss."
    )

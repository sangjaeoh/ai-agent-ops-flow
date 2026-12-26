# `ai-agent-ops-flow` 아키텍처 개요

> 실행 흐름은 [`docs/flows.md`](flows.md), HTTP API 규격은 [`docs/api-contract.md`](api-contract.md), 패키지 경계는 [`docs/package-structure.md`](package-structure.md)에 있습니다.

---

## 1. 시스템 구성

이 스택은 애플리케이션 서비스 6개, 인프라 5개, 1회성 마이그레이션 러너 1개로 돌아갑니다. Python 워크스페이스 5종은 루트 컨텍스트의 단일 멀티타깃 Dockerfile인 [`infra/docker/python.Dockerfile`](../infra/docker/python.Dockerfile)로 빌드합니다. `ops-mcp`와 `web`은 별도 락파일과 독립 Dockerfile로 빌드해 의존성을 물리적으로 분리했습니다.

```mermaid
flowchart LR
    Client["Browser (http://127.0.0.1:3000)"]

    subgraph Web["Web Console & BFF (Next.js 16 Standalone)"]
        WEB["web:3000\nApp Router + Nonce CSP + Allowlist BFF Proxy"]
    end

    subgraph Ops["Ops Domain (Role: ops_api_rw, Schema: ops)"]
        API["ops-api:8000\nFastAPI + 5-Node LangGraph + /metrics"]
        Relay["outbox-publisher\nSingle-CTE Outbox Publisher"]
    end

    subgraph Knowledge["Knowledge Domain (Role: knowledge_rw, Schema: knowledge)"]
        Worker["index-worker\nKiwi + Chunking + halfvec Replace"]
        Retrieval["knowledge-api:8002\n2-Channel Hybrid RRF + Rerank"]
    end

    subgraph Tool["MCP Domain (Role: mcp_readonly, 독립 이미지)"]
        MCP["ops-mcp:8001\nFastMCP (ops VIEW 3종 전용)"]
    end

    subgraph AIGateway["AI Gateway & Local ML"]
        LiteLLM["litellm:4000\nLLM/ML 단일 게이트웨이"]
        Infinity["infinity:7997\nbge-m3 + bge-reranker-v2-m3"]
    end

    subgraph Infra["Core Infrastructure"]
        PG[("postgres:5432\nops / knowledge / extensions")]
        Redis[("redis:6379\nDB0 Lock / DB1 Gateway")]
        RMQ[("rabbitmq:5672\nUpsert / Delete / Retry / DLQ")]
    end

    Client -->|"HTML / REST / SSE"| WEB
    WEB -->|"Allowlist HTTP / Unbuffered SSE"| API
    API --> PG
    API --> Redis
    API --> LiteLLM
    API -->|"Bearer"| Retrieval
    API -->|"Bearer /mcp"| MCP

    Relay --> PG
    Relay --> RMQ
    RMQ --> Worker
    Worker --> LiteLLM
    Worker --> PG

    Retrieval --> LiteLLM
    Retrieval --> PG
    MCP --> PG
    LiteLLM --> Redis
    LiteLLM --> Infinity
```

| 서비스 | 소스 경로 | 역할 | 접근 경계 |
| :--- | :--- | :--- | :--- |
| **`web`** | `frontend/web/` | Next.js 16 App Router 웹 콘솔, 요청별 Nonce CSP, 화이트리스트 REST·무버퍼 SSE BFF 프록시 | DB·Redis 접근 없음. `ops-api:8000`의 `/api/v1/*`, `/ready`, `/docs`만 호출 |
| **`ops-api`** | `backend/ops/api/` | 디렉터리, 게시글, 규정 CRUD, 5노드 LangGraph 채팅 SSE, `/metrics` | `ops` 스키마 `ops_api_rw`, Redis 락, `knowledge-api`, `ops-mcp`, `litellm` |
| **`outbox-publisher`** | `backend/ops/outbox-publisher/` | `ops.domain_outbox`를 단일 CTE로 선점해 RabbitMQ `upsert`/`delete` 큐 발행 | `ops` 스키마 `ops_api_rw`, RabbitMQ. 웹, LLM, ML 패키지 배제 |
| **`index-worker`** | `backend/knowledge/index-worker/` | 큐 소비 후 청킹, Kiwi 분석, 임베딩을 거쳐 `source_documents`와 `rag_chunks` 갱신 | `knowledge` 스키마 `knowledge_rw`, RabbitMQ, `litellm` |
| **`knowledge-api`** | `backend/knowledge/api/` | `halfvec(1024)` 벡터와 형태소 2채널 조회, RRF 병합, Cross-Encoder 리랭킹 | `knowledge` 스키마 `knowledge_rw`, `litellm` |
| **`ops-mcp`** | `backend/ops/mcp/` | 사내 RDB 조회, 공휴일 계산, 승인 기반 웹훅 발송 | `ops.v_*` 읽기 전용 뷰 3종만 조회하는 `mcp_readonly`. 독립 이미지, `uv.lock`, `.venv` |

---

## 2. 데이터와 권한 경계

PostgreSQL 17 단일 인스턴스를 `ops`와 `knowledge` 두 스키마로 나눕니다.

- **`ops` 스키마**: 앱 테이블 9개(`departments`, `employees`, `users`, `board_posts`, `policies`, `policy_revisions`, `domain_outbox`, `chat_threads`, `chat_audit_logs`), LangGraph 체크포인터 3테이블 `checkpoints*`, MCP 읽기 뷰 3종(`v_employee_ops_profile`, `v_active_board_posts`, `v_active_policies`)을 둡니다.
- **`knowledge` 스키마**: 뷰 없이 2개 테이블만 둡니다. `source_documents`는 원문 `raw_body`와 서빙·시도 2축 상태를 담고, `rag_chunks`는 `extensions.halfvec(1024)` 벡터를 `FK ON DELETE CASCADE`로 연결합니다.
- **UUIDv7과 무-시퀀스**: 앱 테이블 11개 PK와 `chat_audit_logs.turn_id`는 모두 `backend/shared/src/shared/contracts/ids.py`의 순수 Python RFC 9562 단조 UUIDv7로 발급합니다. 앱 소유 DB 시퀀스는 `0`건입니다.
- **3-Role 권한 격리**: `ops_api_rw`, `knowledge_rw`, `mcp_readonly`는 자기 영역 밖 테이블에 접근할 수 없습니다. `public`과 `ops.alembic_version` 권한을 회수하고, `knowledge_rw`와 `mcp_readonly`에는 시퀀스 GRANT를 주지 않습니다.
- **메모리와 커넥션 상한**: PostgreSQL 컨테이너는 `mem_limit: 512m`에 맞춰 `infra/postgres/postgresql.conf`에서 자원을 제한합니다. `max_connections = 50`, `shared_buffers = 128MB`, `work_mem = 4MB`, `maintenance_work_mem = 32MB`, `autovacuum_work_mem = 32MB`, `autovacuum_max_workers = 2`로 캡핑했고, 1x 스택 최대 커넥션 합계는 `34`로 superuser 예약분을 뺀 `47`보다 작습니다.
- **DB 드라이버 통일**: 백엔드 5개 서비스는 모두 `postgresql+psycopg://` 기반 SQLAlchemy 2.0 Async를 씁니다. SDK 계약상 `psycopg_pool`이 필요한 `ops-api`의 LangGraph 체크포인터 1곳만 예외입니다.
- **1회성 마이그레이션**: `python -m db_migrations.runner`가 세션 advisory lock 안에서 `alembic upgrade head`, LangGraph 체크포인터 초기화, 3-Role `GRANT`/`REVOKE`를 한 번에 처리합니다. 베이스라인 `0001_v0_1_0_initial`은 데이터 손실을 막기 위해 `downgrade()`를 막아 두었습니다.
- **패키지 격리 검증**: 코드는 `uv workspace` 8개 패키지와 완전 독립 패키지 `backend/ops/mcp`, `frontend/web`으로 나눕니다. `tests/unit/test_import_isolation.py`의 AST·서브프로세스 검사와 CI의 패키지별 `--isolated` 실행으로 의존성 누수를 막습니다.

---

## 3. 주요 설계 결정

### ADR-1: 아웃박스 + 2큐 비동기 RAG 동기화와 행 락 직렬화
- **결정**: 쓰기 API는 원본과 `ops.domain_outbox`만 한 트랜잭션에 저장합니다. `outbox-publisher`는 `available_at NOT NULL` 단일 축과 `FOR UPDATE SKIP LOCKED` 기반 단일 CTE `claim_outbox_batch`로 선점, 만료 회수, 만료 `DEAD_LETTER`를 1회 DB 왕복으로 처리한 뒤 RabbitMQ `upsert`/`delete` 2큐로 나눕니다. `backend/` 런타임 코드는 `pg_advisory_xact_lock` 대신 테이블 행 락으로 직렬화합니다.
  - `ops.policies`와 `ops.policy_revisions`는 `policy_revisions.policy_id -> policies.id` 단방향 FK 구조로 `SAVEPOINT` 없이 직렬화합니다. 기존 규정 개정은 `UPDATE ... RETURNING`으로, 비활성화는 `current_version IS NOT NULL` 활성 행만 `SELECT ... FOR NO KEY UPDATE`로 잠그고, 최초 생성은 `INSERT ... ON CONFLICT (doc_code) DO NOTHING RETURNING id`로 처리해 0건 경합 패자에게 `409 version_conflict`를 돌려줍니다.
  - `index-worker`는 `knowledge.source_documents` 행을 `SELECT ... FOR UPDATE`로 먼저 잠그고, 행이 없을 때만 `INSERT ... ON CONFLICT DO NOTHING` 후 재조회합니다. 그 안에서 `rag_chunks`를 물리 `DELETE + INSERT`로 교체하고, 서빙 상태 `serving_*`와 시도 상태 `last_attempt_*`를 따로 기록해 늦게 도착한 구버전 성공이 최신 `FAILED`/`DEAD_LETTER`를 덮어쓰지 않게 합니다.
- **이유**: 무거운 임베딩이 CRUD 응답을 붙잡지 않고, 삭제가 대량 색인 뒤에 밀리지 않습니다. 해시 충돌 위험이 있는 advisory lock과 `is_active = FALSE` 청크 누적·GC 복잡도도 없앴습니다.

### ADR-2: 단일 ReAct, 8턴 윈도우, 120초 TTL 락
- **결정**: 의도 분류기나 LLM 대화 요약 없이 단일 `ops-chat` 모델의 Native Tool Calling, 최근 8턴 경계 안전 슬라이딩 윈도우, 120초 TTL Redis Lua CAS 락을 씁니다.
- **이유**: 의도 라우터는 오분류와 지연만 늘고, LLM 요약은 규정 금액이나 수치를 왜곡할 수 있습니다. 체크포인터와 감사 로그에는 전체 원문을 남기고 모델 호출 직전에만 최근 8턴으로 자릅니다.

### ADR-3: 비침투 관측성
- **결정**: 워크스페이스 서비스는 `shared.runtime.logging`의 `structlog` JSON 로깅을 씁니다. 독립 이미지인 `ops-mcp`는 의존성을 줄이려고 같은 JSON 스키마와 마스킹 규칙의 자체 `McpJsonFormatter`를 쓰며, 전 서비스가 `X-Trace-Id`를 전파합니다. `ops-api`의 인증·직원 프로필 가드 로그와 채팅 Langfuse 트레이스, 체크포인트 메타데이터에는 UUIDv7 `user_id`와 `user_key`를 함께 남기고, `ops-mcp`와 그 밖의 서비스 로그는 `X-Trace-Id`로 이어서 추적합니다.
- **이유**: 비즈니스 노드가 관측 SDK에 묶이지 않고, 장애 시 `X-User-Id`와 `X-Trace-Id`로 흐름을 바로 추적할 수 있습니다. Langfuse가 비어 있거나 장애가 나도 No-Op로 넘겨 채팅 응답을 지킵니다.

### ADR-4: 경량 인프라 어댑터 유지
- **결정**: `sse-starlette`, `prometheus-fastapi-instrumentator`, `redis-py Lock`, `Celery`/`FastStream`, `tenacity` 대신 얇은 자체 어댑터를 씁니다.
- **이유**: 각 라이브러리가 단일 SSE 락 해제 소유권, 격리된 메트릭 레지스트리, 비블로킹 CAS 락, 서비스 간 import 격리, 앱 계층 외부 호출 0회 무재시도 계약과 어긋납니다.

### ADR-5: LangGraph 체크포인터 `psycopg_pool` 예외와 2채널 분리 조회
- **결정**: 백엔드 5개 서비스는 SQLAlchemy 2.0 Async로 통일하고 LangGraph `AsyncPostgresSaver` 1곳만 `psycopg_pool` 예외로 둡니다. `knowledge-api`는 단일 `REPEATABLE READ READ ONLY` 트랜잭션 안에서 `halfvec` 벡터와 `tsvector` 형태소 2채널을 SQLAlchemy Core로 순차 조회해 앱에서 RRF로 병합한 뒤, 최종 후보만 `source_documents`와 조인합니다.
- **이유**: 쿼리를 2채널로 쪼개면서 `knowledge-api`도 SQLAlchemy Core와 `knowledge_common.models` 메타데이터를 `index-worker`와 공유할 수 있게 됐습니다. 단일 연결 스냅샷으로 1x 커넥션 상한인 `34`를 `47` 아래로 지키고 동시 재색인 중 일관성도 보장합니다.

### ADR-6: `halfvec(1024)` 벡터 저장과 `source_documents.raw_body`
- **결정**: `knowledge.rag_chunks.embedding`에 fp16 `extensions.halfvec(1024)`와 `halfvec_cosine_ops` HNSW 인덱스를 씁니다. `knowledge.source_documents`에는 순수 원문 `raw_body`를 보관하되 문서 `DELETE` 시 즉시 `NULL`로 비우고, 전 조회 경로에서 `SELECT *`를 금지합니다.
- **이유**: 512MB PostgreSQL 컨테이너에서 벡터 메모리를 fp32 대비 절반으로 줄이면서 벤치마크 품질을 유지합니다. `knowledge` 도메인이 `ops` 스키마를 건드리지 않고 원문 조회와 오프라인 재색인을 스스로 처리할 수 있습니다.

### ADR-7: 도메인 중심 모노레포와 `ops-mcp` 독립 격리
- **결정**: 백엔드는 `backend/{shared, ops/*, knowledge/*}`와 `db/migrations`를 `uv workspace`와 단일 멀티타깃 Dockerfile로 묶고, `backend/ops/mcp`는 워크스페이스에서 빼 독립 `uv.lock`과 `Dockerfile`을 유지합니다. `frontend/web`은 단일 앱으로 두고 향후 `frontend/admin`을 만들 때 Node 워크스페이스로 승격합니다.
- **이유**: DB 스키마 `ops`, `knowledge`와 패키지·컨테이너 경계를 도메인 단위로 맞춰 워커와 마이그레이션에 웹·ML 패키지가 섞이지 않게 합니다. `ops-mcp`의 `fastmcp`는 `mcp>=2.3`을, `ops-api`의 `langchain-mcp-adapters`는 `mcp<2`를 요구해 메이저 버전이 충돌하므로 분리했고, `langchain-mcp-adapters`가 `mcp>=2.3`을 지원하면 통합을 다시 검토합니다.

---

## 4. 보안과 장애 대응 원칙

### 보안 경계
- **사용자 인증과 역할 인가**: 모든 인증과 쓰기 경로는 `ops.users`를 `X-User-Id` 단명 세션으로 조회해 검증합니다. 계정 상태가 `ACTIVE`가 아니면 `403 user_inactive`, 게시글·규정 쓰기에서 `actor_role`이 `OPERATOR`가 아니면 `403 operator_required`를 돌려줍니다.
  - 앱 안에 로그인, JWT, 게이트웨이 서명 검증은 없습니다. `X-User-Id` 헤더가 비어 있으면 환경과 무관하게 `DEFAULT_USER_ID` 폴백을 사용하며, 둘 다 비어 있을 때만 `401 unauthorized`를 돌려줍니다. 운영 배포에서는 `API_BIND_ADDR=127.0.0.1` 내부 바인딩을 쓰고, 앞단 신뢰 리버스 프록시가 클라이언트 `X-User-Id`를 지운 뒤 검증된 `user_key`만 주입하며 `DEFAULT_USER_ID=`를 명시적으로 비워 폴백을 끌 수 있습니다.
  - `GET /api/v1/posts`, `/api/v1/posts/{post_id}`, `/api/v1/policies`, `/api/v1/policies/{doc_code}`, `/api/v1/rag/sync-status`는 무인증 공개 읽기이며, 운영 환경에서는 앞단 리버스 프록시 보호를 전제합니다.
- **스레드 IDOR와 HITL 보호**: `thread_id`는 소문자 하이픈 UUID로 정규화합니다. `POST /api/v1/chat/stream`은 락 전후로 체크포인트와 `ops.chat_threads` 소유자를 두 번 확인해 불일치 시 `403`을 돌려줍니다. `POST /api/v1/chat/resume`은 락 전에 소유권을 먼저 검사해 타인이나 미존재 스레드를 `403`/`404`로 막고, 락 안에서 대기 승인 상태와 `approval_id`가 어긋나면 `409`를 돌려줍니다.
- **도구 권한과 프롬프트 격리**: `get_employee_profile`은 LLM 인자에서 사번을 빼고 서버가 `CurrentUser.emp_code`를 직접 넣습니다. 비직원이거나 `employment_status`가 `ACTIVE`가 아니면 MCP를 부르지 않고 `employee_profile_unavailable`을 반환하며, `ops.v_employee_ops_profile` 뷰도 `ACTIVE` 직원만 노출합니다. 검색 문서는 `<untrusted_retrieved_data>` 태그로 감싸고, `chat_audit_logs.sources_json`에는 원문 발췌 대신 `content_hash` 지문만 남깁니다.
- **웹훅, 내부 토큰, 시크릿**: 웹훅은 허용 채널 allowlist, `follow_redirects=False`, HITL 승인, SHA-256 `X-Idempotency-Key`로 SSRF와 중복 발송을 막습니다. 내부 서비스는 Bearer 토큰으로 인증하고, JSON 로그는 민감 키와 DSN을 `"[REDACTED]"`로 가립니다. 모든 서비스는 환경과 무관하게 빈 필수 토큰(`INTERNAL_API_TOKEN`, 활성 시 `MCP_API_TOKEN`), 잘못된 연결 URL/스킴, 수치 경계 위반을 기동 시점에 차단합니다.

### 주요 장애 모드와 격리

| 장애 상황 | 영향 범위 | 격리 및 복구 동작 |
| :--- | :--- | :--- |
| **주 LLM 오류 / 스트림 끊김** | 단일 채팅 턴 | 스트림 시작 전 비-타임아웃 429/5xx는 LiteLLM에서 1회 재시도 후, 타임아웃은 즉시 폴백 모델로 전환. 중간 끊김은 `stream_interrupted` 이벤트 송신 |
| **`Infinity` · `knowledge-api` 장애** | RAG 검색만 중단 | 일반 채팅, MCP, CRUD는 정상 유지. RAG는 `RAG_SERVICE_UNAVAILABLE`로 실패시켜 추측 답변 차단 |
| **RabbitMQ 장애** | 색인 지연, CRUD 정상 | `outbox-publisher`가 남은 배치를 `available_at = NOW()`로 즉시 반납하고 지수 백오프로 재시도 |
| **Redis 장애 / 동일 스레드 경합** | 채팅 진입만 제어 | 장애 시 `503`, 동시 요청 시 `409`. 비정상 종료 시 120초 TTL 만료로 회수 |
| **DB 풀 포화 / `ops-api` `SIGTERM`** | 요청 지연 / 활성 SSE | 풀 포화 시 `503`과 `Retry-After: 5` 반환. 종료 시 `/ready`를 `503`으로 바꾸고 활성 SSE 드레인 후 정리 |
| **Langfuse 장애 / DDL 락 경합** | 관측 중단 / 마이그레이션 | Langfuse는 No-Op로 응답 보호. Alembic은 `lock_timeout=5s`로 운영 락 대기 차단 |

# `ai-agent-ops-flow` 아키텍처 개요 (`docs/architecture.md`)

> 라우터 진입부터 서비스 내부 분기까지의 실행 흐름은 [`docs/flows.md`](flows.md), 모노레포 패키지 경계는 [`docs/package-structure.md`](package-structure.md)에 있습니다.

---

## 1. 시스템 구성

애플리케이션 서비스 6개(`web` Next.js BFF/콘솔 포함), 인프라 5개, 초기화용 마이그레이션 러너 1개로 돌아갑니다. Python 워크스페이스 5종은 루트 컨텍스트 단일 멀티타깃 Dockerfile([`infra/docker/python.Dockerfile`](../infra/docker/python.Dockerfile))로 빌드하고, `ops-mcp`와 `web`은 자체 락파일·독립 컨텍스트 Dockerfile로 물리 격리합니다.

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
| **`web`** | `frontend/web/` | Next.js 16 App Router 웹 콘솔, 화면별 URL 라우팅, 요청별 Nonce CSP, 화이트리스트 REST·무버퍼 SSE BFF 프록시 | DB·Redis 직접 접근 없음, `ops-api:8000` 내부 HTTP(`/api/v1/*`, `/ready`, `/docs`)만 호출 |
| **`ops-api`** | `backend/ops/api/` | 디렉터리·게시글·규정 CRUD, 채팅 SSE·5노드 ReAct 에이전트, `/metrics` | `ops` 스키마(`ops_api_rw`), Redis 락, `knowledge-api`·`ops-mcp`·`litellm` 호출 |
| **`outbox-publisher`** | `backend/ops/outbox-publisher/` | `ops.domain_outbox`를 단일 CTE로 선점해 RabbitMQ `upsert`/`delete` 큐로 발행 | `ops` 스키마(`ops_api_rw`), RabbitMQ (웹·LLM·ML 패키지 물리 배제) |
| **`index-worker`** | `backend/knowledge/index-worker/` | 큐 이벤트를 소비해 청킹·Kiwi 형태소 분석·임베딩 후 `knowledge.source_documents`·`rag_chunks` 갱신 | `knowledge` 스키마(`knowledge_rw`), RabbitMQ, `litellm` |
| **`knowledge-api`** | `backend/knowledge/api/` | `halfvec(1024)` 벡터·형태소 2채널 분리 조회 + 앱 RRF 병합과 Cross-Encoder 리랭킹 | `knowledge` 스키마(`knowledge_rw`), `litellm` |
| **`ops-mcp`** | `backend/ops/mcp/` | 사내 RDB 읽기 VIEW 3종, 공휴일 조회, 승인 기반 웹훅 발송 | `ops.v_*` 읽기 전용 VIEW(`mcp_readonly`), 독립 이미지·독립 `uv.lock`·독립 `.venv` (워크스페이스 비의존) |

---

## 2. 데이터와 권한 경계

- PostgreSQL 17 단일 인스턴스를 `ops`(업무 데이터·아웃박스·체크포인트)와 `knowledge`(원문 앵커·RAG 청크) 스키마로 나눕니다.
  - **`ops` 스키마 (앱 9테이블 + 체크포인터 3테이블 + MCP 뷰 3종)**: `departments`, `employees`, `users`, `board_posts`, `policies`, `policy_revisions`, `domain_outbox`, `chat_threads`, `chat_audit_logs`, LangGraph `checkpoints*`, 그리고 `mcp_readonly` 전용 읽기 뷰 3종(`v_employee_ops_profile`, `v_active_board_posts`, `v_active_policies`).
  - **`knowledge` 스키마 (2테이블, 뷰 없음)**: 단일 앵커 `source_documents`(`raw_body` 원문 정본 + 서빙/시도 직교 2축 상태)와 `rag_chunks`(`extensions.halfvec(1024)` + `FK ON DELETE CASCADE`).
- 전 11개 앱 테이블 PK와 `chat_audit_logs.turn_id`는 순수 Python RFC 9562 단조 `UUIDv7`(`backend/shared/src/shared/contracts/ids.py`)을 사용해 앱 소유 DB 시퀀스를 `0`건으로 유지합니다.
- `ops_api_rw`, `knowledge_rw`, `mcp_readonly` 세 Role은 자기 영역 밖 테이블에 접근할 수 없으며, `public`과 `ops.alembic_version` 권한은 모두 회수합니다(`knowledge` 시퀀스 GRANT도 제거).
- PostgreSQL 컨테이너는 `mem_limit: 512m` 상한에 맞춰 `infra/postgres/postgresql.conf`(`max_connections = 50`, `shared_buffers = 128MB`, `work_mem = 4MB`, `maintenance_work_mem = 32MB`, `autovacuum_work_mem = 32MB`, `autovacuum_max_workers = 2`)로 메모리와 커넥션을 캡핑합니다. 1x 스택 최대 커넥션 합계는 `34`(superuser 예약 제외 47 미만)입니다.
- 전 5개 백엔드 앱 서비스(`ops-api`, `outbox-publisher`, `index-worker`, `knowledge-api`, `ops-mcp`)는 SQLAlchemy 2.0 Async(`postgresql+psycopg://`)를 씁니다. SDK 계약상 `psycopg_pool`이 필요한 `ops-api` LangGraph 체크포인터 1곳만 예외로 둡니다.
- `python -m db_migrations.runner`가 세션 단위 advisory lock 아래에서 `alembic upgrade head` → LangGraph 체크포인터 초기화 → 3-Role `GRANT`/`REVOKE`를 한 번에 처리합니다. 클린 베이스라인(`0001_v0_1_0_initial`)은 데이터 손실을 막기 위해 `downgrade()`를 막아 두었습니다.
- 코드는 `uv workspace`(`backend/shared`, `backend/ops/{common,api,outbox-publisher}`, `backend/knowledge/{common,api,index-worker}`, `db/migrations`)와 완전 독립 패키지(`backend/ops/mcp`, `frontend/web`)로 분리하고, `tests/unit/test_import_isolation.py`의 AST·서브프로세스 검사 및 CI 패키지별 `--isolated` 검증으로 서비스 간 금지 import와 의존성 누수를 차단합니다.

---

## 3. 주요 설계 결정 (ADR)

### ADR-1: 아웃박스 + 2큐 비동기 RAG 동기화 및 행 락 직렬화
- **결정**: 쓰기 API는 원본과 `ops.domain_outbox`만 한 트랜잭션에 저장하고, `outbox-publisher`는 단일 `available_at NOT NULL` 축과 단일 CTE `claim_outbox_batch`(`FOR UPDATE SKIP LOCKED`)로 선점·만료 회수·만료 `DEAD_LETTER`를 1회 DB 왕복으로 처리해 RabbitMQ(`upsert`/`delete` 2큐 분리)로 발행합니다. 런타임 코드(`backend/`)에서 `pg_advisory_xact_lock`을 전면 제거하고 테이블 행 락으로 직렬화합니다.
  - **`ops.policies` 2테이블(단방향 FK) + 0-`SAVEPOINT` 행 락**: `policy_revisions.policy_id -> policies.id` 단방향 FK 구조에서 기존 코드 개정은 단일 원자적 `UPDATE ... RETURNING`(`FOR NO KEY UPDATE`), 비활성화는 활성 행(`current_version IS NOT NULL`) 한정 `SELECT ... FOR NO KEY UPDATE`, 최초 생성은 `INSERT ... ON CONFLICT (doc_code) DO NOTHING RETURNING id`(0건 경합 패자는 `409 version_conflict`)로 직렬화합니다.
  - **`knowledge.source_documents` Fast-Path 단일 앵커 행 락 + 2축 워터마크**: `index-worker`는 기존 문서 `SELECT ... FOR UPDATE` Fast-Path(0건 시에만 `INSERT ... ON CONFLICT DO NOTHING` 후 재조회) 안에서 물리 `DELETE + INSERT`로 `rag_chunks`를 교체하고, 서빙 축(`serving_*`)과 시도 축(`last_attempt_*`)을 직교 분리해 지연된 구버전 성공이 최신 `FAILED`/`DEAD_LETTER`를 덮어쓰지 않도록 보호합니다.
- **이유**: 무거운 임베딩 지연이 CRUD 응답을 막지 않게 하고, 삭제가 대량 색인 뒤에 밀리지 않으며, 해시 충돌 가능성이 있는 세션/트랜잭션 advisory lock과 `is_active = FALSE` 청크 누적·GC 복잡도를 제거했습니다.

### ADR-2: 단일 ReAct(`ops-chat`) · 8턴 윈도우 · 120초 TTL 락
- **결정**: 별도 의도 분류기나 LLM 대화 요약 없이 단일 모델의 Native Tool Calling, 최근 8턴 경계 안전 슬라이딩 윈도우, 120초 TTL Redis Lua CAS 락을 씁니다.
- **이유**: 의도 라우터는 오분류와 지연만 늘리고, LLM 요약은 사내 규정 금액·수치를 왜곡할 위험이 있습니다. 체크포인터와 감사 로그에는 전체 원문을 남기고 모델 호출 시점에만 최근 8턴을 자릅니다.

### ADR-3: 비침투 관측성 (`structlog` · Prometheus · Langfuse)
- **결정**: 워크스페이스 서비스는 `structlog` JSON 로깅(`shared.runtime.logging`)을, 독립 이미지인 `ops-mcp`는 의존성 최소화를 위해 동일 JSON 스키마·마스킹 계약의 자체 포맷터(`McpJsonFormatter`)를 쓰고 전 서비스가 `X-Trace-Id`를 전파합니다. 채팅·인증·MCP 로그와 Langfuse 트레이스(`ops_api.chat.sse`)에는 `user_id`(UUIDv7)와 `user_key`를 병기합니다.
- **이유**: 비즈니스 노드가 관측 SDK에 묶이지 않게 하고, 운영자가 `X-User-Id` 기준으로 3AM 장애 추적을 즉시 수행하면서도 Langfuse 미설정·장애 시 fail-open No-Op로 채팅 응답을 보호합니다.

### ADR-4: 경량 인프라 어댑터 유지
- **결정**: `sse-starlette`, `prometheus-fastapi-instrumentator`, `redis-py Lock`, `Celery`/`FastStream`, `tenacity` 대신 얇은 자체 어댑터를 유지합니다.
- **이유**: 각 라이브러리가 단일 SSE 락 해제 소유권, 격리된 메트릭 레지스트리, 비블로킹 CAS 락, 서비스 간 import 격리, 앱 계층 외부 호출 무재시도(0회) 계약과 충돌합니다.

### ADR-5: `psycopg_pool` 공식 예외 1경계 (LangGraph 체크포인터) 및 2채널 분리 조회
- **결정**: 전 5개 백엔드 앱 서비스는 SQLAlchemy 2.0 Async로 통일하고, LangGraph 체크포인터(`AsyncPostgresSaver`) 1곳만 `psycopg_pool` 공식 예외로 둡니다. `knowledge-api`는 `bigm` 조회 채널을 제거하고 단일 `REPEATABLE READ READ ONLY` 트랜잭션 안에서 벡터(`halfvec`)·형태소(`tsvector`) 2채널을 SQLAlchemy Core로 순차 조회해 앱 계층 RRF로 병합한 뒤 최종 후보만 `source_documents`와 조인합니다.
- **이유**: 단일 거대 RRF CTE를 소형 분리 쿼리로 바꾸면서 `knowledge-api`의 SQLAlchemy 예외 사유가 사라졌고, `knowledge_common.models` 단일 메타데이터로 `index-worker`와 스키마 정합을 공유할 수 있습니다. 단일 연결 `REPEATABLE READ` 스냅샷으로 1x 커넥션 상한(`34 < 47`)과 동시 재색인 시 스냅샷 일관성을 함께 보장합니다.

### ADR-6: `halfvec(1024)` 벡터 저장과 `source_documents.raw_body` 도메인 자립성
- **결정**: `knowledge.rag_chunks.embedding`에 fp16 `extensions.halfvec(1024)`와 `halfvec_cosine_ops` HNSW 인덱스를 쓰고, `knowledge.source_documents`에 순수 원문 `raw_body`(문서 `DELETE` 시 즉시 `NULL` 파기, 전 조회 경로 `SELECT *` 금지)를 보관합니다.
- **이유**: 512MB PostgreSQL 컨테이너에서 벡터 메모리 점유를 fp32 대비 50% 절감하면서 평가 벤치마크 품질 게이트를 유지하고, `knowledge` 도메인이 크로스 스키마 `ops` 접근 없이 원문 조회·향후 오프라인 재색인을 자립 수행할 수 있게 합니다.

### ADR-7: 멀티모듈 모노레포 (`uv workspace` + `ops-mcp` 독립 격리 + `frontend/web` 점진 확장)
- **결정**: 백엔드는 도메인 중심 `backend/{shared, ops/*, knowledge/*}`와 `db/migrations`의 `uv workspace` + 단일 멀티타깃 Dockerfile(`infra/docker/python.Dockerfile`)로 패키지와 컨테이너 의존성을 물리적으로 격리합니다. `backend/ops/mcp`는 `fastmcp`(`mcp 2.x`)와 `ops-api`(`langchain-mcp-adapters`/`mcp 1.x`) 간 메이저 버전 충돌 및 최소 공격 표면(ADR-3) 유지를 위해 워크스페이스에서 제외하고 독립 `uv.lock`·독립 `Dockerfile`을 유지합니다. `frontend/web`은 단일 앱 구성을 유지하고 향후 `frontend/admin` 착수 시 Node 워크스페이스로 승격합니다. (상세 근거는 [`docs/monorepo-design.md`](monorepo-design.md) 참고)

---

## 4. 보안과 장애 대응 원칙

### 보안 경계
- **사용자 인증 및 역할 인가 (`X-User-Id` · `actor_role`)**: `X-Admin-Key` 공유 비밀키를 제거하고 모든 인증·쓰기 경로를 `ops.users` 기반 `X-User-Id` 단명 세션 조회로 통합했습니다.
  - `ops.users.status != 'ACTIVE'`는 `403 user_inactive`, 게시글·규정 쓰기 경로에서 `actor_role != 'OPERATOR'`는 `403 operator_required`로 Fail-Closed 거부합니다.
  - **운영 배포 전제 (신뢰 리버스 프록시 경계)**: 앱 내부에 로그인·JWT·게이트웨이 서명 검증을 두지 않으므로, 운영 환경(`APP_ENV=production`)은 반드시 `API_BIND_ADDR=127.0.0.1` 내부 바인딩과 앞단 신뢰 리버스 프록시/인증 게이트웨이가 클라이언트 유입 `X-User-Id`를 strip한 뒤 검증된 `user_key`만 주입하는 구성으로 배포해야 합니다. 프로덕션 기동 시 `DEFAULT_USER_ID` 폴백은 차단되며, `GET /api/v1/users/me`는 `switching_enabled=false`, `GET /api/v1/users`는 `items=[]`만 반환해 전사 계정 열거를 차단합니다.
  - 기존 읽기 API(`GET /api/v1/posts`, `/api/v1/policies`, `/api/v1/rag/sync-status`)는 Phase 1에서 무인증 계약을 유지하며 운영 환경에서는 앞단 리버스 프록시 보호를 전제합니다.
- **스레드 IDOR 및 HITL 보호**: `thread_id`는 소문자 하이픈 UUID로 정규화합니다. `POST /api/v1/chat/stream`은 락 획득 전후로 체크포인트와 `ops.chat_threads`의 `user_id`를 두 번 확인(`403`)하고, `POST /api/v1/chat/resume`은 락 전 소유권 검증(`403`, 미존재 스레드 차단) 후 락 안에서 대기 승인 상태와 `approval_id`를 재검증(`409`)합니다.
- **도구 권한 및 프롬프트 격리**: `get_employee_profile`은 LLM 인자에서 사번을 빼고 서버가 `CurrentUser`의 `emp_code`를 직접 넣으며, 비직원 또는 퇴사자(`employment_status != 'ACTIVE'`)이면 MCP 호출 없이 `employee_profile_unavailable`을 반환합니다. `ops.v_employee_ops_profile` 역시 `employment_status = 'ACTIVE'` allowlist로 퇴사자를 차단합니다. 검색 문서는 `<untrusted_retrieved_data>` 태그로 감싸고, `chat_audit_logs.sources_json`에는 원문 발췌 대신 `content_hash` 지문만 보관합니다.
- **웹훅·내부 토큰·시크릿 보호**: 웹훅은 허용 채널 allowlist, `follow_redirects=False`, HITL 승인 필수, SHA-256 `X-Idempotency-Key`로 SSRF와 중복 전송을 막습니다. 내부 서비스 호출은 Bearer 토큰으로 보호하고, JSON 로그는 민감 키와 DSN을 `"[REDACTED]"`로 가리며, `APP_ENV=production`에서는 기본 시크릿이나 무인증 Redis가 설정되면 기동을 막습니다.

### 주요 장애 모드와 격리

| 장애 상황 | 영향 범위 | 격리 및 복구 동작 |
| :--- | :--- | :--- |
| **주 LLM 오류 / 스트림 중 끊김** | 단일 채팅 턴 | 스트림 시작 전 비-타임아웃 429/5xx는 LiteLLM에서 1회 재시도 후, 타임아웃은 즉시 폴백 모델로 전환; 중간 끊김은 `stream_interrupted` 오류 이벤트 송신 |
| **`Infinity` · `knowledge-api` 장애** | RAG 검색만 중단 | 일반 채팅·MCP·CRUD 정상 유지; RAG는 `RAG_SERVICE_UNAVAILABLE` Fail-Closed(추측 답변 차단) |
| **RabbitMQ 장애** | 색인 지연 (CRUD 정상) | `outbox-publisher`가 남은 배치를 `available_at = NOW()`로 즉시 반납하고 지수 백오프로 재시도 |
| **Redis 장애 / 동일 스레드 경합** | 채팅 진입만 제어 | 장애 시 `503`, 동시 요청 시 `409`; 비정상 종료 시 120초 TTL 만료로 회수 |
| **DB 풀 포화 / `ops-api` `SIGTERM`** | 요청 지연 / 활성 SSE | 풀 포화 시 `503 (Retry-After: 5)`; 종료 시 `/ready 503` 전환 후 활성 SSE 드레인 뒤 정리 |
| **Langfuse 장애 / DDL 락 경합** | 관측 중단 / 마이그레이션 | Langfuse는 fail-open No-Op, Alembic은 `lock_timeout=5s`로 운영 락 대기 차단 |

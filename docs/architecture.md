# `ai-agent-ops-flow` Architecture Specification (`v0.1.0`)

| 항목 | 값 |
| :--- | :--- |
| **Version** | `v0.1.0` (`pyproject.toml`, `mcp_server/pyproject.toml`, `app/shared/runtime/version.py`, `app/static/js/config.js`) |
| **Initial Schema Revision** | `0001_v0_1_0_initial` (`migrations/versions/0001_v0_1_0_initial.py`) |
| **Companion Docs** | [README.md](../README.md) (개요·흐름·트레이드오프·실행) · [CONTRIBUTING.md](../CONTRIBUTING.md) (패키지·계층·코드 규칙) |

이 문서는 `ai-agent-ops-flow` `v0.1.0`의 서비스 경계, DB 접근 및 마이그레이션 계약, 런타임 안전장치, 아키텍처 의사결정 기록(ADR), 보안 위협 모델, 장애 복구 동작, 확장 임계선을 정리한 기술 명세입니다.

---

## 1. 시스템 구성과 서비스 경계

로컬 Docker Compose와 운영 환경은 동일한 5개 애플리케이션 서비스, 5개 인프라 구성요소, 1개 초기화용 원샷 마이그레이션 컨테이너로 동작합니다.

```mermaid
flowchart LR
    Client["Client / Web Console"]

    subgraph Ops["Ops Domain (Role: ops_api_rw, Schema: ops)"]
        API["api:8000\nFastAPI + 5-Node LangGraph + /metrics"]
        Relay["outbox-relay\n2-Phase Outbox Publisher"]
    end

    subgraph Knowledge["Knowledge Domain (Role: knowledge_rw, Schema: knowledge)"]
        Worker["rag-worker\nKiwi + Chunking + Batch UPSERT"]
        Retrieval["retrieval-service:8002\n3-Channel Hybrid RRF + Rerank"]
    end

    subgraph Tool["MCP Domain (Role: mcp_readonly, 독립 이미지)"]
        MCP["mcp-server:8001\nFastMCP (ops VIEW 3종 전용)"]
    end

    subgraph AIGateway["AI Gateway & Local ML"]
        LiteLLM["litellm:4000\nConfig-Only + Redis DB1"]
        Infinity["infinity:7997\nbge-m3 + bge-reranker-v2-m3 INT8 ONNX"]
    end

    subgraph Infra["Core Infrastructure"]
        PG[("postgres:5432\nPG 17: ops / knowledge / extensions")]
        Redis[("redis:6379\nDB0 Lock / DB1 Gateway")]
        RMQ[("rabbitmq:5672\n5 Queues: Upsert / Delete / Retry / DLQ")]
    end

    Client -->|"HTTP / SSE"| API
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

### 패키지 경계와 Import 격리

- `app/shared/`: 다중 도메인(`ops` + `knowledge`) 공용 계층 전용(`contracts/`, `runtime/`, `http/`, `db/`, `broker/`). 역방향 도메인 import를 금지합니다.
- `app/ops/`: `ops` 스키마 경계. `common/`(도메인 공용), `api/`(`api` 서비스, Vertical Slice 3계층), `worker/`(`outbox-relay`)로 나눕니다.
- `app/knowledge/`: `knowledge` 스키마 경계. `common/`(도메인 공용), `api/`(`retrieval-service`, Vertical Slice 3계층), `worker/`(`rag-worker`)로 나눕니다.
- `mcp_server/`: `app/`에 전혀 의존하지 않는 독립 빌드·독립 `.venv`·독립 Docker 이미지.
- 로컬 Compose에서는 빌드 캐시 효율을 위해 `app/` 4개 서비스가 루트 `Dockerfile`(비루트 `appuser` UID `10001`)을 공유하고, `tests/unit/test_import_isolation.py`의 서브프로세스 프로브로 5개 서비스 간 런타임 import 격리를 CI에서 강제합니다.

---

## 2. 데이터 접근 매트릭스와 마이그레이션 계약

업무·워커·뷰 조회 4개 서비스는 **SQLAlchemy 2.0 Async (`postgresql+psycopg://`)**로 표준화하고, 3채널 Hybrid RRF SQL을 실행하는 `retrieval-service`와 SDK 계약상 `psycopg_pool`이 필요한 `api` LangGraph Checkpointer 2곳만 공식 예외로 둡니다. 모든 서비스는 `prepare_threshold=None`을 적용해 PgBouncer Transaction Pooling과 코드 분기 없이 호환됩니다.

| 서비스 | DB Role | 데이터 접근 구현 | `search_path` / 타임아웃 | 풀 상한 |
| :--- | :--- | :--- | :---: | :---: |
| **`api` (Ops)** | `ops_api_rw` | SQLAlchemy 2.0 Async | `ops` (`15s` / idle `30s`) | `6` (`4 + 2`) |
| **`api` (LangGraph)** | `ops_api_rw` | `psycopg_pool` **(예외)** | `ops` (`15s` / idle `30s`) | `8` (`autocommit=True`) |
| **`outbox-relay`** | `ops_api_rw` | SQLAlchemy 2.0 Async | `ops` (`15s` / idle `30s`) | `2` (`1 + 1`) |
| **`rag-worker`** | `knowledge_rw` | SQLAlchemy 2.0 Async | `knowledge, extensions` (`15s` / idle `30s`) | `4` (`2 + 2`) |
| **`retrieval-service`** | `knowledge_rw` | `psycopg_pool` **(예외)** | `knowledge, extensions` (`15s` / idle `30s`) | `6` |
| **`mcp-server`** | `mcp_readonly` | SQLAlchemy 2.0 Async Core | `ops` (`10s` / idle `30s`, VIEW 3종) | `4` (`2 + 2`) |
| **합계** | — | 공통 옵션: `pool_timeout=5s`, `recycle=1800s`, `pre_ping=True`, `use_lifo=True` | `public` 회수 · `ops.alembic_version` `REVOKE ALL` | **`30`** (PG `max_connections=100`) |

### 단일 마이그레이션 부트스트랩 (`python -m migrations.runner`)

1. `MIGRATION_DB_DSN`(PgBouncer 우회 직접 연결)에서 세션 단위 `pg_advisory_lock`을 획득합니다.
2. 동기 `NullPool` 엔진으로 `alembic upgrade head`를 실행합니다. `connect` 훅에서 `SET statement_timeout = 0`과 `search_path`를 커밋하고, `begin` 훅에서 `SET LOCAL lock_timeout = '5s'`를 걸어 운영 DDL 락 대기를 5초 이내로 차단합니다.
3. 별도 `autocommit=True` 커넥션에서 LangGraph `AsyncPostgresSaver.setup()`을 실행해 체크포인터 테이블을 멱등 초기화합니다.
4. `ops_api_rw`, `knowledge_rw`, `mcp_readonly` 3개 Role에 최소 권한을 부여하고, `ops.alembic_version` 테이블 권한은 3개 Role 및 `PUBLIC`에서 회수합니다(`SQLSTATE 42501`).
5. 초기 리비전(`0001_v0_1_0_initial`)은 데이터 손실 방지를 위해 `downgrade()`를 차단하며, `OpsBase` 모델 드리프트는 `alembic check`로, `KnowledgeBase` 2개 테이블은 `tests/integration/test_alembic_and_orm.py`의 `information_schema` 비교 테스트로 검증합니다.

---

## 3. 핵심 런타임 설계

### 3.1 이벤트 기반 CRUD ↔ RAG 동기화

- **불변 논리 키와 단조 정합성**: 게시글은 `(BOARD_POST, board_posts.id)`, 규정집은 `(POLICY_DOC, doc_code)`를 불변 `source_key`로 사용합니다. 규정집은 삭제 후 재제정 시 `COALESCE(MAX(version), 0) + 1`로 버전을 계속 올립니다. `rag-worker`는 `(source_version, op_rank)` (`UPSERT=0`, `DELETE=1`) 순서만 받아들여 구버전 `UPSERT`가 최신 `DELETE`를 덮어쓰는 역전을 막습니다.
- **2큐 HoL(Head-of-Line) 우회**: RabbitMQ 토픽 익스체인지 `ops.knowledge.events` 아래 `rag.index.upsert`(prefetch 1, 재시도 TTL 30초)와 `rag.index.delete`(prefetch 8, 재시도 TTL 10초) Quorum 큐를 분리하고, 재시도 소진 메시지는 `rag.index.dlq`로 보냅니다. 삭제는 ML 호출 없이 독립 채널에서 바로 비활성화합니다.
- **메모리·페이로드 보호**: Outbox 이벤트 크기는 200KiB로 제한하며(트랜잭션 진입 전 사전 검사 + 직렬화 검사 이중 방어), 발행 완료 후 `payload_json = NULL`로 비워 TOAST 비대화를 막습니다. `rag-worker`는 `pg_advisory_xact_lock` 아래 구버전 청크를 비활성화하고 32행 분할 배치 UPSERT로 새 청크를 반영합니다.

### 3.2 2-Stage 3채널 Hybrid RAG (`retrieval-service`)

1. 전체 요청에 `asyncio.timeout(14.5)`를 걸고, 쿼리 임베딩(`LiteLLM` → `Infinity` `BAAI/bge-m3`)과 `kiwipiepy` 형태소 분석을 `asyncio.gather()`로 병렬 실행합니다.
2. **Stage 1 (3채널 RRF SQL)**: `SET LOCAL statement_timeout = '3s'` 하에 `WHERE is_active = TRUE` Partial Index를 타는 3개 채널 — `pgvector` HNSW(`hnsw.iterative_scan = 'relaxed_order'`), Kiwi `tsvector` GIN, `pg_bigm` GIN — 결과를 RRF(`k=60`)로 합쳐 상위 12개(`RERANK_TOP_K=12`) 후보를 뽑습니다.
3. **Stage 2 (Cross-Encoder Rerank + Abstention)**: 잔여 예산이 `1.0s` 미만이면 즉시 `RAG_SERVICE_UNAVAILABLE`로 Fail-Closed 처리합니다. 예산이 충분하면 `Infinity`(`BAAI/bge-reranker-v2-m3`, `num_retries=0`)로 재정렬해 점수 `>= 0.35` 상위 0~5건을 반환합니다. 통과 문서가 없으면 `NO_RELEVANT_DOCUMENTS`를 돌려 추측 답변을 막습니다.

### 3.3 5노드 Bounded ReAct 에이전트와 HITL

```mermaid
flowchart TD
    START(("START")) --> Prep["prepare_turn"]
    Prep --> Reasoner["agent_reasoner\n(ops-chat + 8턴 슬라이딩 윈도우)"]
    Reasoner -->|"읽기 도구"| ExecRead["execute_read_tools\n(RAG / MCP Read 병렬 실행)"]
    Reasoner -->|"쓰기 도구"| ExecWrite["execute_write_tool\n(interrupt 승인 → MCP Write)"]
    Reasoner -->|"최종 답변 / 상한 도달 / RAG 장애"| Finalize["finalize_turn"]
    ExecRead -->|"대기 쓰기 도구 있음"| ExecWrite
    ExecRead -->|"없음"| Reasoner
    Resume(("POST /api/v1/chat/resume")) -.->|"Command(resume)"| ExecWrite
    ExecWrite -->|"남은 쓰기 도구 있음"| ExecWrite
    ExecWrite -->|"비었음"| Reasoner
    Finalize --> END(("END"))
```

- **반복·스트리밍 가드레일**: `max_iterations=3`(상한 도달 시 도구 없이 수집된 근거만으로 답변), 읽기 도구 다건 병렬 실행, 쓰기 도구 1건씩 `interrupt()`로 승인 대기(결정적 SHA-256 `approval_id` 및 `X-Idempotency-Key`). `STREAMABLE_NODES`(`agent_reasoner`, `finalize_turn`)에서만 사용자에게 토큰을 보내고 `thinking`/`reasoning_content` 및 `tool_calls` 동반 중간 텍스트를 차단합니다.
- **경계 안전 슬라이딩 윈도우**: `AsyncPostgresSaver`와 `ops.chat_audit_logs`에는 전체 원문을 남기고, 모델 호출 시점에만 `trim_conversation_window(messages, max_turns=8)`로 최근 8턴을 자릅니다. `HumanMessage` 경계 기준으로 잘라 선행 `SystemMessage`, `AIMessage(tool_calls)` + `ToolMessage` 쌍, 진행 중인 HITL 턴을 깨지 않습니다.

### 3.4 분산 락, 90s Graceful Shutdown, 관측성

- **분산 락**: `RedisThreadLock`이 Redis `db 0`에서 `EVALSHA` Lua CAS(`SET NX PX 120000` + owner 검증 `DEL`)로 같은 `thread_id`의 동시 스트림을 직렬화합니다(`409 thread_locked`). SSE 스트림 종료·연결 끊김·드레인 시 즉시 락을 해제하고, 15초마다 `: keepalive\n\n`을 전송합니다.
- **종료 예산 (`73s < 90s` `stop_grace_period`)**:
  ```text
  0s      5s                                    60s      65s    68s      73s            90s
  |-------|-------------------------------------|--------|------|--------|--------------|
   lame    SSE Active Stream Drain (최대 55s)    Uvicorn  obs.   Pools    안전 여유      SIGKILL
   duck    (만료 시 server_shutdown 송신·해제)     버퍼(5s) 종료   정리(5s) (17s)
   (/ready                                                (3s
   503)                                                   daemon)
  ```
- **로깅 · 지표 · Langfuse**:
  - 전 5개 앱 서비스가 부팅 첫 줄부터 JSON 로그를 출력하며, 민감 키와 DSN 자격증명을 `"[REDACTED]"`로 마스킹합니다. 서비스 간 요청 추적은 W3C 32-hex `X-Trace-Id`로 연결합니다.
  - `api` `GET /metrics`는 격리된 `CollectorRegistry`로 8종 지표(활성 SSE Gauge, 요청·RAG 장애·DB 풀 고갈·락 장애 Counter 4종, REST·SSE 수명·TTFT Histogram 3종)를 제공합니다.
  - Langfuse v5 어댑터(`app/ops/api/infra/observability.py`)는 `app/ops/api/chat/sse.py` 진입점 1곳에서만 `obs.trace_span()`과 `LiteLLMAwareCallbackHandler`를 연결합니다. 미설정·장애 시 fail-open No-Op로 동작하고, 종료 시 3초 데몬 스레드로 격리해 프로세스 정지를 막습니다.

---

## 4. 아키텍처 의사결정 기록 (ADR)

### ADR-1: 데이터 접근(`SQLAlchemy 2.0 Async`) 및 `Alembic` 표준화
- **결정**: `api`, `outbox-relay`, `rag-worker`, `mcp-server` 4개 서비스에 단일 드라이버(`postgresql+psycopg://`) 기반 SQLAlchemy 2.0 Async를 적용하고, 스키마 관리는 `migrations/runner.py`가 조율하는 Alembic으로 일원화합니다.
- **기각한 대안**: 전 서비스 Raw `psycopg 3` 유지(스키마 드리프트 검증 부재), `asyncpg` 혼용(LangGraph·`retrieval-service`와 드라이버 이원화), `migrations/env.py` 비동기 엔진(`pytest-asyncio` 루프 충돌).
- **한계와 재검토 조건**: `KnowledgeBase` 2테이블과 `ops` VIEW 3종은 `alembic check` 대상에서 제외하고 통합 테스트로 보완합니다. `knowledge` 스키마 테이블이 5개 이상으로 늘어나거나 DB를 물리 분리할 때 `knowledge` 전용 Alembic 설정을 추가합니다.

### ADR-2: `structlog` 어댑터 · Prometheus 8종 지표 · 비침투 Langfuse 어댑터
- **결정**: `structlog.stdlib.ProcessorFormatter`로 stdlib·서드파티(`uvicorn`, `sqlalchemy`, `httpx`, `aio_pika`) 로그를 단일 JSON 파이프라인으로 통합하고, Langfuse 추적은 `sse.py` 진입점 1곳에만 둡니다.
- **기각한 대안**: 비즈니스 노드·클라이언트 전반에 수동 `observed_span()` 배치(비즈니스 로직과 관측 SDK 결합), 전 서비스 OTel Collector 도입(로컬 6.5GiB RAM 예산 초과).
- **한계와 재검토 조건**: `mcp-server`는 `app/shared/` 비의존 경계를 지키기 위해 동등한 JSON 로거(`mcp_server/core/logging.py`)를 자체 구현하고 단위 테스트로 스키마·마스킹 동등성을 검증합니다. 서비스 간 p99 워터폴 분산 추적이 필요해지면 W3C `traceparent` + OTel Collector로 확장합니다.

### ADR-3: 공식 기술적 예외 2경계 (`retrieval-service` · LangGraph Checkpointer `psycopg_pool`)
- **결정**: `retrieval-service`와 `api`의 LangGraph Checkpointer 풀 2곳만 `psycopg_pool.AsyncConnectionPool`을 직접 사용합니다.
- **근거**: `retrieval-service`는 `kiwipiepy`만 약 600MiB를 점유하는 768MiB 메모리 제한 안에서 PG 네이티브 3채널 RRF CTE를 실행하므로 `sqlalchemy`·`alembic` 로드를 원천 차단해야 합니다. LangGraph `AsyncPostgresSaver`는 SDK 생성자 계약상 `psycopg_pool`을 요구합니다.
- **재검토 조건**: LangGraph가 SQLAlchemy Async 체크포인터를 공식 지원하거나 `retrieval-service`를 별도 검색 엔진으로 전환할 때 재검토합니다.

### ADR-4: 경량 인프라 어댑터 유지 및 단일 `Dockerfile` 정책
- **결정**: 아래 외부 라이브러리는 핵심 운영 계약과 충돌해 채택하지 않고 경량 어댑터를 유지합니다.
  - `sse-starlette` → `sse.py` 단일 락 해제 소유자(`LockReleasingStreamingResponse`) 및 15초 keepalive와 충돌
  - `prometheus-fastapi-instrumentator` → 전역 `REGISTRY` 오염 및 REST/SSE 지표 혼입
  - `redis-py Lock` / `aioredlock` → 비블로킹 단발 `SET NX PX` + owner 검증 `DEL` 계약과 불일치
  - `FastStream` / `Celery` → `api`의 `aio_pika` 격리 및 `upsert`/`delete` 2커넥션 HoL 분리 훼손
  - `tenacity` → LLM/ML/Webhook 0회 재시도(이중 재시도 차단) 원칙과 충돌
- **단일 `Dockerfile`**: 로컬 Compose에서는 빌드 캐시 효율을 위해 `app/` 4서비스가 단일 이미지를 공유하고 CI 서브프로세스 프로브로 격리를 강제합니다. 운영 Kubernetes 전환 시 `pyproject.toml` extras 기반 멀티타깃 `Dockerfile`로 분리합니다.

### ADR-5: 단일 ReAct(`ops-chat`) · 8턴 슬라이딩 윈도우 · 120s TTL 락
- **결정**: 별도 의도 라우터·2-Tier 채팅 모델·장기 프로필 메모리·LLM 대화 요약·분산 락 하트비트 태스크를 두지 않고, 단일 `ops-chat` Native Tool Calling + 8턴 경계 안전 슬라이딩 윈도우 + `120s` TTL Lua CAS 락으로 유지합니다.
- **근거**: 동일 계열 모델에서 의도 라우터는 추가 홉과 오분류만 늘리고, LLM 요약은 사내 규정 금액·수치 왜곡 위험과 지연을 키웁니다. SSE 최대 드레인(60초)의 2배인 120초 TTL 락과 종료 시 즉시 해제로 하트비트 복잡도 없이 동시성을 안전하게 제어합니다.
- **재검토 조건**: 경량 모델과 고비용 추론 모델을 비용상 분리해야 하거나, 단일 턴 실행이 120초를 넘는 장시간 워크플로가 추가될 때 해당 축만 도입합니다.

---

## 5. 보안 위협 모델과 장애 복구

### 5.1 보안 위협 모델

| 위협 시나리오 | 완화 전략 |
| :--- | :--- |
| **교차 스키마 DB 접근 · 마이그레이션 테이블 노출** | 3-Role 최소권한(`ops_api_rw`, `knowledge_rw`, `mcp_readonly`), `public` 회수, `ops.alembic_version` 전원 `REVOKE ALL`(`42501`) |
| **로그 시크릿·DSN 자격증명 유출** | `app/shared/runtime/logging.py` 및 `mcp_server/core/logging.py`의 재귀 민감 키·DSN 마스킹(`"[REDACTED]"`) |
| **스레드 IDOR · HITL 무단 승인** | 락 획득 전 체크포인트 `metadata["user_id"]`와 `ops.chat_audit_logs.user_id` 이중 소유권 검증(`403`), `X-User-Id` 길이·제어문자 검증(`400`) |
| **간접 프롬프트 인젝션 → 타인 정보 조회** | `get_employee_profile` LLM 스키마에서 `emp_code` 제거 후 서버 측 `user_id` 강제 주입, `<untrusted_retrieved_data>` 태그 격리 |
| **Webhook SSRF · 중복 전송** | `channel_key` allowlist Enum 강제, `follow_redirects=False`, 5초 타임아웃, SHA-256 `X-Idempotency-Key`, HITL 승인 필수 |
| **내부 서비스 무단 호출 · 취약 운영 설정** | 내부 서비스 Bearer 토큰(`INTERNAL_API_TOKEN`, `MCP_API_TOKEN`, `LITELLM_MASTER_KEY`), 쓰기 API `X-Admin-Key`, `APP_ENV=production` 시 기본 시크릿·무인증 `redis://`·`ALLOW_EVAL_SEARCH_MODE=true` 기동 차단 |

#### 포트폴리오 공개 경로와 실서비스 Ingress 차단 경계 (`APP_ENV=production`)

- **포트폴리오 데모 공개 경로**: 공개 시연을 위해 `APP_ENV=production`에서도 `/`, `/docs`, `/redoc`, `/openapi.json`, `/metrics`, `/api/v1/rag/sync-status`, `GET /api/v1/posts`, `GET /api/v1/policies`는 앱 레벨에서 열어둡니다(쓰기 변경은 `X-Admin-Key` 필수). `SecurityHeadersMiddleware`는 `/docs`, `/redoc`만 예외로 두고 나머지 경로에 엄격한 CSP(`script-src 'self'`)와 보안 헤더를 적용합니다.
- **실서비스 배포 시 필수 Ingress 경계**: 외부 L7 Ingress/리버스 프록시에서 `/metrics`, `/docs`, `/redoc`, `/openapi.json`, `/api/v1/rag/sync-status`를 차단하고 `/metrics`는 내부 Prometheus 스크랩만 허용합니다. 콘솔 및 `/api/v1/*` 앞단에는 사내 SSO/OIDC Auth Proxy를 두고, `DEFAULT_USER_ID=""`로 기동해 검증된 신원 헤더 또는 OIDC/JWT 검증으로 전환합니다.

### 5.2 주요 장애 모드와 복구 동작

| 장애 상황 | 영향 범위 | 복구 및 격리 동작 |
| :--- | :--- | :--- |
| **주 LLM `429/503/504` / Mid-Stream 단절** | 단일 채팅 턴 | Pre-Stream은 `ops-chat` → `ops-chat-fallback` 자동 전환; Mid-Stream 조기 EOF는 `require_finish_signal=True`로 감지해 `event: error (stream_interrupted, retryable=true)` 전송 |
| **`Infinity` 또는 `retrieval-service` 장애** | RAG 검색만 중단 | `api /ready 200`·일반 채팅·MCP RDB 정상 유지; `RAG_SERVICE_UNAVAILABLE` Fail-Closed 및 `api_rag_unavailable_total` 증가 |
| **RabbitMQ 장애 / 대량 색인 중 삭제** | 색인 지연 (CRUD 정상) | `outbox-relay` 배치 반납 + `1s→15s` 지수 백오프; `DELETE`는 `rag.index.delete` 독립 큐로 ML 없이 즉시 비활성화 |
| **Redis 장애 / 동일 스레드 동시 요청** | 채팅 진입만 제어 | `api /ready 200` 유지; 장애 시 `503 (lock_backend_unavailable)`, 경합 시 `409 (thread_locked)`, 미해제 비정상 종료 시 120초 TTL 만료 회수 |
| **DB 풀 포화 / `api` `SIGTERM`** | 요청 지연 / 활성 SSE | HTTP 시작 전 `503 (db_pool_exhausted, Retry-After: 5)`, `SIGTERM` 시 `/ready 503` 전환 후 `73s < 90s` 드레인 |
| **Langfuse 장애 / 운영 DDL 락 경합** | 관측 중단 / 마이그레이션 대기 | Langfuse fail-open No-Op + 5초 타임아웃 + 3초 데몬 종료 격리; Alembic `SET LOCAL lock_timeout = '5s'`로 5초 내 실패 |

---

## 6. 운영 전환 패리티, 확장 임계선 및 실측 기준선

### 로컬-운영 무분기 패리티와 확장 임계선

로컬 Compose와 운영 Kubernetes 간 5개 앱 서비스 코드는 분기 없이 동일하게 동작합니다. 운영 전환 시 PgBouncer(Role별 풀링), 물리 분리 Redis(락용 `noeviction` vs 게이트웨이용 `volatile-lru`), 분리 LiteLLM/Infinity, 멀티타깃 `Dockerfile`을 환경변수와 매니페스트로만 연결합니다.

- **이벤트 크기 `> 200KiB`**: S3 Claim-Check 패턴으로 전환
- **CPU `Infinity` `3~5 QPS` 또는 p95 `> 2.0s`**: GPU 노드풀로 분리
- **활성 청크 `10만~50만 건` 또는 WAL 경합**: `KNOWLEDGE_DB_DSN` 물리 분리 및 `HybridRetriever` `Protocol` 구현체(ParadeDB/OpenSearch) 교체
- **`retrieval-service` 3레플리카 이상**: Kiwi `sbg` 경량 모델 또는 토크나이저 사이드카 분리
- **브로커 멀티 컨슈머 팬아웃**: `EventPublisher`/`EventConsumer` `Protocol`을 AWS SNS+SQS 어댑터로 교체

### 실측 기준선 (`Apple Silicon Darwin/arm64`, 10컨테이너 Docker Compose)

- **Hybrid RAG 3모드 비교 (`scripts/eval_benchmark.py`, `data/eval_golden_set.json`, 20문항 × 5버킷)**

| 모드 | Hit@5 (양성 16) | MRR (양성 16) | Negative Abstention (부정 4) | MultiDocAll@5 (교차 4) | 평균 지연 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `vector` | `1.0000` | `0.9688` | `0.0%` (0/4) | `1.0000` | `66.4` |
| `lexical` | `1.0000` | `0.9688` | `0.0%` (0/4) | `1.0000` | `10.6` |
| **`hybrid_rerank`** | **`1.0000`** | **`1.0000`** | **`100.0%` (4/4)** | **`1.0000`** | `1410.7` |

- **자원 예산**: 10컨테이너 RAM 합계 `4.85 GiB` (`< 6.5 GiB` 예산), `infinity` 피크 `2.35 GiB`, 워밍 기동 `7.65s`, `RERANK_TOP_K=12` p95 `1.42s` (`< 2.0s`), 시드 18건 `18/18 SYNCED`, 5개 앱 서비스(+`migration`) 100% 유효 JSON 로그·시크릿 노출 0건.

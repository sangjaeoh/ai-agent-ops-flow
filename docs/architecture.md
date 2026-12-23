# `ai-agent-ops-flow` 아키텍처 개요 (`docs/architecture.md`)

> 라우터 진입부터 서비스 내부 분기까지의 실행 흐름은 [`docs/flows.md`](flows.md)에 있습니다.

---

## 1. 시스템 구성

애플리케이션 서비스 5개, 인프라 5개, 초기화용 마이그레이션 러너 1개로 돌아갑니다.

```mermaid
flowchart LR
    Client["Client / Web Console"]

    subgraph Ops["Ops Domain (Role: ops_api_rw, Schema: ops)"]
        API["api:8000\nFastAPI + 5-Node LangGraph + /metrics"]
        Relay["outbox-relay\nOutbox Publisher"]
    end

    subgraph Knowledge["Knowledge Domain (Role: knowledge_rw, Schema: knowledge)"]
        Worker["rag-worker\nKiwi + Chunking + Batch UPSERT"]
        Retrieval["retrieval-service:8002\n3-Channel Hybrid RRF + Rerank"]
    end

    subgraph Tool["MCP Domain (Role: mcp_readonly, 독립 이미지)"]
        MCP["mcp-server:8001\nFastMCP (ops VIEW 3종 전용)"]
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

| 서비스 | 역할 | 접근 경계 |
| :--- | :--- | :--- |
| **`api`** | 웹 콘솔, 게시글·규정 CRUD, 채팅 SSE·5노드 ReAct 에이전트, `/metrics` | `ops` 스키마(`ops_api_rw`), Redis 락, `retrieval-service`·`mcp-server`·`litellm` 호출 |
| **`outbox-relay`** | `ops.domain_outbox`를 폴링해 RabbitMQ `upsert`/`delete` 큐로 발행 | `ops` 스키마(`ops_api_rw`), RabbitMQ |
| **`rag-worker`** | 큐 이벤트를 소비해 청킹·Kiwi 형태소 분석·임베딩 후 `knowledge.rag_chunks` 갱신 | `knowledge` 스키마(`knowledge_rw`), RabbitMQ, `litellm` |
| **`retrieval-service`** | 벡터·형태소·부분일치 3채널 RRF 검색과 Cross-Encoder 리랭킹 | `knowledge` 스키마(`knowledge_rw`), `litellm` |
| **`mcp-server`** | 사내 RDB 읽기 VIEW 3종, 공휴일 조회, 승인 기반 웹훅 발송 | `ops.v_*` 읽기 전용 VIEW(`mcp_readonly`), 독립 이미지·독립 `.venv` (`app.*` 비의존) |

---

## 2. 데이터와 권한 경계

- PostgreSQL 하나를 `ops`(업무 데이터·아웃박스·체크포인트)와 `knowledge`(RAG 청크·동기화 상태) 스키마로 나눕니다. `ops_api_rw`, `knowledge_rw`, `mcp_readonly` 세 Role은 자기 영역 밖 테이블에 접근할 수 없고, `public`과 `ops.alembic_version` 권한은 모두 회수합니다.
- 업무·워커·MCP 4개 서비스는 SQLAlchemy 2.0 Async(`postgresql+psycopg://`)를 씁니다. 3채널 RRF CTE를 돌리는 `retrieval-service`와 SDK 계약상 `psycopg_pool`이 필요한 `api` LangGraph 체크포인터 2곳만 예외로 둡니다.
- `python -m migrations.runner`가 세션 단위 advisory lock 아래에서 `alembic upgrade head` → LangGraph 체크포인터 초기화 → 3-Role `GRANT`/`REVOKE`를 한 번에 처리합니다. 초기 리비전(`0001_v0_1_0_initial`)은 데이터 손실을 막기 위해 `downgrade()`를 막아 두었습니다.
- 코드는 `app/shared/`(다중 도메인 공용), `app/ops/`, `app/knowledge/`, `mcp_server/`(완전 독립)로 나누고, `tests/unit/test_import_isolation.py`의 서브프로세스 검사로 서비스 간 금지 import를 차단합니다.

---

## 3. 주요 설계 결정 (ADR)

### ADR-1: 아웃박스 + 2큐 비동기 RAG 동기화
- **결정**: 쓰기 API는 원본과 `ops.domain_outbox`만 한 트랜잭션에 저장하고, `outbox-relay` → RabbitMQ(`upsert`/`delete` 2큐 분리) → `rag-worker`로 색인을 비동기 처리합니다.
- **이유**: 무거운 임베딩 지연이 CRUD 응답을 막지 않게 하고, 삭제가 대량 색인 뒤에 밀리지 않게 분리했습니다. 워커는 `(source_version, op_rank)` 순서로 구버전 역전을 차단합니다.

### ADR-2: 단일 ReAct(`ops-chat`) · 8턴 윈도우 · 120초 TTL 락
- **결정**: 별도 의도 분류기나 LLM 대화 요약 없이 단일 모델의 Native Tool Calling, 최근 8턴 경계 안전 슬라이딩 윈도우, 120초 TTL Redis Lua CAS 락을 씁니다.
- **이유**: 의도 라우터는 오분류와 지연만 늘리고, LLM 요약은 사내 규정 금액·수치를 왜곡할 위험이 있습니다. 체크포인터와 감사 로그에는 전체 원문을 남기고 모델 호출 시점에만 최근 8턴을 자릅니다.

### ADR-3: 비침투 관측성 (`structlog` · Prometheus · Langfuse)
- **결정**: `app/` 기반 서비스는 `structlog` JSON 로깅을, 독립 이미지인 `mcp-server`는 의존성 최소화를 위해 동일 JSON 스키마·마스킹 계약의 자체 포맷터(`McpJsonFormatter`)를 쓰고 전 서비스가 `X-Trace-Id`를 전파합니다. Langfuse 추적은 `app/ops/api/chat/sse.py` 진입점 한 곳에만 둡니다.
- **이유**: 비즈니스 노드가 관측 SDK에 묶이지 않게 하고, Langfuse 미설정·장애 시에도 채팅 응답이 멈추지 않도록 fail-open No-Op로 격리했습니다.

### ADR-4: 경량 인프라 어댑터 유지
- **결정**: `sse-starlette`, `prometheus-fastapi-instrumentator`, `redis-py Lock`, `Celery`/`FastStream`, `tenacity` 대신 얇은 자체 어댑터를 유지합니다.
- **이유**: 각 라이브러리가 단일 SSE 락 해제 소유권, 격리된 메트릭 레지스트리, 비블로킹 CAS 락, 서비스 간 import 격리, 앱 계층 외부 호출 무재시도(0회) 계약과 충돌합니다.

### ADR-5: `psycopg_pool` 공식 예외 2경계
- **결정**: `retrieval-service`와 LangGraph 체크포인터만 SQLAlchemy 대신 `psycopg_pool`을 직접 씁니다.
- **이유**: `retrieval-service`는 SQLAlchemy/Alembic 로드를 피한 채 PG 네이티브 RRF SQL을 실행하고, LangGraph `AsyncPostgresSaver`는 생성자 계약상 `psycopg_pool`을 요구합니다.

---

## 4. 보안과 장애 대응 원칙

### 보안 경계
- 스레드 IDOR과 HITL 무단 승인을 막기 위해 `POST /api/v1/chat/stream`은 신규 스레드 선점 경합까지 차단하도록 락 획득 전후로 체크포인트와 감사 로그의 `user_id`를 두 번 확인(`403`)하고, `POST /api/v1/chat/resume`은 락 전 소유권 검증(`403`, 미존재 스레드 차단) 후 락 안에서 대기 승인 상태와 `approval_id`를 재검증(`409`)합니다.
- `get_employee_profile`은 LLM 인자에서 사번을 빼고 서버가 `user_id`를 직접 넣습니다. 검색 문서는 `<untrusted_retrieved_data>` 태그로 감싸 프롬프트 인젝션과 분리합니다.
- 웹훅은 허용 채널 allowlist, `follow_redirects=False`, HITL 승인 필수, SHA-256 `X-Idempotency-Key`로 SSRF와 중복 전송을 막습니다.
- 내부 서비스 호출은 Bearer 토큰, 쓰기 API는 `X-Admin-Key`로 보호합니다. JSON 로그는 민감 키와 DSN을 `"[REDACTED]"`로 가리고, `APP_ENV=production`에서는 기본 시크릿이나 무인증 Redis가 설정되면 기동을 막습니다.

### 주요 장애 모드와 격리

| 장애 상황 | 영향 범위 | 격리 및 복구 동작 |
| :--- | :--- | :--- |
| **주 LLM 오류 / 스트림 중 끊김** | 단일 채팅 턴 | 스트림 시작 전 비-타임아웃 429/5xx는 LiteLLM에서 1회 재시도 후, 타임아웃은 즉시 폴백 모델로 전환; 중간 끊김은 `stream_interrupted` 오류 이벤트 송신 |
| **`Infinity` · `retrieval-service` 장애** | RAG 검색만 중단 | 일반 채팅·MCP·CRUD 정상 유지; RAG는 `RAG_SERVICE_UNAVAILABLE` Fail-Closed(추측 답변 차단) |
| **RabbitMQ 장애** | 색인 지연 (CRUD 정상) | `outbox-relay`가 남은 배치를 반납하고 지수 백오프로 재시도 |
| **Redis 장애 / 동일 스레드 경합** | 채팅 진입만 제어 | 장애 시 `503`, 동시 요청 시 `409`; 비정상 종료 시 120초 TTL 만료로 회수 |
| **DB 풀 포화 / `api` `SIGTERM`** | 요청 지연 / 활성 SSE | 풀 포화 시 `503 (Retry-After: 5)`; 종료 시 `/ready 503` 전환 후 활성 SSE 드레인 뒤 정리 |
| **Langfuse 장애 / DDL 락 경합** | 관측 중단 / 마이그레이션 | Langfuse는 fail-open No-Op, Alembic은 `lock_timeout=5s`로 운영 락 대기 차단 |

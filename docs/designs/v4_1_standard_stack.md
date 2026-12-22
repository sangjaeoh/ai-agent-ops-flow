# `ai-agent-ops-flow` v4.1 표준 스택 정립 및 운영·구조 개선 설계 문서

*   **Author:** sangjaeoh
*   **Status:** Implemented
*   **Date:** 2026-12-21
*   **Last Updated:** 2026-12-22
*   **Baseline Design Record:** [docs/designs/v4_architecture.md](v4_architecture.md) (v4.0 구현 정본 무수정 보존)
*   **Companion Specs:** [docs/architecture.md](../architecture.md), [docs/implementation-plan.md](../implementation-plan.md)

---

## Overview

`ai-agent-ops-flow`는 사내 게시판·규정집 관리, Hybrid RAG 검색, 승인 기반(HITL) 도구 호출, 장기 메모리 대화를 제공하는 10컨테이너 이벤트 기반 엔터프라이즈 AI 에이전트 백엔드다. 5개 애플리케이션 서비스(`api`, `outbox-relay`, `rag-worker`, `retrieval-service`, `mcp-server`)와 5개 인프라 컨테이너(`postgres`, `redis`, `rabbitmq`, `litellm`, 자체 호스팅 ONNX INT8 임베딩·리랭크 추론 서버 `infinity`) 및 원샷 `migration` 컨테이너로 구성된다.

런타임 호출 경로는 두 축으로 나뉜다.
*   **쓰기·색인 비동기 경로**: 클라이언트가 `api`에 게시글·규정집을 저장하면 `ops` 스키마 테이블과 `ops.domain_outbox`에 단일 트랜잭션으로 기록되고, `outbox-relay`가 이를 RabbitMQ 5-큐 토폴로지(`upsert`/`delete` 메인·재시도·DLQ)로 발행한다. `rag-worker`는 이벤트를 소비해 한국어 형태소 분석기 `kiwipiepy`와 `litellm` → `infinity` 임베딩을 거쳐 `knowledge.rag_chunks`에 색인한다.
*   **질의·에이전트 동기/SSE 경로**: 사용자가 `api` SSE 엔드포인트로 질의하면 LangGraph 에이전트가 Redis 분산 락 하에서 LiteLLM Proxy(2-Tier 라우팅: `ops-fast`/`ops-main` → `gemini/gemini-3.5-flash-lite`, 폴백 `gemini/gemini-3.1-flash-lite`)로 추론하고, 필요 시 `retrieval-service`(벡터 + FTS + `pg_bigm` 3채널 Hybrid RAG + `infinity` 크로스인코더 리랭크)와 독립 `mcp-server`(읽기 전용 `ops` VIEW 조회, Nager.Date 공휴일 API, 웹훅 도구)를 호출한다.

v4.0은 Phase 1~5 구현과 기본 회귀 193개(전 마커 합계 199개) 테스트 및 정량 벤치마크를 통과했다. v4.1은 v4.0 구현 정본([docs/designs/v4_architecture.md](v4_architecture.md))과 2-Tier 라우팅 모델 구성을 그대로 유지한 채, AI 에이전트·LLM 백엔드 및 일반 백엔드(Spring/Java·FastAPI) 시니어 코드 리뷰와 장기 운영 관점에서 요구되는 **표준 스택 원칙(SQLAlchemy 2.0 Async, Alembic, `structlog`, FastAPI `Depends`)과 SRE·관측·구조 완성도**를 갖추는 증분 개편 설계다.

v4.1의 핵심 원칙은 **표준 스택을 기본값으로 채택하고, SDK 계약이나 핫패스·메모리 불변식상 불가피한 경계에만 Raw `psycopg_pool` 예외를 허용하는 것**이다. 이에 따라 `retrieval-service`(Hybrid RAG 3채널 RRF CTE + `sync_status.py`)와 LangGraph SDK 풀(`psycopg_pool`) 2곳만 기술적 예외로 유지하고, 나머지 4개 서비스(`api`, `outbox-relay`, `rag-worker`, `mcp-server`)를 SQLAlchemy 2.0 Async로 전환하며 코드베이스 감사에서 확인된 SRE·관측·SDK 결합·모듈 비대화 결함을 함께 해소한다.

## The Problem

v4.0은 기능과 정량 벤치마크를 통과했지만, 외부 시니어 코드 리뷰와 장기 운영 관점에서 네 가지 구조적 약점이 드러났다.

1.  **비표준 데이터 접근·마이그레이션·로깅으로 인한 온보딩 및 유지보수 마찰**:
    *   4개 서비스(`api`, `outbox-relay`, `rag-worker`, `mcp-server`)가 ORM·Core 모델 없이 Raw `psycopg 3` SQL 문자열을 직접 조합한다. 145줄 커스텀 SQL 러너([migrations/runner.py](../../migrations/runner.py))는 표준 리비전 그래프·`lock_timeout` 없이 스키마를 관리하며, 마이그레이션 후 스키마 전체 권한을 부여하는 `POST_MIGRATION_GRANTS_SQL` 때문에 `ops_api_rw`가 `ops.schema_migrations` DML 권한까지 상속받는다.
    *   FastAPI 라우터가 `Depends` DI 대신 `request.app.state` 직접 참조와 DB 풀 null 검사 중복(`_require_ops_pool` 3개 라우터 중복 + `chat.py` 인라인 중복)에 의존한다. 또한 `api`([app/ops/server.py](../../app/ops/server.py#L46-L52)), `retrieval-service`([docker-compose.yml](../../docker-compose.yml#L348)), `mcp-server`([mcp_server/server.py](../../mcp_server/server.py#L365-L370))에서 Uvicorn 기본 평문 로거·배너가 JSON stdout에 혼입된다.
2.  **설계 계약과 어긋나는 실제 SRE·관측 결함**:
    *   [app/shared/database.py](../../app/shared/database.py#L20-L59)의 커넥션 풀에 `timeout`이 지정되지 않아 기본 30초 대기로 동작하며 빠른 503 백프레셔 계약과 불일치한다.
    *   [app/ops/main.py](../../app/ops/main.py#L219)의 동기 `obs.flush()`가 종료 타임아웃 가드 바깥에 놓여 있고 Langfuse SDK 클라이언트에 HTTP 타임아웃 상한이 없어, Langfuse 지연 시 90초 Graceful Shutdown 예산을 초과해 `SIGKILL` 종료될 위험이 있다.
    *   [app/ops/api/v1/chat.py](../../app/ops/api/v1/chat.py#L460-L480)는 추론·도구 대기 중 SSE keepalive 주석 프레임을 보내지 않아 L7 프록시 유휴 절단에 취약하며, 매 프레임마다 3개의 `asyncio.Task`를 생성·취소한다.
    *   [app/ops/metrics.py](../../app/ops/metrics.py)에 지연 분포(`Histogram`)가 없어 REST/SSE p95·p99 및 TTFT SLO를 관측할 수 없고, `retrieval-service` 내부 최악 지연(임베딩·DB·리랭크 및 풀 대기 합산)이 `RetrievalClient`(16초)를 초과해 타임아웃 후에도 취소되지 않은 `infinity` 후속 추론 부하가 남는다.
    *   [app/ops/locks.py](../../app/ops/locks.py#L120-L158)는 매 호출마다 Lua 원문을 `EVAL`로 재전송하고, `mcp-server`는 외부 HTTP 호출마다 새 `httpx.AsyncClient`를 생성하며 `/ready` 프로브가 없다.
3.  **업스트림 AI SDK 버전 드리프트 및 내부 구현 결합**:
    *   [pyproject.toml](../../pyproject.toml#L6-L22)과 [mcp_server/pyproject.toml](../../mcp_server/pyproject.toml#L6-L11)에 상한 버전 핀이 없어 `uv.lock`에서 `aio-pika`(10.2.7)·`redis`(8.2.1) 메이저 점프와 `kiwipiepy`(0.20→0.26) OOM 유발 마이너 점프가 발생했다.
    *   [app/ops/observability.py](../../app/ops/observability.py#L105-L273)의 169줄 `@observe()` 상태머신과 테스트는 private 경로(`langfuse._client.observe.get_client`)에 결합되어 있고, [app/ops/llm.py](../../app/ops/llm.py#L45-L73)와 전역 가변 `ContextVar`로 시간적 결합을 이루고 있다.
4.  **대형 파일 비대화 및 외부 진입 문서 부재**:
    *   [app/ops/agent/nodes.py](../../app/ops/agent/nodes.py)(1,176줄)와 [app/ops/api/v1/chat.py](../../app/ops/api/v1/chat.py)(980줄)에 다수 책임이 단일 파일에 몰려 있고, `api`와 `retrieval-service` 간 `TraceIdMiddleware`/`ApiError`가 드리프트했다. 저장소 루트에 `README.md`가 없고 [docs/architecture.md](../architecture.md)에 표준 스택 채택·예외 경계·기각 근거(ADR)가 체계화되어 있지 않다.

## Goals

*   **4개 서비스 SQLAlchemy 2.0 Async 표준화 및 예외 경계 고정**: `api`, `outbox-relay`, `rag-worker`, `mcp-server`를 단일 `psycopg 3` 드라이버 기반 SQLAlchemy 2.0 Async로 전환하고, `app/` 내부 엔진 팩토리는 단일 공유 모듈로 통일한다. `retrieval-service`와 LangGraph SDK 풀만 `psycopg_pool` 예외로 유지하며, 4개 서비스별 서브프로세스 import 격리 테스트로 패키지 경계를 강제한다.
*   **Alembic 스키마 마이그레이션 표준화 및 3-Role 최소 권한 보장**: `migrations/`를 Alembic 기반으로 전환해 `ops` 스키마 드리프트 검증(`alembic check` exit 0)과 기존 v4.0 볼륨 무중단 전이를 지원하고, Alembic 제외 대상(`knowledge` 스키마·VIEW 3종)은 전용 스키마 일치 테스트로 검증한다. 모든 런타임 3-Role에서 마이그레이션 버전 테이블 접근을 거부한다.
*   **단일 JSON 구조화 로깅 및 SRE·관측 결함 해소**: `structlog` 어댑터와 전 HTTP 서비스(`api`, `retrieval-service`, `mcp-server`) 부팅 시점 JSON 로깅 설정으로 모든 stdout 로그를 단일 JSON 스키마·민감 정보 마스킹 정책으로 통합한다. 풀 타임아웃, Langfuse 종료 데몬 스레드 격리, SSE keepalive, REST/SSE/TTFT 분리 Prometheus Histogram, `EVALSHA`, `retrieval-service` 종단간 데드라인, `mcp-server` 공유 HTTP 클라이언트 및 `/ready`를 완료한다.
*   **SDK 결합부 축소 · 모듈 분할 · 포트폴리오 문서화**: 의존성 상한 핀, Langfuse 공개 관찰 API 전환, `llm.py` ↔ `observability.py` 교차 `ContextVar` 제거, SDK 시그니처 계약 가드, `nodes.py`/`chat.py` 모듈 분할, 프로덕션 `assert` 제거, 루트 `README.md` 신설 및 [docs/architecture.md](../architecture.md) 4계층 5필드 ADR 작성을 완료한다.
*   **v4.0 불변식 및 자원 예산 보존**: 2-Tier LLM 라우팅 모델(`gemini/gemini-3.5-flash-lite` / `gemini/gemini-3.1-flash-lite`), 매트릭스 1의 10컨테이너 `< 6.5 GiB` RAM 및 PostgreSQL 커넥션 상한(`1x 30 / 2x api 44`), 공개 HTTP/SSE/RabbitMQ 계약, 전 마커(199+) 회귀 테스트 통과를 유지한다.

## Non-Goals

*   **기술적 예외 경계의 ORM 전환**: `retrieval-service`(Hybrid RAG 3채널 RRF CTE + `sync_status.py`)와 LangGraph `AsyncPostgresSaver`/`AsyncPostgresStore`의 `psycopg_pool` 전환은 제외한다.
*   **v4.0 불변식과 충돌하는 외부 라이브러리 도입**: `sse-starlette`, `FastStream`/`Celery`, `tenacity`, `prometheus-fastapi-instrumentator`, `redis-py Lock`/`aioredlock`은 도입하지 않는다.
*   **근거 없는 선제 최적화**: 저빈도 공휴일 조회용 Nager.Date 인메모리 캐시(이미 로컬 2025–2027 JSON 폴백 보유)와 `app/ops/dependencies.py`의 단일 사용 `app.state` 래퍼 남발은 제외한다.
*   **AI/MCP/ML 핵심 프레임워크 및 모델 교체**: `LangGraph`, `langchain-openai`, `LiteLLM Proxy`(2-Tier Gemini 모델 구성 포함), `FastMCP`, `Infinity`는 현행 유지한다.
*   **컨테이너 빌드 분리 및 추가 인프라 스택**: `app/` 멀티타깃 `Dockerfile` 분리, Prometheus/Grafana 서버, 전 서비스 OTel Collector/Jaeger, OIDC/RBAC 서버, AWS SNS+SQS 어댑터, `app/shared/` 별도 wheel 패키지화는 제외한다.
*   **v4.0 설계 정본 덮어쓰기 및 공개 계약 변경**: [docs/designs/v4_architecture.md](v4_architecture.md)는 v4.0 정본으로 무수정 보존하며, 공개 HTTP 경로·응답 JSON 스키마·SSE 이벤트 이름·RabbitMQ 5-큐 토폴로지·3-Role DB 권한 경계는 변경하지 않는다.

## Open Questions

*   **Gate 4 실측 검증 항목 1 (`rag-worker` 대용량 색인 피크 RAM)**: `rag-worker`가 `kiwipiepy` `cong` 모델(기준 `568.7 MiB`)과 SQLAlchemy 2.0 Async + `greenlet`을 함께 적재한 상태에서 200KiB 근접 문서 청킹·32행 분할 배치 UPSERT 수행 시 `mem_limit: 768m` 내에서 안정 여유를 유지하는지 Gate 4 실측에서 확인한다. 초과 징후 시 `rag-worker` `mem_limit`을 `896m`(총합 `< 6.5 GiB` 내)으로 조정하거나 배치 크기를 축소한다.
*   **Gate 2 실측 검증 항목 2 (`alembic check` PG 17 리플렉션 정규화)**: PostgreSQL 17에서 `ops` Partial Index 2종(`uq_policy_docs_active`, `idx_domain_outbox_pending`)의 `pg_get_expr` 결과와 `compare_server_default=True` 대상 기본값(`'총무팀'::character varying`, `'[]'::jsonb`, `NOW()`, `CURRENT_DATE`)이 `OpsBase` 선언과 오탐 diff 없이 `uv run alembic check` exit 0을 통과하는지 Wave 2에서 실측 확정한다.

## Critical User Journeys (CUJs)

### CUJ 1: 4개 서비스 표준 DB 경로 · 세션 수명주기 보호 · 풀 백프레셔

*   **Given**: 10컨테이너 스택이 기동되어 있고 `api`, `outbox-relay`, `rag-worker`, `mcp-server`가 SQLAlchemy 2.0 Async로, `retrieval-service`와 LangGraph 상태 저장소가 `psycopg_pool` 예외 경계로 동작한다.
*   **When**: 관리자가 규정집 개정(`POST /api/v1/policies`)과 200KiB 초과 게시글 생성(`POST /api/v1/posts`)을 요청하고, 동시에 6명의 사용자가 30초 이상 걸리는 `/api/v1/chat/stream` SSE 세션을 유지하면서 `mcp-server` 읽기 도구 호출, `GET /api/v1/chat/history/{thread_id}`, `GET /api/v1/rag/sync-status`를 수행한다.
*   **Then**:
    *   200KiB 초과 요청은 DB 트랜잭션 진입 전 본문 크기 사전 검증에서 커넥션·락 점유 없이 `413`을 반환하고, 정상 개정 이벤트는 `outbox-relay` → RabbitMQ → `rag-worker` 32행 분할 배치 UPSERT로 동기화된다.
    *   SSE 스트림 및 외부 HTTP/체크포인터 대기 구간에서는 DB 세션이 단기 스코프로 즉시 반환되어 `idle_in_transaction_session_timeout(30s)` 종료나 교차 풀 기아가 발생하지 않는다.
    *   DB 풀 포화 시 REST 요청은 `503 db_pool_exhausted` + `Retry-After: 5`를 반환하고, 이미 HTTP 200이 시작된 SSE 스트림 내부 포화는 에러 메트릭 증가와 SSE `error` 이벤트 송출로 종결된다. 전 서비스에서 PostgreSQL 서버 Prepared Statement 개수는 `0`을 유지한다.

### CUJ 2: Alembic 무중단 전환 · 스키마 드리프트 검증 · 3-Role 최소 권한

*   **Given**: 기존 v4.0 데이터 볼륨(`ops.schema_migrations` 존재, `ops.alembic_version` 미존재) 또는 신규 빈 데이터베이스가 준비되어 있다.
*   **When**: 운영자가 단일 진입점 `python -m migrations.runner`를 2회 연속 실행한 뒤 `uv run alembic check`와 3개 DB Role(`ops_api_rw`, `knowledge_rw`, `mcp_readonly`)의 권한 검증을 수행한다.
*   **Then**:
    *   기존 v4.0 볼륨은 중복 테이블 오류 없이 베이스라인 리비전으로 스탬프된 뒤 `head`로 전이하고, 빈 DB는 전체 베이스라인 스키마를 생성하며, 2회차 실행은 변경 없이 멱등 종료한다.
    *   `uv run alembic check`는 `ops` 5개 테이블에 대해 빈 diff(exit 0)를 반환하고 LangGraph 테이블·`knowledge` 스키마·VIEW 3종을 삭제 대상으로 오탐하지 않는다.
    *   3개 런타임 DB Role 모두 `ops.alembic_version`(및 레거시 업그레이드 DB의 `ops.schema_migrations`) 접근 시 권한 오류(`SQLSTATE 42501`)로 거부된다.

### CUJ 3: 전 서비스 단일 JSON 로깅 · SSE Keepalive · RED/TTFT 관측 · 90초 드레인 보호

*   **Given**: 5개 앱 서비스가 기동 중이며 Langfuse 엔드포인트가 일시 지연되고 LLM+RAG+MCP 처리에 25초가 걸리는 요청이 유입된다.
*   **When**: 사용자가 `POST /api/v1/chat/stream`을 호출하고 스트림 도중 `api`에 `SIGTERM`이 전달되며, 운영자가 `GET /metrics`와 5개 컨테이너의 `docker logs`를 확인한다.
*   **Then**:
    *   5개 앱 서비스(`api`, `retrieval-service`, `outbox-relay`, `rag-worker`, `mcp-server`) stdout의 부팅·요청·라이브러리 로그 전 라인이 유효한 1줄 JSON이며, 인증 헤더·토큰·비밀번호·DSN 자격증명은 `"[REDACTED]"`로 마스킹되고 비-32hex `X-Trace-Id`는 미들웨어에서 W3C 32-hex ID로 정규화된다.
    *   25초 대기 중 15초 경과 시 표준 SSE 주석 keepalive 프레임이 송출되어 프록시 유휴 절단을 방지하고, `GET /metrics`는 REST 지연, SSE 스트림 수명, 첫 토큰 지연(TTFT)을 적정 버킷 범위의 분리된 히스토그램으로 노출한다.
    *   `SIGTERM` 수신 시 Langfuse 종료 플러시가 3초 데몬 스레드 가드 안에 격리되어, Langfuse 장애 상황에서도 PID 1이 90초 예산(`83s < 90s`) 내에 정상 종료한다.

### CUJ 4: SDK 결합 축소 · 격리 검증 · 10컨테이너 `< 6.5 GiB` 릴리스 게이트

*   **Given**: v4.1 Wave 1~4 구현과 루트 `README.md` 및 [docs/architecture.md](../architecture.md) 4계층 5필드 ADR 작성이 완료된 상태다.
*   **When**: CI와 로컬 10컨테이너 환경에서 락파일·린트·`alembic check`·4개 서비스 import 격리 및 SDK 시그니처 가드·전 마커 회귀 테스트(199+)·자원 게이트를 실행한다.
*   **Then**:
    *   4개 서비스 각각의 금지 모듈 미로드와 SDK 공개 시그니처 계약이 통과하고, `retrieval-service` 종단간 데드라인(`14.5s`)이 `RetrievalClient(16s)` 상한 이내에서 실패-폐쇄(Fail-Closed)로 종결된다.
    *   10컨테이너 총 RAM 합계는 `< 6.5 GiB`, 각 컨테이너는 매트릭스 1의 `mem_limit` 이내로 통과하며, 루트 `README.md`에서 4계층 5필드 ADR(표준 스택 채택·예외 경계·기각 대안·전환 트리거)로 직접 탐색할 수 있다.

---

## Technical Plan (Architecture)

### 1. 4+2 데이터 접근 아키텍처 · 패키지 격리 · 자원 예산

v4.1은 5개 앱 서비스 중 **4개(`api`, `outbox-relay`, `rag-worker`, `mcp-server`)를 SQLAlchemy 2.0 Async(`postgresql+psycopg://`)로 표준화**하고, **2개 경계(`retrieval-service` 및 `api`의 LangGraph SDK 풀)만 `psycopg_pool` 기술적 예외로 유지**한다.

```mermaid
flowchart LR
    subgraph Runtime["런타임 호출 축 (v4.0 불변)"]
        direction TB
        API_R["api:8000 (LiteLLM 2-Tier Gemini)"]
        RET_R["retrieval-service:8002 (Hybrid RAG)"]
        INF_R["infinity:7997 (ONNX Embed/Rerank)"]
        MCP_R["mcp-server:8001 (VIEW / External Tools)"]
        REL_R["outbox-relay -> RabbitMQ 5-Queue -> rag-worker"]
        API_R --> RET_R --> INF_R
        API_R --> MCP_R
    end

    subgraph Shared["app/shared/ (루트 __init__ eager import 금지)"]
        SharedDB["shared/database.py\n(psycopg_pool 전용: langgraph, knowledge, test ops)"]
        SharedSA["shared/sqlalchemy.py\n(단일 SQLAlchemy 2.0 Async 엔진·세션·헬스 팩토리)"]
        SharedLog["shared/logging.py\n(structlog ProcessorFormatter + 민감 키 마스킹)"]
        SharedHTTP["shared/errors.py & middleware.py\n(공통 ApiError + 단일 TraceIdMiddleware)"]
    end

    subgraph OpsDomain["ops 도메인 (Role: ops_api_rw, pgvector/alembic 미로드)"]
        OpsModels["ops/domain/models.py\n(OpsBase 5테이블)"]
        API["api:8000\nops_engine(4+2) + langgraph_pool(8)"]
        Relay["outbox-relay\nops_engine(1+1)"]
    end

    subgraph KnowledgeDomain["knowledge 도메인 (Role: knowledge_rw)"]
        KnModels["knowledge/models.py\n(KnowledgeBase 2테이블 + Vector,\nknowledge/__init__ eager import 금지)"]
        Worker["rag-worker\nknowledge_engine(2+2)"]
        Retrieval["retrieval-service:8002\nknowledge_pool(6, sqlalchemy 미로드 강제)"]
    end

    subgraph ToolDomain["MCP 독립 이미지 (Role: mcp_readonly, app/shared 비의존)"]
        MCPDB["mcp_server/database.py & views.py\n(Core Table VIEW 3종)"]
        MCP["mcp-server:8001\nmcp_engine(2+2)"]
    end

    subgraph Migration["원샷 부트스트랩 (MIGRATION_DB_DSN, NullPool)"]
        Mig["migrations/runner.py (단일 적용 진입점)\n-> Alembic env.py(OpsBase) + LangGraph setup + 3-Role GRANT/REVOKE"]
    end

    API --> SharedSA
    API --> OpsModels
    API --> SharedDB
    API --> SharedLog
    API --> SharedHTTP
    Relay --> SharedSA
    Relay --> OpsModels
    Relay --> SharedLog
    Worker --> SharedSA
    Worker --> KnModels
    Worker --> SharedLog
    Retrieval --> SharedDB
    Retrieval --> SharedLog
    Retrieval --> SharedHTTP
    MCP --> MCPDB
    Mig --> SharedSA
    Mig --> OpsModels
```

#### 매트릭스 1: 서비스별 DB 계층 · 커넥션 상한 · 메모리 예산 (PG `max_connections = 100`, 가용 97슬롯)

| 서비스 | DB Role | v4.1 구현체 | 풀 설정 (PgBouncer 무분기) | 1x / 2x `api` / 전 2x | v4.0 실측 RAM | v4.1 예상 RAM / `mem_limit` |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: |
| **`api` (Ops)** | `ops_api_rw` | SQLAlchemy 2.0 Async (`app/shared/sqlalchemy.py`) | `pool_size=4, max_overflow=2` (max 6) | `6 / 12 / 12` | `141.0 MiB` *(합산)* | `~165–180 MiB / 512m` |
| **`api` (LangGraph)** | `ops_api_rw` | `psycopg_pool` **(예외)** | `max_size=8` (`autocommit=True, dict_row`) | `8 / 16 / 16` | *(위 합산)* | *(위 합산)* |
| **`outbox-relay`** | `ops_api_rw` | SQLAlchemy 2.0 Async (`app/shared/sqlalchemy.py`) | `pool_size=1, max_overflow=1` (max 2) | `2 / 2 / 4` | `33.86 MiB` | `~60–75 MiB / 256m` |
| **`rag-worker`** | `knowledge_rw` | SQLAlchemy 2.0 Async (`app/shared/sqlalchemy.py`) | `pool_size=2, max_overflow=2` (max 4) | `4 / 4 / 8` | `568.7 MiB` | `~595–610 MiB / 768m` *(Gate 4 실측)* |
| **`retrieval-service`** | `knowledge_rw` | `psycopg_pool` **(예외)** | `max_size=6` (`register_vector_async`) | `6 / 6 / 12` | `593.9 MiB` | `593.9 MiB / 768m` (`+0`) |
| **`mcp-server`** | `mcp_readonly` | SQLAlchemy 2.0 Async Core (`mcp_server/database.py`) | `pool_size=2, max_overflow=2` (max 4) | `4 / 4 / 8` | `85.48 MiB` | `~105–120 MiB / 256m` |
| **기타 5컨테이너** | — | `infinity` (`2.289GiB`), `litellm` (`580.6MiB`), `rabbitmq` (`187.5MiB`), `postgres` (`76.52MiB`), `redis` (`8.46MiB`) | — | — | `3.142 GiB` | `3.142 GiB` (`+0`) |
| **합계** | — | — | 가용 97슬롯 대비 여유 확보 | **`30 / 44 / 60`** | **`4.5117 GiB`** | **`~4.59–4.65 GiB < 6.5 GiB`** |

#### 패키지 경계 및 Import 격리 불변식

*   **`app/shared/database.py` (순수 `psycopg_pool` 전용)**: `sqlalchemy` 최상단 import를 금지한다. `langgraph_pool`, `knowledge_pool`, 통합 테스트 전용 `create_ops_pool()`([scripts/eval_benchmark.py](../../scripts/eval_benchmark.py)의 감사 로그 쓰기는 SQLAlchemy 엔진으로 전환하고 `create_ops_pool()`은 통합 테스트 전용 헬퍼로만 잔류) 모두에 `timeout=5s`, 수명/유휴 제한, 연결 건강성 검사를 적용한다.
*   **`app/shared/sqlalchemy.py` (신설 단일 팩토리)**: `app/shared/__init__.py`의 비-eager-import 정책을 활용해 `api`, `outbox-relay`, `rag-worker`, `migrations/env.py`가 공통 엔진·세션·DSN 정규화·헬스체크 계약을 중복 없이 공유한다(`retrieval-service`는 이 모듈을 import하지 않음).
*   **도메인 공유 경계**: `app/ops/domain/models.py`는 `ops` 도메인(`api`, `outbox-relay`, `migrations/env.py`) 공유 경계이며 `app/ops/__init__.py`·`app/ops/domain/__init__.py`에 eager import를 두지 않는다. `app/knowledge/models.py`는 `rag-worker` 전용이며 `app/knowledge/__init__.py`는 설정만 노출해 `retrieval-service`의 `sqlalchemy` 미로드를 보장한다.
*   **4개 서비스 서브프로세스 격리 불변식**:
    *   `api`: ML·브로커 금지 모듈 6종(`kiwipiepy`, `aio_pika`, `sentence_transformers`, `optimum`, `onnxruntime`, `torch` — 오프라인 ONNX 준비 및 워커 전용 패키지 혼입 방지) + `alembic` + `pgvector` 미로드
    *   `outbox-relay`: `pgvector`, `kiwipiepy`, `alembic`, `fastapi`, `langgraph` 미로드
    *   `retrieval-service`: `sqlalchemy`, `alembic` 미로드 (Hybrid RAG 검색 핫패스 [app/knowledge/api/retriever.py](../../app/knowledge/api/retriever.py)와 동기화 상태 집계 [app/knowledge/api/sync_status.py](../../app/knowledge/api/sync_status.py) 모두 `psycopg_pool`로 통일해 `593.9 MiB / 768m` 예산 보존)
    *   `mcp-server`: `app/shared/`, `pgvector`, `langgraph`, `alembic` 미로드 (독립 `./mcp_server` 빌드 컨텍스트 및 `.venv` 유지)
*   **단일 `Dockerfile` 정책**: 로컬 Compose 빌드 캐시 효율을 위해 4개 `app/` 서비스는 단일 `Dockerfile`을 유지하고, [docs/architecture.md](../architecture.md)에 로컬 단일 이미지 + 프로세스 런타임 import 격리 / 운영 K8s 멀티타깃 분리 경로를 명시한다.

#### 공통 SQLAlchemy 2.0 Async 엔진 계약

*   환경변수 DSN(`postgresql://...`) 계약은 유지하고 내부에서 `postgresql+psycopg://`로 멱등 변환한다.
*   PgBouncer Transaction Pooling 호환을 위해 서버 Prepared Statement 비활성화(`prepare_threshold=None`)와 연결 타임아웃(`5s`)을 적용하고 스타트업 `options` 파라미터는 사용하지 않는다.
*   모든 엔진에 풀 타임아웃(`5s`), 연결 재활용(`1800s`), `pre_ping`, LIFO 재사용, 컴파일 캐시 상한(`query_cache_size=200`)을 고정한다.
*   엔진 생성이 지연(lazy)되므로 각 서비스 부팅 시 `SELECT 1` 프로브로 연결·인증 실패를 조기 감지하고, 종료 시 `dispose()`를 호출한다.

### 2. 4개 서비스별 데이터 접근 및 세션 수명주기 계약

#### 2.1 `api` (`ops` ORM · 3-Tier 세션 수명주기 · 예외 매핑)

*   **ORM 모델**: `OpsBase` 하위에 `ops` 스키마 5개 테이블(`employees`, `board_posts`, `policy_docs`, `domain_outbox`, `chat_audit_logs`)과 기존 [migrations/001_init.sql](../../migrations/001_init.sql)의 모든 제약·인덱스(Partial Index 2종 + `idx_chat_audit_logs_thread_created` + `CHECK` 제약)를 일치시켜 `alembic check` 빈 diff를 보장한다.
*   **JSONB 및 동시성 불변식**: `domain_outbox.payload_json`은 Python `None`을 SQL `NULL`로 저장해 `DELETE`/발행 완료 TOAST 정리를 유지하고, `board_posts` 수정의 원자적 CAS·DB 시계(`NOW()`), `policy_docs` 개정·삭제의 트랜잭션 Advisory Lock, `chat_audit_logs` 중복 무시 삽입을 보존한다. 200KiB Outbox 상한은 트랜잭션 진입 전 본문 UTF-8 바이트 길이 사전 검사로 대용량 요청을 즉시 차단하고, 트랜잭션 내부 최종 직렬화 검사를 권위 있는 단일 경계로 유지한다.
*   **3-Tier 세션 수명주기 DI**:
    *   `get_ops_session` (`Depends`): 일반 CRUD(`posts`, `policies`)용. 트랜잭션을 자동 시작하지 않는 세션을 제공하고 각 쓰기 저장소 함수가 트랜잭션 경계를 소유한다.
    *   `get_ops_session_factory` (`Depends`): 외부 HTTP 대기가 있는 `GET /api/v1/rag/sync-status` 및 `langgraph_pool` 조회가 끼어드는 `GET /api/v1/chat/history/{thread_id}`용. DB 조회 직후 세션을 닫아 장시간 대기 중 `ops` 커넥션 점유와 교차 풀 기아를 방지한다.
    *   `get_optional_ops_session_factory` (`Depends`): `/api/v1/chat/stream`, `/api/v1/chat/resume`용. FastAPI `yield` 의존성 조기 종료와 55초 SSE 중 풀 고갈을 막기 위해 IDOR·`user`·`assistant` 단계별 단기 세션을 사용한다.
    *   `app/ops/dependencies.py`는 위 3-Tier DB 세션 프로바이더와 `require_not_draining`에만 집중해 단일 사용 `app.state` 래퍼 과잉을 피한다.
*   **예외 매핑 경계**: `psycopg_pool.PoolTimeout`과 `sqlalchemy.exc.TimeoutError`를 통합 포착하되, **HTTP 응답 시작 전** 요청은 전역 핸들러에서 `503 db_pool_exhausted` + `Retry-After: 5` + 메트릭 증가로 응답하고, **이미 HTTP 200 `text/event-stream`이 시작된 SSE 스트림 내부**에서는 메트릭 증가 후 기존 SSE `error` 이벤트 계약을 유지해 종결한다. 도메인 404(`not_found`)·409(`version_conflict`)는 전역 핸들러로 통합한다.

#### 2.2 `outbox-relay` (`ops` 공유 모델 · 배치 클레임/해제)

*   `app/shared/sqlalchemy.py`와 `OpsBase`의 `DomainOutbox`를 공유한다(`pool_size=1, max_overflow=1`).
*   `FOR UPDATE SKIP LOCKED` CTE 기반 배치 클레임·만료 포이즌 행 `DEAD_LETTER` 전이·단일 배치 미착수 작업 해제(N+1 제거)·발행 완료 시 `payload_json = SQL NULL` TOAST 정리와 펜싱 토큰 검증을 SQLAlchemy Core/ORM으로 유지한다. PostgreSQL `make_interval`은 SQLAlchemy 2.0에서 위치 인자 시그니처로 호출한다.

#### 2.3 `rag-worker` (`knowledge` 격리 모델 · 32행 분할 배치 UPSERT)

*   `app/shared/sqlalchemy.py`와 `app/knowledge/models.py`(`KnowledgeBase`: `source_sync_state`, `rag_chunks`, `pgvector.sqlalchemy.Vector(1024)`, `Computed` `tsv_content`)를 사용한다(`pool_size=2, max_overflow=2`).
*   `rag-worker`의 4단계 색인 파이프라인(Phase 1 사전 stale 검사 → Phase 2 청킹·형태소 분석 → Phase 3 임베딩 → Phase 4 Atomic Swap: `pg_advisory_xact_lock` + `FOR UPDATE` + `last_source_version`/`last_op_rank`[UPSERT=0, DELETE=1] 단조 순서 재검증 + 구버전 비활성화 + 신규 청크 적재 + 상태 갱신)을 유지한다.
*   단일 무제한 다중 행 `VALUES` 대신 **32행 고정 분할 배치 UPSERT**(빈 청크 가드 포함, 마지막 잔여 배치 `compiled_cache=None`, `tsv_content` 쓰기 제외)를 적용해 200KiB 문서 색인 시 컴파일 캐시 팽창(`query_cache_size=200`), 단일 SQL 직렬화 메모리 급증, `knowledge_rw` 15초 `statement_timeout` 초과를 방지한다.

#### 2.4 `mcp-server` (독립 Core VIEW 3종 · 공유 HTTP 클라이언트 · `/ready`)

*   독립 `mcp_server/pyproject.toml`에 `sqlalchemy[asyncio]`를 추가하고 미사용 `psycopg` `pool` extra를 제거해 `psycopg[binary]`로 정리한다.
*   PK가 없는 읽기 전용 `ops` VIEW 3종(`v_active_board_posts`, `v_active_policies`, `v_employee_ops_profile`)은 SQLAlchemy Core `Table`로 선언하고 `rdb_tools.py`의 f-string 기간 필터를 파라미터화된 위치 인자 `make_interval` 쿼리로 전환한다.
*   `mcp_lifespan`에서 DB 엔진과 공유 `httpx.AsyncClient`(`follow_redirects=False` SSRF 방지 + 연결 상한)의 수명주기를 통합 관리하며(Nager.Date 공휴일 API용 별도 인메모리 캐시는 도입하지 않고 기존 로컬 2025–2027 JSON 폴백 유지), 인증 우회 `GET /ready`(DB 헬스 기반 `200`/`503`)와 공통 도구 계측 데코레이터를 추가한다.

### 3. Alembic + LangGraph + 3-Role 공존 및 무중단 전환 아키텍처

```mermaid
sequenceDiagram
    participant CLI as python -m migrations.runner (유일 적용 진입점)
    participant LockConn as Direct PG Conn (NullPool, statement_timeout=0)
    participant Alembic as Alembic env.py (Sync Engine, OpsBase, to_thread)
    participant LGConn as Dedicated PG Conn (autocommit=True, dict_row)

    CLI->>LockConn: pg_advisory_lock(hashtext('ai_agent_ops_flow:migrations'))
    CLI->>LockConn: Check ops.alembic_version & ops.schema_migrations
    alt Legacy v4.0 DB (schema_migrations has '001_init.sql', no alembic_version)
        CLI->>Alembic: command.stamp(cfg, '0001_v4_0_baseline')
    end
    CLI->>Alembic: command.upgrade(cfg, 'head') [per-tx SET LOCAL lock_timeout='5s']
    Alembic-->>CLI: applied_revisions via on_version_apply
    CLI->>LGConn: AsyncPostgresSaver.setup() & AsyncPostgresStore.setup()
    CLI->>LockConn: POST_MIGRATION_GRANTS_SQL + REVOKE ALL ON ops.alembic_version/schema_migrations
    CLI->>LockConn: finally: rollback INERROR + suppress(Exception) -> pg_advisory_unlock
```

1.  **단일 적용 진입점 및 동기 `env.py`**:
    *   `python -m migrations.runner`를 스키마 적용·LangGraph 초기화·3-Role 권한 설정의 **단일 적용 진입점**으로 고정한다(기존 `apply_migrations(dsn, migrations_dir=...)` 호출 호환 유지). `alembic` CLI는 스키마 점검(`uv run alembic check`)과 리비전 초안 생성(`revision --autogenerate`) 전용으로 사용하며, `env.py`는 단독 CLI 호출 시 `migrations.runner.resolve_migration_dsn()`으로 DSN을 해석한다.
    *   `migrations/env.py`는 동기 `NullPool` 엔진을 사용하고 `runner.py`가 `asyncio.to_thread()`로 호출해 `pytest-asyncio` 이벤트 루프 중첩 크래시를 피한다. `runner.py` 내부에서 `alembic`을 지연 import해 `tests/conftest.py`가 `api` 금지 모듈 검사(`alembic`)와 충돌하지 않도록 한다.
    *   `connect` 훅에서 세션 레벨 `SET statement_timeout = 0`과 `SET search_path TO ops, knowledge, extensions` 실행 직후 `dbapi_conn.commit()`을 호출해 `ROLLBACK` 시 설정이 되돌아가는 함정을 차단하고, `begin` 훅에서 매 트랜잭션마다 `SET LOCAL lock_timeout = '5s'`를 적용한다.
2.  **`OpsBase` 단일 메타데이터 및 2중 필터**:
    *   `migrations/env.py`는 `target_metadata = OpsBase.metadata`, `version_table_schema = "ops"`, `include_schemas = True`, `compare_type = True`, `compare_server_default = True`로 동작한다.
    *   `include_name` + `include_object` 2중 필터로 `ops` 외 스키마(`knowledge`)와 버전 테이블 2종, LangGraph 6개 핵심 테이블(옵션 벡터 2테이블 포함 총 8종 제외 목록), VIEW 3종을 리플렉션 대상에서 제외해 삭제 오탐과 `pgvector` 경고를 방지한다. Alembic 대상 외인 `KnowledgeBase` 2테이블과 `mcp_server/views.py` VIEW 3종은 통합 테스트의 스키마 일치 검증으로 드리프트를 탐지한다.
3.  **베이스라인 리비전 · 단일 권한 단계 · 레거시 v4.0 브리지**:
    *   `0001_v4_0_baseline`은 `001_init.sql`의 스키마 DDL(`ops` 5테이블·인덱스 3종·VIEW 3종, `knowledge` 2테이블·인덱스 4종)만 담당하고 하단 중복 `GRANT` 블록은 제거한다. `downgrade()`는 데이터 보호를 위해 차단한다.
    *   권한 부여(`POST_MIGRATION_GRANTS_SQL`)와 마이그레이션 테이블 회수(`REVOKE ALL ON TABLE ops.alembic_version` 및 레거시 DB의 `ops.schema_migrations`)는 `migrations/runner.py` 한 곳에서만 실행해 일시적 권한 누출을 없앤다.
    *   레거시 v4.0 볼륨(`ops.schema_migrations`에 `'001_init.sql'` 존재)은 `stamp` 후 `upgrade("head")`로 무중단 전이하며, `ops.schema_migrations`는 v4.0 롤백 안전성을 위해 보존한다.

### 4. `structlog` 로깅 · Prometheus RED/TTFT · SSE · `EVALSHA` · 타임아웃 정합

1.  **`structlog` (`ProcessorFormatter` 어댑터) 및 전 HTTP 서비스 부팅 JSON 통일**:
    *   `app/shared/logging.py`는 `structlog.stdlib.ProcessorFormatter`를 사용해 기존 `logging.getLogger(__name__)` 콜사이트 변경 없이 앱과 서드파티(`uvicorn*`, `sqlalchemy`, `alembic`, `httpx`, `psycopg`, `aio_pika`) 로그를 단일 JSON 파이프라인으로 통합한다.
    *   **`event`/`message` 보존 계약**: v4.0 호출부 25곳 이상이 `extra={"event": "<code_name>"}`을 전달하므로, 프로세서가 `record.getMessage()`를 1회만 계산해 `"message"`에 기록하고 기존 `extra["event"]`가 있으면 `"event"`로 보존(없으면 렌더링 메시지 사용)한다.
    *   **민감 정보 마스킹 계약**: 대소문자 무관 정확/접미사 규칙(`authorization`, `x-admin-key`, `password`, `passwd`, `secret`, `*_token`, `*_api_key`, `*_master_key`)과 비비밀 허용 목록(`lock_token`, `*_tokens`, `token_count`) 및 문자열·예외 내 DSN 자격증명 정규식 치환을 `app/shared/logging.py`와 `mcp-server` 독립 포매터에 동일하게 적용한다.
    *   **3개 HTTP 서비스 부팅 JSON 일관성**: `api`(`app/ops/server.py` 선행 `configure_logging` + `log_config=None`), `retrieval-service`(`app/knowledge/api/main.py` 진입점 `configure_logging` + `uvicorn.run(..., log_config=None)`), `mcp-server`(`mcp.run(..., show_banner=False, uvicorn_config={"log_config": None})`) 모두 부팅 첫 줄부터 JSON으로 출력한다.
2.  **공통 HTTP 횡단 계층**:
    *   `api`와 `retrieval-service`에 중복·드리프트된 `ApiError`·422 포매터와 순수 ASGI `TraceIdMiddleware`를 `app/shared/errors.py`·`app/shared/middleware.py`로 통합한다. `TraceIdMiddleware`는 선택적 `on_request_complete` 콜백을 받는 단일 미들웨어로 유지해 LIFO 순서 오류를 막고, 비-32hex `X-Trace-Id` 헤더를 W3C 32-hex ID로 정규화해 미들웨어와 `chat.py` 간 `trace_id` 불일치를 제거한다.
3.  **Prometheus SSE 분리 Histogram 3종**:
    *   격리 `CollectorRegistry`에 REST 지연(`api_http_request_duration_seconds`), 실제 개시된 SSE 스트림 수명(`api_sse_stream_duration_seconds`), 최초 `token` 방출 지연(`api_sse_ttft_seconds`) 3종을 추가하고, 장수명 스트림(10–55초)과 RAG+리랭크 TTFT(최대 25초)가 `+Inf`로 뭉개지지 않도록 전용 버킷 상한(각각 최대 15초, 90초, 30초)을 명시한다. `/metrics` 자체 스크래핑과 SSE 엔드포인트의 빠른 JSON 거절(401/403/409/422/503)이 지연 분포를 왜곡하지 않도록 분리 계측한다.
4.  **SSE Keepalive · 장기 Waiter 재사용 · 방어적 페이로드**:
    *   `lock_lost_event`/`sse_cancel_event` waiter Task를 루프 바깥에 고정하고, 큐 읽기 `get_task`는 15초 keepalive 타임아웃 시 취소하지 않고 유지(완료된 경우에만 소비·재생성)해 keepalive 경계에서의 프레임 유실 경합을 차단하며 `finally`에서 전 태스크를 취소·대기한다. 표준 SSE 주석 `: keepalive\n\n`은 `data` 라인이 비어 있어 프론트엔드 파서([app/static/index.html](../../app/static/index.html#L864-L877)) 및 기존 SSE 테스트와 호환된다. `SourceItemPayload` 검증 실패 항목은 경고 로그 후 건너뛰고 최외곽 예외 안전망을 둔다.
5.  **`EVALSHA` · Langfuse 데몬 스레드 종료 격리 · `retrieval-service` 종단간 데드라인 · RabbitMQ 핫루프 방지**:
    *   [app/ops/locks.py](../../app/ops/locks.py): `register_script()` 지원 시 `EVALSHA`(`NOSCRIPT` 자동 복구)를 사용하고, 1차 renew 실패 재시도 대기는 `min(interval_sec, 2.0, remaining_before_fence)`로 제한해 짧은 단위 테스트 주기를 보존한다.
    *   **Graceful Shutdown(`83s < 90s`)**: PID 1 `DrainingUvicornServer`의 4단계 종료 예산(`lame_duck 5s + SSE drain 60s + bg_drain 10s + close_resources 5s = 80s`) 중 `_close_resources()` **직전**에 `ObservabilityManager.shutdown()`(`self._client.shutdown()`으로 OTel `atexit` 이중 플러시 해제)을 **3초 데몬 스레드(`daemon=True`)**로 격리 실행해(`83s < 90s`) 비데몬 `default_executor` 스레드 조인에 의한 `SIGKILL` 행을 차단하고, `Langfuse` 초기화 시 HTTP 타임아웃(`5s`)을 설정한다.
    *   **`retrieval-service` 종단간 데드라인**: 정적 단계 합산 대신 `PostgresHybridRetriever.search()`를 `asyncio.timeout(14.5)`(`RetrievalClient 16s` 상한 이내)로 감싸고, `aembed_query`와 Kiwi 토크나이징을 `asyncio.gather()`로 병렬화하며, 3개 검색 모드 모두(`_search_lexical` 포함) 명시적 트랜잭션 내 `SET LOCAL statement_timeout = '3s'`를 적용하고, 리랭크 직전 잔여 예산 `< 1.0s` 시 `infinity` 호출 없이 Fail-Closed로 종결한다.
    *   [app/shared/broker/rabbitmq.py](../../app/shared/broker/rabbitmq.py#L530-L537): 재시도/DLQ 큐 이관(`_transfer_then_ack`) 실패 후 `nack(requeue=True)` 전 `0.5s` 지연을 두어 브로커 순단 시 Quorum `x-delivery-limit=5` 즉시 소진 루프를 방지한다.

### 5. SDK 결합부 축소 및 대형 파일 모듈 분할

1.  **의존성 상한 핀**: [pyproject.toml](../../pyproject.toml) 런타임 15종(및 v4.1 신규 3종)과 [mcp_server/pyproject.toml](../../mcp_server/pyproject.toml)에 `uv.lock` 기준 상한 핀을 적용한다. 특히 OOM 이력이 있는 `kiwipiepy`와 `httpx`는 0.x 마이너 상한(`kiwipiepy>=0.26.0,<0.27`, `httpx>=0.29.0,<0.30`)을 적용한다.
2.  **Langfuse 공개 API 전환 및 교차 `ContextVar` 제거**:
    *   [app/ops/observability.py](../../app/ops/observability.py)의 `@observe()` 상태머신 래퍼를 공개 `start_as_current_observation()` 기반 ~45줄 fail-open 래퍼로 축소하고, 도메인 전용 `_in_rag_observation_var`는 `RetrievalClient.search(..., observe_span: bool = True)` 명시 파라미터로 치환한다(이미 관찰 중인 에이전트 RAG 도구에서 중복 중첩 스팬을 막기 위해 `observe_span=False` 전달).
    *   `LiteLLMChatOpenAI`(응답 헤더의 실제 라우팅 모델명을 `response_metadata["litellm_model_name"]`에 기록하는 어댑터)와 `ModelRouter`를 기준으로, `LiteLLMAwareCallbackHandler.on_llm_end()`가 `response_metadata["litellm_model_name"]`만 읽고 Pydantic `response.model_copy(deep=True)`로 불변 복사본을 보정하도록 단순화한다. 교차 모듈 `ContextVar` 폴백(`litellm_model_header_var`, `consume_*`, `clear_*`)은 삭제해 실패 경로 헤더 누출을 제거한다.
    *   `ChatOpenAI._astream`의 `stream_usage` 하드코딩을 `**kwargs` 패스스루로 완화하고 `ModelRouter` HTTP 연결 상한을 명시하며, 핵심 4개 SDK 메서드에 `inspect.signature` 계약 가드를 둔다.
3.  **대형 파일 분할 (단방향 DAG + 호환 Re-Export)**:
    *   `app/ops/agent/nodes.py` → `app/ops/agent/nodes/` 5파일 패키지로 분할(Read/RAG 도구 실행 중복 통합, 인라인 HITL 거절 폴백 프롬프트 이관, 프로덕션 `assert` 제거, `__init__.py` facade re-export).
    *   `app/ops/api/v1/chat.py` → `app/ops/chat/`(`sse.py`, `guards.py`) + 얇은 라우터 `app/ops/api/v1/chat.py`로 분할(Wave 3에서 세션 DI 전환과 동시에 1회 편집 완료, SSE 종료 분기 통합 및 테스트 호환 심볼 re-export 유지).

---

## Alternatives Considered

### Alternative A: Raw `psycopg 3` 유지 + 커스텀 `migrations/runner.py` 고도화 (SQLAlchemy · Alembic 미도입)

*   **Pros**: 신규 외부 의존성(`sqlalchemy`, `greenlet`, `alembic`, `mako`)이 추가되지 않아 런타임 RSS 증가가 0MiB이고, PostgreSQL 전용 SQL을 직접 제어할 수 있다.
*   **Cons**: 정적 타입 테이블 모델, 표준 리비전 그래프, 자동 스키마 드리프트 검증(`alembic check`)과 `revision --autogenerate` 워크플로를 활용할 수 없으며, Spring/JPA·FastAPI 기반 시니어 리뷰어 온보딩 마찰이 커진다.
*   **Reason for Rejection**: `ops` 도메인 테이블 확장성과 표준 리비전·드리프트 검증 워크플로 확보가 RSS 약 +80–140MiB(6.5GiB 예산 내 여유 충분)보다 장기 유지보수 가치가 크므로 SQLAlchemy 2.0 + Alembic을 채택한다.

### Alternative B: `api` 및 `outbox-relay`(`ops` 스키마)만 SQLAlchemy 2.0 전환 (`rag-worker` · `mcp-server` Raw `psycopg_pool` 유지)

*   **Pros**: Alembic이 관리하는 `ops` 스키마와 SQLAlchemy 경계가 1:1로 일치하고, `rag-worker`(`568.7MiB / 768m`) 메모리 여유 보존 및 `mcp-server` 독립 락파일 변경·18건의 워커 테스트 생성자 수정 비용을 피할 수 있다.
*   **Cons**: 5개 서비스 중 `rag-worker`(`RagChunk`, `SourceSyncState`)와 `mcp-server`(VIEW 3종)가 Raw `psycopg 3` SQL 문자열에 남아 저장소 내 데이터 접근 규약이 이원화된다.
*   **Reason for Rejection**: 기술적 예외는 3채널 Hybrid RAG RRF CTE(`retrieval-service`)와 LangGraph SDK 풀(`psycopg_pool`) 2곳으로만 제한하고 나머지 4개 서비스를 SQLAlchemy 2.0 Async로 통일한다. `rag-worker` 메모리·캐시 리스크는 32행 분할 배치 UPSERT(`query_cache_size=200` + Gate 4 실측)로, `mcp-server` 의존성·스키마 드리프트 리스크는 `psycopg[binary]` 정리와 통합 스키마 일치 테스트로 통제한다.

### Alternative C: `retrieval-service` 및 LangGraph 풀까지 전면 SQLAlchemy 전환

*   **Pros**: 코드베이스에서 `psycopg_pool` 직접 호출을 제거할 수 있다.
*   **Cons**: `retrieval-service`의 검색 핫패스([app/knowledge/api/retriever.py](../../app/knowledge/api/retriever.py))는 `SET LOCAL hnsw.iterative_scan`, `pgvector` `<=>`, `ts_rank_cd`, `pg_bigm` `LIKE ANY(unnest)`, 3-way `FULL OUTER JOIN` RRF CTE로 PostgreSQL 네이티브 쿼리이며, 같은 프로세스의 [app/knowledge/api/sync_status.py](../../app/knowledge/api/sync_status.py)까지 `psycopg_pool`로 유지해야 `sqlalchemy` 미로드를 지켜 `593.9MiB / 768m` 메모리를 보존할 수 있다. LangGraph `AsyncPostgresSaver`/`AsyncPostgresStore`는 SDK 계약상 `psycopg_pool.AsyncConnectionPool(autocommit=True, row_factory=dict_row)`을 요구한다.
*   **Reason for Rejection**: SDK 계약 불일치와 `retrieval-service` `768m` 메모리 예산 압박을 초래하므로 두 경계는 공식 기술적 예외로 고정한다.

### Alternative D: `asyncpg` 드라이버 혼용 (`postgresql+asyncpg://`)

*   **Pros**: 순수 비동기 Cython 구현으로 드라이버 계층 오버헤드가 낮다.
*   **Cons**: LangGraph·`retrieval-service`·`migrations`가 이미 `psycopg 3`를 사용하므로 PostgreSQL 드라이버가 2종으로 분열되고, `asyncpg` 고유의 PgBouncer `statement_cache_size=0` 설정과 예외·타입 직렬화 차이를 별도 관리해야 한다.
*   **Reason for Rejection**: `postgresql+psycopg://` 단일 드라이버로 통일해야 PgBouncer `prepare_threshold=None` 계약과 `psycopg.errors` / `sqlstate` 예외 매핑이 전 서비스에서 일관된다.

### Alternative E: `migrations/env.py` 내 `asyncio.run()` 비동기 Alembic 엔진 사용

*   **Pros**: Alembic 공식 `async` 템플릿과 형태가 유사하다.
*   **Cons**: [tests/conftest.py](../../tests/conftest.py#L486-L490)가 실행 중인 `pytest-asyncio` 이벤트 루프 안에서 `await apply_migrations()`를 호출하므로 `RuntimeError: asyncio.run() cannot be called from a running event loop`로 통합 테스트가 실패한다.
*   **Reason for Rejection**: `psycopg 3`는 동기·비동기를 단일 드라이버로 지원하므로 `migrations/env.py`는 동기 `NullPool` 엔진을 사용하고 `runner.py`가 `asyncio.to_thread()`로 호출한다.

### Alternative F: 커스텀 stdlib `JsonLogFormatter` 단독 유지 (`structlog` 미도입)

*   **Pros**: 외부 패키지 추가와 `event`/`message` 충돌 조정이 필요 없고 RSS 증가가 0MiB다.
*   **Cons**: 서드파티(`uvicorn*`, `sqlalchemy`, `alembic`, `httpx`, `psycopg`, `aio_pika`) 로그 포맷 통합, 재귀 민감 정보 마스킹, 환경별 `json`/`console` 렌더러 분기를 커스텀 포매터로 계속 유지보수해야 한다.
*   **Reason for Rejection**: FastAPI + SQLAlchemy 2.0 + Alembic + `structlog` 표준 스택 일관성과 서드파티 로그·마스킹 프로세서 파이프라인 확보를 위해 `structlog.stdlib.ProcessorFormatter` 어댑터를 채택한다. 앱 호출부는 기존 5개 서비스의 stdlib `logging.getLogger(__name__)`과 `extra={"event": ...}` 계약을 변경 없이 유지해 코드 변경 폭을 최소화한다.

### Alternative G: `sse-starlette` 도입

*   **Pros**: SSE 직렬화와 ping 옵션을 라이브러리로 위임할 수 있다.
*   **Cons**: 전역 싱글톤 `AppStatus.should_exit_event`와 내부 `anyio` task group이 PID 1 `DrainingUvicornServer` 90초 드레인(`server_shutdown` 송출), `_LockReleasingStreamingResponse` 단일 락 해제 소유자, function-scope `pytest` 이벤트 루프와 충돌한다.
*   **Reason for Rejection**: v4.0 90초 드레인 및 단일 락 해제 불변식과 충돌하며, 필요한 15초 keepalive는 기존 `asyncio.wait` 루프의 타임아웃 분기로 기존 SSE 파서 호환을 유지하며 구현할 수 있다.

### Alternative H: `prometheus-fastapi-instrumentator` 도입

*   **Pros**: 기본 HTTP 지연·요청 수 메트릭을 선언적으로 자동 부착할 수 있다.
*   **Cons**: 기본 전역 `REGISTRY` 오염으로 `create_app()`별 격리 `CollectorRegistry` 단위 테스트 패턴을 훼손하고, 30~55초 장수명 SSE 스트림과 10ms REST 요청이 동일 히스토그램에 섞여 p95/p99를 왜곡한다.
*   **Reason for Rejection**: 기존 순수 ASGI 미들웨어와 격리 `CollectorRegistry`에 REST/SSE/TTFT 3종 Histogram을 직접 추가해야 전역 `REGISTRY` 오염 없이 지연 분포 분리를 유지할 수 있다.

### Alternative I: `redis-py Lock` / `aioredlock` 교체

*   **Pros**: Lua 스크립트 3개를 외부 라이브러리에 위임할 수 있다.
*   **Cons**: `aioredlock`은 유지보수가 정체되었고, `redis-py Lock`은 단조 시계 자가 펜싱(`lease_deadline - 5.0`), 하트비트 연속 실패 시 LangGraph 자식 태스크 즉시 취소, `ThreadLock` Protocol + `InMemoryThreadLock` DI를 지원하지 않는다.
*   **Reason for Rejection**: v4.0 동시성 계약을 보존하기 위해 현행 `RedisThreadLock`을 유지하고 `register_script()`(`EVALSHA`)만 보강한다.

### Alternative J: `FastStream` / `Celery` 교체

*   **Pros**: 선언형 컨슈머 데코레이터와 AsyncAPI 문서 자동 생성을 얻을 수 있다.
*   **Cons**: `api` 금지 모듈(`aio_pika`) 격리, RabbitMQ 3.13 Quorum DLQ 선행 선언, 재시도/DLQ 이관 시 Confirm-before-ACK, 종료 시 `queue.cancel()` 선행 후 `nack(requeue=True)`, `upsert`/`delete` 2커넥션 HoL(Head-of-Line) 격리, `EventPublisher`/`EventConsumer` `Protocol`(AWS SNS+SQS 교체 경계)이 프레임워크 추상화에 가려지거나 깨진다.
*   **Reason for Rejection**: 브로커 신뢰성 불변식과 `Protocol` 교체 경계를 유지하기 위해 현행 `aio-pika` 어댑터를 유지하고 ADR로 근거를 문서화한다.

### Alternative K: `tenacity` 도입

*   **Pros**: 선언적 데코레이터로 백오프 재시도를 표현할 수 있다.
*   **Cons**: LLM(`max_retries=0`), ML(`num_retries=0` — LiteLLM `ops-embed`/`ops-rerank` 0회 재시도), 외부 웹훅 도구(`send_team_webhook_impl`의 `FAILED_NO_RETRY`)는 이중 재시도 및 Fail-Closed 방어를 위해 의도적으로 0회 재시도로 고정되어 있다. Outbox Relay·기동 연결 루프는 DB 영속 `next_retry_at`·5초 heartbeat 갱신·`SIGTERM` 즉시 기상(`stop_event.wait`)과 결합되어 `tenacity` sleep 도입 시 Retry Storm 또는 헬스체크 오탐 킬을 유발한다.
*   **Reason for Rejection**: 재시도 책임이 이미 LiteLLM 게이트웨이·Outbox·RabbitMQ Retry 큐에 분산되어 있어 앱 레벨 재시도 라이브러리 실익이 없다.

### Alternative L: `app/` 멀티타깃 `Dockerfile` 빌드 분리 및 `app/shared/` 별도 wheel 패키지화

*   **Pros**: `api` 컨테이너 이미지 `.venv`에서 `kiwipiepy`·`aio-pika`를 물리 제거하고 `mcp-server`가 `app/shared/logging.py`를 직접 import할 수 있다.
*   **Cons**: 로컬 Compose 4개 서비스의 Docker 빌드 레이어 캐시가 분산되어 빌드 시간·관리 복잡도가 늘어나고, `mcp-server`의 `./mcp_server` 단독 빌드 컨텍스트·경량 독립 이미지 경계가 훼손된다.
*   **Reason for Rejection**: v4.1에서는 단일 `Dockerfile` 빌드 캐시와 `mcp-server` 독립 이미지를 유지하고, [docs/architecture.md](../architecture.md)에 로컬 런타임 import 격리 및 운영 K8s 멀티타깃 분리 경로와 로그 스키마 계약 테스트를 명시한다.

---

## Risks & Mitigations

| 리스크 영역 | 구체적 실패 모드 / 한계 | 완화 전략 |
| :--- | :--- | :--- |
| **`rag-worker` `768m` 메모리 및 15s 쿼리 상한** | `kiwipiepy` `cong`(568.7MiB) + SQLAlchemy/`greenlet` 적재 상태에서 200KiB 문서(~465청크) 일괄 `VALUES` UPSERT 시 컴파일 캐시 팽창, 6–7MiB SQL 직렬화, `knowledge_rw` 15s `statement_timeout` 초과 위험 | `query_cache_size=200` 상한 + 32행 고정 분할 배치 UPSERT(잔여 배치 `compiled_cache=None`) 적용; Gate 4에서 대용량 문서 색인 피크 RAM 실측 후 필요 시 `mem_limit: 896m` 조정 |
| **`retrieval-service` vs `litellm` 업스트림 타임아웃** | `litellm_config.yaml`의 `ops-embed` `timeout: 30`(rag-worker 16청크 배치용)과 `knowledge_pool` `timeout=5s`가 겹치면 `RetrievalClient(16s)` 이후에도 `infinity` 후속 부하 잔류 가능 | `PostgresHybridRetriever.search()`를 `asyncio.timeout(14.5)`로 감싸고 전 검색 모드에 트랜잭션 내 `SET LOCAL statement_timeout = '3s'` + 리랭크 직전 잔여 예산 `< 1.0s` Fail-Closed 차단 적용 |
| **Langfuse 장애 시 PID 1 `SIGKILL` 종료** | `asyncio.to_thread()`는 비데몬 `default_executor`를 사용해 종료 시 스레드 조인으로 행이 걸리고, Langfuse OTel `atexit` 훅이 2차 동기 플러시를 유발할 수 있음 | `Langfuse(..., timeout=5)` 설정 + `ObservabilityManager.shutdown()`(`self._client.shutdown()`)을 3초 `daemon=True` 스레드로 격리 실행해 `83s < 90s` 보장 |
| **Alembic 제외 대상 스키마 드리프트 및 부분 실패** | `KnowledgeBase` 2테이블과 `mcp_server/views.py` VIEW 3종은 `alembic check` 제외 대상이므로 코드·DB 불일치가 묵인될 수 있음. 단독 `alembic upgrade` 실행 시 권한·LangGraph 설정 누락 위험 | `python -m migrations.runner`를 유일 적용 진입점으로 고정하고 `0001_v4_0_baseline.py`에서 중복 `GRANT` 제거; `test_alembic_and_orm.py`에 `KnowledgeBase`·VIEW 3종 `information_schema` 일치 검증 추가; `begin` 훅 `lock_timeout='5s'`로 DDL 장기 잠금 차단 |
| **PG `max_connections = 100` 수평 확장 한계** | 현재 1x `30` / 2x `api` `44` / 전 서비스 2x `60`으로 가용 97슬롯 내이나, `api` 4레플리카 이상 확장 시 PgBouncer Transaction Pooling 도입 필요 | 전 4개 SQLAlchemy 엔진과 `psycopg_pool`에 `prepare_threshold=None` 및 `pg_prepared_statements == 0` 회귀 테스트를 고정해 PgBouncer 무분기 전환 가능성 확보 |
| **신규 v4.1 볼륨 → v4.0 롤백 제약** | 기존 v4.0 볼륨 업그레이드(`ops.schema_migrations` 보존)와 달리, 신규 v4.1 빈 DB는 `ops.schema_migrations`가 없어 v4.0 이미지 롤백 시 `DuplicateTable` 발생 | 롤백 가능 범위를 "v4.0 업그레이드 볼륨 & `0002_*` 이전"으로 명시하고, 신규 v4.1 볼륨 롤백 시 수동 `ops.schema_migrations('001_init.sql')` 시드 절차 문서화 |
| **단일 `Dockerfile` 런타임 격리 우회 및 `kiwipiepy` 스케일 한계** | 단일 이미지 `.venv`에 모든 패키지가 설치되어 실수로 금지 모듈을 import할 수 있고, `retrieval-service` 3레플리카 이상 확장 시 파드당 ~594MiB RAM 부담 증가 | 4개 서비스 서브프로세스 격리 테스트로 CI 단계에서 즉시 차단; 운영 K8s 전환 시 멀티타깃 빌드 분리 및 Kiwi `sbg`/사이드카 분리를 Future Improvements로 추적 |

---

## Non-Functional Requirements

### Security & Privacy

*   **마이그레이션 버전 테이블 권한 격리**: `migrations/runner.py`의 `POST_MIGRATION_GRANTS_SQL` 직후 `REVOKE ALL ON TABLE ops.alembic_version FROM ops_api_rw, mcp_readonly, knowledge_rw, PUBLIC;` 및 존재 시 `ops.schema_migrations` 회수를 실행하고 통합 테스트(`SQLSTATE 42501`)로 고정한다.
*   **구조화 로그 민감 정보 마스킹**: `app/shared/logging.py`와 `mcp-server` 독립 포매터가 대소문자 무관 정확/접미사 규칙(`authorization`, `x-admin-key`, `password`, `passwd`, `secret`, `*_token`, `*_api_key`, `*_master_key`; `lock_token`·`*_tokens`·`token_count` 제외)과 DSN 자격증명 정규식으로 `"[REDACTED]"` 치환한다.
*   **SSRF 및 교차 스키마·모듈 격리**: `mcp-server` 공유 `httpx.AsyncClient`에 `follow_redirects=False`를 고정하고, 4개 서비스 import 격리 및 `mcp_readonly` VIEW 3종 전용 접근을 유지한다.
*   **운영 DDL 락 보호**: `migrations/env.py` `begin` 훅에서 모든 마이그레이션 트랜잭션에 `SET LOCAL lock_timeout = '5s'`를 강제한다.

### Performance, Latency & Memory Budget

*   **자원 및 커넥션 예산**: 매트릭스 1의 10컨테이너 총 RAM `< 6.5 GiB`(v4.0 실측 `4.5117 GiB`, 각 컨테이너 `mem_limit` 준수)과 PostgreSQL 커넥션 상한(`1x 30 / 2x api 44 / 전 2x 60`)을 유지한다.
*   **지연·처리량 개선**: `rag-worker` 32행 분할 배치 UPSERT 및 `outbox-relay` 배치 release로 N+1 왕복을 제거하고, `retrieval-service` `aembed_query` ∥ Kiwi 병렬화 + `asyncio.timeout(14.5)` + `statement_timeout='3s'`로 `RetrievalClient(16s)` 상한 내에 정렬한다. `chat/sse.py` 장기 waiter 재사용과 `mcp-server` 공유 `httpx.AsyncClient`로 불필요한 태스크·TCP/TLS 생성을 줄인다.
*   **90초 Graceful Shutdown 예산 (`83s < 90s`)**: `lame_duck 5s + SSE drain 60s + bg_drain 10s + obs.shutdown() 3s(daemon thread) + close_resources 5s(langgraph_pool.close() ∥ ops_engine.dispose()) = 83s < 90s`.

### Rollout & Rollback

*   **무중단 Rollout**: 기존 v4.0 DB 볼륨(`ops.schema_migrations('001_init.sql')` 존재)에서 `python -m migrations.runner` 실행 시 `0001_v4_0_baseline`으로 스탬프 후 `head`로 전이한다. 공개 HTTP/SSE/브로커 와이어 계약이 불변이므로 롤링 배포 중 v4.0·v4.1 레플리카 혼재가 가능하다(롤링 중 신규 Prometheus 히스토그램 시계열 및 비-32hex `X-Trace-Id` 정규화는 v4.1 레플리카에서만 활성).
*   **롤백 범위**: `ops.schema_migrations`가 보존되므로 **v4.0에서 업그레이드된 볼륨이며 `0002_*` 이후 DDL 리비전이 적용되지 않은 상태**에서는 v4.0 이미지로 즉시 롤백해도 기존 `runner.py`가 기적용 상태를 인식해 무오류 기동한다. 신규 v4.1 빈 DB에서 v4.0으로 롤백해야 하는 경우 `ops.schema_migrations('001_init.sql')` 행을 사전 기록해야 한다(`0001_v4_0_baseline.py`의 `downgrade()`는 데이터 보호를 위해 차단).

---

## Additional Resources

*   [docs/architecture.md](../architecture.md) — v4.0 아키텍처 명세 정본 (v4.1에서 4계층 5필드 ADR·패키지 경계·관측 범위 갱신 대상)
*   [docs/designs/v4_architecture.md](v4_architecture.md) — v3.0→v4.0 델타 설계 정본 (무수정 보존)
*   [docs/implementation-plan.md](../implementation-plan.md#L242) — Phase 5 컨테이너별 RAM 실측 및 벤치마크 정본

## Future Improvements

*   **`LiteLLMChatOpenAI` 어댑터 제거 (Exit Criteria)**: LiteLLM Proxy가 primary hit 응답 JSON `model` 필드(또는 OTel `gen_ai.response.model`)에 실제 호출 모델명을 일관 반환하고 `langchain-openai`가 응답 헤더를 공식 `response_metadata`에 노출하면 `LiteLLMChatOpenAI` 서브클래스를 제거한다.
*   **운영 K8s 멀티타깃 `Dockerfile` 분리**: 로컬 단일 이미지에서 운영 K8s로 전환 시 `pyproject.toml` extras(`ops`, `relay`, `knowledge`) 기반 멀티타깃 빌드로 이미지 크기와 공격 표면을 추가로 축소한다.
*   **`retrieval-service` 수평 확장 시 Kiwi 메모리 최적화**: `retrieval-service` 3레플리카 이상 확장 시 `Kiwi(model_type="cong")`(~594MiB/파드) 대신 경량 `sbg` 모델 벤치마크 또는 전용 토크나이저 사이드카 분리를 검토한다.
*   **전 서비스 분산 OTel 트레이싱 승격**: 멀티 서비스 p99 워터폴 추적이 필요해지면 `X-Trace-Id` 로그 상관관계에서 W3C `traceparent` + OTel Collector + `opentelemetry-instrumentation-{fastapi,sqlalchemy,httpx,aio-pika}`로 확장한다.

---

## Detailed Implementation Plan

구현 중 파일 충돌과 이중 편집(특히 `chat.py`)을 없애고 **모든 Wave 종료 시 해당 Gate가 100% 통과하도록** 단일 통합 목록을 **Wave 1 → Wave 2 → Wave 3 → Wave 4** 순으로 실행한다. (`chat.py` 분할·세션 전환은 Wave 3에 배치해 1회 편집 원칙과 Gate 3 통과를 동시에 만족한다.)

### Target Files to Create / Modify / Delete

> 표기 규칙: 기존 파일 `(Modify)`/`(Delete)`는 클릭 가능한 상대 링크로, 신설 파일 `(Create)`는 저장소 루트 기준 정확한 백틱 경로로 표기한다(brace glob 금지).

#### Wave 1 — 의존성 핀 · 양쪽 venv 동기화 · `structlog` 로깅 · 공통 HTTP 계층 · SRE 핫픽스

##### 1. [pyproject.toml](../../pyproject.toml) (Modify) & [uv.lock](../../uv.lock) (Modify)
*   **Type / Scope**: Root Python Dependency Manifest & Lockfile
*   **Proposed Changes**:
    *   프로젝트 버전을 `4.1.0`으로 정렬한다(`[project.optional-dependencies].ml-prep` 5종 및 `[dependency-groups].dev` 3종은 현행 유지).
    *   기존 런타임 의존성 15종에 `uv.lock` 실측 버전 기준 상한 핀을 적용한다: `fastapi>=0.115,<1`, `uvicorn[standard]>=0.34,<1`, `pydantic-settings>=2.7,<3`, `psycopg[binary,pool]>=3.3.4,<4`, `pgvector>=0.5.1,<0.6`, `langgraph>=1.3.3,<2`, `langgraph-checkpoint-postgres>=3.2.1,<4`, `langchain-openai>=1.8.10,<2`, `langchain-mcp-adapters>=0.3.2,<0.4`, `langfuse>=5.3.0,<6`, `redis[hiredis]>=8.0,<9`, `prometheus-client>=0.21,<1`, `kiwipiepy>=0.26.0,<0.27`, `httpx>=0.29.0,<0.30`, `aio-pika>=10.0,<11`.
    *   v4.1 신규 런타임 의존성 3종을 추가한다: `sqlalchemy[asyncio]>=2.0.36,<3`, `alembic>=1.14,<2`, `structlog>=25.1,<26` (CalVer 상한 핀).
    *   `uv lock && uv sync --frozen --no-install-project`로 루트 락파일과 `.venv`를 동기화한다.

##### 2. [mcp_server/pyproject.toml](../../mcp_server/pyproject.toml) (Modify) & [mcp_server/uv.lock](../../mcp_server/uv.lock) (Modify)
*   **Type / Scope**: Standalone MCP Service Dependency Manifest & Lockfile
*   **Proposed Changes**:
    *   버전을 `4.1.0`으로 정렬하고, `psycopg`의 미사용 `pool` extra를 제거해 `psycopg[binary]>=3.3.4,<4`로 축소한다.
    *   나머지 의존성에 상한 핀(`fastmcp>=4.2.9,<5`, `httpx>=0.29.0,<0.30`, `pydantic-settings>=2.7,<3`)과 `sqlalchemy[asyncio]>=2.0.36,<3`을 추가한다(`app/shared/`, `pgvector`, `langgraph`, `alembic` 비의존 유지).
    *   `uv lock --directory mcp_server && uv sync --frozen --no-install-project --directory mcp_server`로 `mcp_server/.venv`까지 동기화한다([tests/integration/test_mcp_and_hitl.py](../../tests/integration/test_mcp_and_hitl.py#L35)의 서브프로세스 실행 필수 전제).

##### 3. [app/shared/config.py](../../app/shared/config.py) (Modify)
*   **Type / Scope**: Shared Service Settings
*   **Proposed Changes**: `BaseServiceSettings`에 `log_format: Literal["json", "console"] = "json"` 필드를 추가해 전 `app/` 서비스가 일관된 `structlog` 렌더러 정책을 상속하게 한다.

##### 4. [app/shared/logging.py](../../app/shared/logging.py) (Modify)
*   **Type / Scope**: Shared Structured Logging (`structlog.stdlib.ProcessorFormatter`)
*   **Proposed Changes**:
    *   기존 `JsonLogFormatter`를 `structlog.stdlib.ProcessorFormatter` 파이프라인으로 교체하되, 모든 `logging.getLogger(__name__)` 콜사이트와 `trace_id_var`/`thread_id_var`/`inject_trace_id_header` 인터페이스를 유지한다.
    *   **`event`/`message` 보존 규칙**: `foreign_pre_chain`에서 `record.getMessage()`를 1회만 계산해 `event_dict["message"] = rendered_msg`에 넣고, `record.__dict__.get("event")`가 있으면 `event_dict["event"]`로 보존(없으면 `rendered_msg` 사용)해 기존 25곳 이상의 `extra={"event": "<code_name>"}` 계약과 v4.0 JSON 키(`timestamp`, `level`, `service`, `logger`, `trace_id`, `thread_id`, `event`, `message`, optional `latency_ms`, `exception`)를 유지한다.
    *   **민감 정보 마스킹 규칙**: 대소문자 무관 정확 일치(`authorization`, `x-admin-key`, `password`, `passwd`, `secret`) 및 접미사 일치(`*_token`, `*_api_key`, `*_master_key`) 키를 재귀적으로 `"[REDACTED]"` 치환하되, 비비밀 허용 목록(`lock_token`, `token_count`, `*_tokens`)은 제외한다. 문자열 필드와 `exception` 문자열에는 DSN 자격증명 정규식(`re.compile(r"://[^:/@\s]+:[^@\s]+@")`)을 적용해 `"://[REDACTED]@"`로 치환한다.
    *   **렌더러 및 `uvicorn*` 통합**: `configure_logging(service_name: str, log_level: str = "INFO", *, log_format: str = "json", app_env: str = "local") -> None`에서 `app_env == "production"`이거나 `log_format != "console"`이면 `JSONRenderer(ensure_ascii=False)`, `app_env == "local"` AND `log_format == "console"`이면 `ConsoleRenderer()`를 선택한다. `("uvicorn", "uvicorn.error", "uvicorn.access")` 핸들러를 제거하고 `propagate = True`로 설정한다.

##### 5. [app/shared/database.py](../../app/shared/database.py) (Modify)
*   **Type / Scope**: Shared `psycopg_pool` Factory (Exception Boundary)
*   **Proposed Changes**: 최상단 `sqlalchemy` import 금지 주석을 명시하고, `create_ops_pool`(통합 테스트 전용 헬퍼로 docstring 명시), `create_langgraph_pool`, `create_knowledge_pool` 모두에 `timeout=5.0`, `max_lifetime=1800`, `max_idle=300`, `check=AsyncConnectionPool.check_connection` 파라미터를 적용한다.

##### 6. `app/shared/errors.py` (Create) & `app/shared/middleware.py` (Create)
*   **Type / Scope**: Shared FastAPI HTTP Cross-Cutting Modules (`app/shared/__init__.py` eager import 금지)
*   **Proposed Changes**:
    *   `app/shared/errors.py`: `ApiError`, `_STATUS_CODE_MAP`, 422 `RequestValidationError` 구조화 포매터, `register_common_error_handlers(app)`(`ApiError`, `StarletteHTTPException`, `RequestValidationError` 등록)를 추출한다. 서비스 고유 예외(`retrieval-service`의 `MLServiceUnavailableError`/`PoolTimeout`, `api`의 도메인·DB 풀 예외)는 각 서비스 모듈에서 추가 등록한다.
    *   `app/shared/middleware.py`: `resolve_trace_id(header_value: str | None) -> str`(비-32hex 입력 시 신규 W3C 32-hex `uuid4().hex` 발급)와 단일 순수 ASGI `TraceIdMiddleware(app, on_request_complete: Callable[[Scope, int, float, str], None] | None = None)`를 추출한다. 미들웨어는 `http.response.start` 헤더에서 `content-type`과 `status`를 포착하고 응답 완료 시 `(scope, status_code, duration_sec, content_type)`로 콜백을 호출한다.

##### 7. [app/ops/config.py](../../app/ops/config.py) (Modify)
*   **Type / Scope**: `api` Service Configuration
*   **Proposed Changes**: 기존 `chat.py`에서 `app.state` 동적 속성으로 조회되던 3개 필드(`compression_enabled: bool = True`, `lock_heartbeat_interval_sec: float = 10.0`, `lock_safety_margin_sec: float = 5.0`)를 `OpsSettings` 정식 필드로 승격하고, 신규 v4.1 필드 `sse_keepalive_interval_sec: float = 15.0`을 추가한다. stale `Phase 2-B+`/`Phase 3+` 주석을 정리한다.

##### 8. [app/ops/server.py](../../app/ops/server.py) (Modify)
*   **Type / Scope**: PID 1 Uvicorn Entrypoint (`api`)
*   **Proposed Changes**: `main()` 진입 직후 `settings = OpsSettings()`로 `configure_logging(settings.service_name, settings.log_level, log_format=settings.log_format, app_env=settings.app_env)`를 선행 호출하고, `uvicorn.Config(..., log_config=None)`을 전달해 부팅 첫 줄부터 JSON 포맷을 적용한다.

##### 9. [app/ops/metrics.py](../../app/ops/metrics.py) (Modify)
*   **Type / Scope**: Prometheus Isolated Registry
*   **Proposed Changes**:
    *   기존 6종 메트릭을 보존한 채 `SSE_STREAM_ROUTE_PATHS = frozenset({"/api/v1/chat/stream", "/api/v1/chat/resume"})`를 선언한다.
    *   격리 `CollectorRegistry`에 명시적 버킷을 가진 Histogram 3종을 추가한다:
        *   `api_http_request_duration_seconds` (`labelnames=("method", "path")`, `buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 15.0)`)
        *   `api_sse_stream_duration_seconds` (`labelnames=("path",)`, `buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 45.0, 60.0, 90.0)`)
        *   `api_sse_ttft_seconds` (`labelnames=("path",)` — HTTP 경로 `"/api/v1/chat/stream"` / `"/api/v1/chat/resume"`로 라벨명·카디널리티 통일, `buckets=(0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 20.0, 30.0)`)

##### 10. [app/ops/locks.py](../../app/ops/locks.py) (Modify)
*   **Type / Scope**: Distributed Redis Thread Lock
*   **Proposed Changes**:
    *   `RedisThreadLock.__init__`에서 `getattr(self._client, "register_script", None)` 존재 시 3개 Lua 스크립트를 `AsyncScript`(`EVALSHA` + `NOSCRIPT` 자동 복구)로 사전 등록하고, 미지원 테스트 더블에서는 기존 `eval()`로 폴백한다.
    *   `run_lock_heartbeat()`에서 1차 renew 일시 실패 시 재시도 대기 시간을 **`min(interval_sec, 2.0, remaining_before_fence)`**로 계산해 짧은 단위 테스트 주기(`interval_sec=0.02`)와 운영 긴 주기(`10.0s`) 양쪽을 안전하게 처리한다.

##### 11. [app/shared/broker/rabbitmq.py](../../app/shared/broker/rabbitmq.py) (Modify)
*   **Type / Scope**: RabbitMQ Consumer Adapter
*   **Proposed Changes**: [app/shared/broker/rabbitmq.py](../../app/shared/broker/rabbitmq.py#L530-L537) `_transfer_then_ack` 예외 후 `incoming.nack(requeue=True)` 호출 전에 `await asyncio.sleep(0.5)` 지연을 추가해 브로커 순단 시 Quorum `x-delivery-limit=5` 즉시 소진 루프를 방지한다.

##### 12. [app/knowledge/api/retriever.py](../../app/knowledge/api/retriever.py) (Modify), [app/knowledge/api/main.py](../../app/knowledge/api/main.py) (Modify), [docker-compose.yml](../../docker-compose.yml) (Modify)
*   **Type / Scope**: `retrieval-service` Hybrid Search, FastAPI Entrypoint & Compose Command (`psycopg_pool` Exception Maintained)
*   **Proposed Changes**:
    *   `app/knowledge/api/retriever.py`: `search()` 전체를 `async with asyncio.timeout(14.5):`로 감싸 `TimeoutError`를 `MLServiceUnavailableError`로 변환한다. `aembed_query()`와 Kiwi `to_thread` 토크나이징을 `asyncio.gather()`로 병렬화하고, 3개 검색 모드(`_search_vector`, `_search_lexical` [신규 `async with conn.transaction():` 추가], `_search_hybrid_rerank`) 모두에 `SET LOCAL statement_timeout = '3s'`를 실행한다. `self._reranker.ascore(...)` 호출 직전 잔여 예산 `< 1.0s`이면 `MLServiceUnavailableError`로 Fail-Closed 종결한다. 중복된 `fts_cte`/`bigm_cte` 55줄을 공통 빌더 헬퍼로 추출한다.
    *   `app/knowledge/api/main.py`: `version="4.1.0"`으로 갱신하고, `_RetrievalApiError`/`TraceIdMiddleware`를 제거해 `app/shared/errors.py`·`app/shared/middleware.py`(`register_common_error_handlers` + 서비스 고유 `MLServiceUnavailableError`/`PoolTimeout` 핸들러)를 사용한다. `configure_logging()`에 `log_format`/`app_env`를 전달하고, 파일 말미에 `main()`(`configure_logging(...)` + `uvicorn.run(app, host="0.0.0.0", port=8002, log_config=None)`)을 추가한다.
    *   `docker-compose.yml` ([L348](../../docker-compose.yml#L348)): `retrieval-service` 커맨드를 `["python", "-m", "app.knowledge.api.main"]`으로 변경해 부팅 첫 줄부터 JSON 로그를 출력한다.

##### 13. [app/ops/retrieval_client.py](../../app/ops/retrieval_client.py) (Modify)
*   **Type / Scope**: Internal Retrieval HTTP Client
*   **Proposed Changes**: 호출자 주입 `http_client`에서도 `X-Trace-Id` 전파가 유지되도록 `_build_headers()`의 헤더 주입을 유지하고 `_get_client()`의 중복 `event_hooks={"request": [inject_trace_id_header]}`를 제거한다. `search(..., observe_span: bool = True)` 파라미터를 추가한다.

##### 14. `tests/unit/test_logging_and_metrics.py` (Create)
*   **Type / Scope**: Wave 1 Unit Tests (Logging, Shared Middleware, Registry, RabbitMQ Delay, Locks)
*   **Proposed Changes**: Wave 1 변경 모듈에 한정된 단위 테스트를 작성한다(Wave 3 대상 `api` 미들웨어 통합·TTFT 실방출·`mcp-server` 로거 일치 검증은 Wave 3 `#33`에서 추가):
    *   `structlog` JSON 포맷, `extra["event"]`/`message` 보존, 민감 키 마스킹 + `lock_token`/`input_tokens`/`output_tokens` 비마스킹 + DSN 정규식 마스킹, `APP_ENV=production` JSON 강제, `uvicorn.access` JSON 전파, `DrainingUvicornServer` `config.log_config is None`.
    *   `app/shared/middleware.py` `resolve_trace_id()` 32-hex 정규화 및 `on_request_complete` 콜백 `(scope, status_code, duration_sec, content_type)` 전달.
    *   `app/ops/metrics.py` 3종 Histogram 선언 및 커스텀 버킷 확인.
    *   `app/shared/broker/rabbitmq.py` `_transfer_then_ack` 예외 후 `0.5s` 지연 뒤 `nack(requeue=True)` 호출 검증.

---

#### Wave 2 — Alembic 전환 · 단일 SQLAlchemy 팩토리 · `OpsBase`/`KnowledgeBase` 선언 · v4.0 무중단 브리지

##### 15. `alembic.ini` (Create) & [Dockerfile](../../Dockerfile) (Modify)
*   **Type / Scope**: Alembic Configuration & Container Build
*   **Proposed Changes**: 루트에 `alembic.ini`(`script_location = migrations`, `sqlalchemy.url =`)를 생성하고, [Dockerfile](../../Dockerfile#L16-L19)에 `COPY alembic.ini ./`를 추가한다.

##### 16. `app/shared/sqlalchemy.py` (Create)
*   **Type / Scope**: Shared SQLAlchemy 2.0 Async Engine & Session Factory (`app/shared/__init__.py` eager import 금지)
*   **Proposed Changes**: `app/` 3개 서비스(`api`, `outbox-relay`, `rag-worker`)와 `migrations/env.py`가 단일 진실 원천으로 공유하는 유틸리티를 구현한다:
    *   `to_sqlalchemy_psycopg_dsn(dsn: str) -> str`: `postgres://`/`postgresql://` → `postgresql+psycopg://` 멱등 변환.
    *   `create_async_pg_engine(dsn: str, *, pool_size: int, max_overflow: int, pool_timeout: float = 5.0, pool_recycle: int = 1800, pool_pre_ping: bool = True, pool_use_lifo: bool = True, query_cache_size: int = 200) -> AsyncEngine` (`connect_args={"prepare_threshold": None, "connect_timeout": 5}`).
    *   `create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]` (`expire_on_commit=False, autoflush=False`).
    *   `async def check_engine_health(engine: AsyncEngine, timeout_sec: float = 3.0) -> tuple[bool, str | None]`: `asyncio.wait_for(..., timeout=timeout_sec)`로 `SELECT 1`을 감싸 `pool_timeout=5.0`이 `/ready` 3초 예산을 초과하지 않도록 보호한다.

##### 17. `app/ops/domain/models.py` (Create)
*   **Type / Scope**: `ops` Domain Shared SQLAlchemy 2.0 ORM Models (`api`, `outbox-relay`, `migrations/env.py` 공유, `pgvector` import 금지)
*   **Proposed Changes**:
    *   `OpsBase(DeclarativeBase)` 하위에 `ops` 스키마 5개 테이블(`Employee`, `BoardPost`, `PolicyDoc`, `DomainOutbox`, `ChatAuditLog`)을 선언한다(`BigInteger` PK, `DateTime(timezone=True)`, `PG_UUID(as_uuid=True)`, `__mapper_args__ = {"eager_defaults": True}`).
    *   `DomainOutbox.payload_json`은 `JSONB(none_as_null=True)`, `ChatAuditLog.sources_json`은 `JSONB(none_as_null=False)` + `server_default=text("'[]'::jsonb")`로 선언한다.
    *   `alembic check` exit 0을 위해 [migrations/001_init.sql](../../migrations/001_init.sql#L8-L92)의 모든 제약·인덱스·기본값을 1:1 일치시킨다: PG 기본 `UNIQUE` 명명, `CheckConstraint` 5종(`category`, `source_type`, `op_type`, `status`, `role`), Partial Index 2종(`uq_policy_docs_active`, `idx_domain_outbox_pending`), 표준 인덱스 **`Index("idx_chat_audit_logs_thread_created", "thread_id", "created_at")`**, `server_default` 표현식(`'총무팀'`, `CURRENT_DATE`, `NOW()`, `0`, `1`, `5`, `FALSE`, `TRUE`, `'PENDING'`, `'[]'::jsonb`).

##### 18. `app/knowledge/models.py` (Create)
*   **Type / Scope**: `rag-worker` Isolated SQLAlchemy 2.0 ORM Models (`app/knowledge/__init__.py`에서 import 금지)
*   **Proposed Changes**: `KnowledgeBase(DeclarativeBase)` 하위에 `knowledge` 스키마 2개 모델(`SourceSyncState`, `RagChunk`)을 선언한다. `RagChunk.embedding`은 `pgvector.sqlalchemy.Vector(1024)`, `RagChunk.tsv_content`는 `Computed("to_tsvector('simple', tokenized_content)", persisted=True)`, DB 컬럼 `"metadata"`는 속성명 `metadata_` + `JSONB(none_as_null=True)`로 매핑한다.

##### 19. `migrations/env.py` (Create) & `migrations/script.py.mako` (Create)
*   **Type / Scope**: Alembic Runtime Environment
*   **Proposed Changes**:
    *   동기 `sqlalchemy.create_engine(to_sqlalchemy_psycopg_dsn(dsn), poolclass=NullPool, connect_args={"prepare_threshold": None})` 사용(`dsn`은 `config.attributes.get("migration_dsn")` 우선, 단독 CLI `alembic check`/`revision` 실행 시 `migrations.runner.resolve_migration_dsn()` 폴백; `set_main_option("sqlalchemy.url", ...)` 금지).
    *   단독 적용용 `advisory_lock_held` 분기는 두지 않는다(`runner.py`가 유일 적용 진입점).
    *   `@event.listens_for(connectable, "connect")`: `SET statement_timeout = 0`과 `SET search_path TO ops, knowledge, extensions` 실행 후 **`dbapi_conn.commit()`** 호출(ROLLBACK 시 설정 복원 방지).
    *   `@event.listens_for(connectable, "begin")`: 매 트랜잭션마다 `SET LOCAL lock_timeout = '5s'` 실행.
    *   `target_metadata = OpsBase.metadata`, `version_table = "alembic_version"`, `version_table_schema = "ops"`, `include_schemas = True`, `compare_type = True`, `compare_server_default = True`, `transaction_per_migration = True`, `on_version_apply` 리비전 수집.
    *   `include_name` + `include_object` 2중 필터: `EXCLUDED_OPS_TABLES` 13종(`alembic_version`, `schema_migrations`, `checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations`, `store`, `store_migrations`, `store_vectors`, `vector_migrations`, `v_active_board_posts`, `v_active_policies`, `v_employee_ops_profile`) 및 `EXCLUDED_OPS_PREFIXES = ("checkpoint_", "store_", "v_")`로 `ops` 외 스키마(`knowledge`)·LangGraph 8종·VIEW 3종·버전 테이블을 제외한다.

##### 20. `migrations/versions/0001_v4_0_baseline.py` (Create) & [migrations/001_init.sql](../../migrations/001_init.sql) (Delete)
*   **Type / Scope**: Alembic Baseline Schema Revision
*   **Proposed Changes**: `revision = "0001_v4_0_baseline"`, `down_revision = None`으로 생성한다. `upgrade()`에는 기존 `001_init.sql` L8–168의 전체 DDL(`ops` 5테이블·인덱스 3종·활성 VIEW 3종, `knowledge` 2테이블·인덱스 4종)만 이관하고 하단 중복 `GRANT`/`REVOKE` 블록(L173–178)은 제외한다(`runner.py`가 단일 권한 단계 수행). `downgrade()`는 `NotImplementedError`를 발생시키고 구 `001_init.sql`을 삭제한다.

##### 21. [migrations/runner.py](../../migrations/runner.py) (Modify)
*   **Type / Scope**: Unified Migration Bootstrapper (Sole Apply Entrypoint)
*   **Proposed Changes**:
    *   기존 `async def apply_migrations(dsn: str, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]` 시그니처와 CLI 진입점을 유지한다.
    *   `from alembic import command` / `from alembic.config import Config`는 함수 내부 **지연 import**로 유지해 [tests/conftest.py](../../tests/conftest.py#L29)가 `api` 금지 모듈(`alembic`) 격리 테스트와 충돌하지 않게 한다.
    *   Advisory lock 하에서 3-way 분기(레거시 v4.0 DB `ops.schema_migrations('001_init.sql')` 존재 & `ops.alembic_version` 미존재/비어있음 → `command.stamp("0001_v4_0_baseline")` 후 `upgrade("head")` / 신규 빈 DB → `upgrade("head")` / head 멱등 → `[]`)를 `await asyncio.to_thread(...)`로 실행한다.
    *   별도 `autocommit=True` 커넥션으로 LangGraph `setup()`을 실행한 뒤, `POST_MIGRATION_GRANTS_SQL` 말미에 `REVOKE ALL ON TABLE ops.alembic_version FROM ops_api_rw, mcp_readonly, knowledge_rw, PUBLIC;` 및 존재 시 `ops.schema_migrations` 동일 회수를 실행한다.
    *   `finally`의 `pg_advisory_unlock`은 `INERROR` 롤백 + `suppress(Exception)`으로 보호한다. `app.core` stale docstring을 정리하고 CLI 진입점에서 `configure_logging(..., log_format=..., app_env=...)`를 호출하며(기존 L139–141 `print()`는 구조화 로그로 대체) 완료 로그를 남긴다.

##### 22. `tests/integration/test_alembic_and_orm.py` (Create) & [tests/integration/test_db_roles_and_views.py](../../tests/integration/test_db_roles_and_views.py) (Modify)
*   **Type / Scope**: Wave 2 Integration Tests (Alembic, Roles, PgBouncer & `KnowledgeBase` Parity)
*   **Proposed Changes**:
    *   `tests/integration/test_alembic_and_orm.py`: (1) 신규 빈 DB 적용 및 멱등 재실행(`[]`), (2) 레거시 v4.0 DB 무중단 `stamp` 전환 + 보존된 `ops.schema_migrations`에 대한 **3-Role `SQLSTATE 42501` 검증**, (3) `alembic check` 빈 diff 및 LangGraph·`knowledge`·VIEW 3종 오탐 0건, (4) Wave 2 완료 `app/` 3개 엔진(`api`, `outbox-relay`, `rag-worker`) 6회 파라미터 쿼리 후 `pg_prepared_statements == 0`, (5) **Alembic 제외 대상 `KnowledgeBase`(`knowledge.source_sync_state`, `knowledge.rag_chunks`) 컬럼명·타입·nullable을 `information_schema.columns`와 대조하는 스키마 일치 테스트**를 작성한다.
    *   `tests/integration/test_db_roles_and_views.py`: `"schema_migrations"` 하드코딩(L66, L165–179, L246)을 `"alembic_version"`으로 갱신하고 3-Role 모두의 `ops.alembic_version` `SQLSTATE 42501`을 단언한다.

---

#### Wave 3 — 4개 서비스 SQLAlchemy 2.0 Async 전환 · FastAPI `Depends` DI · `chat.py` 분할 통합

##### 23. [app/ops/domain/schemas.py](../../app/ops/domain/schemas.py) (Modify)
*   **Type / Scope**: Pydantic v2 Domain Schemas
*   **Proposed Changes**: `PostResponse`와 `PolicyResponse`에 `model_config = ConfigDict(from_attributes=True)`를 추가한다.

##### 24. [app/ops/domain/repository.py](../../app/ops/domain/repository.py) (Modify)
*   **Type / Scope**: `ops` Domain Async ORM Repository
*   **Proposed Changes**:
    *   공개 함수 **12개**(`list_posts`, `create_post`, `update_post`, `delete_post`, `list_active_policies`, `create_or_revise_policy`, `delete_policy`, `get_ops_outbox_summary`, `insert_chat_audit_log`, `get_chat_thread_owner`, `get_latest_pending_turn_id`, `list_chat_history`) 및 내부 헬퍼 `_insert_domain_outbox`를 `AsyncSession` 기반으로 전환한다(각 쓰기 함수가 `async with session.begin():` 소유).
    *   `update_post`는 `with_for_update()` + Core `update(BoardPost).returning(BoardPost)` + `execution_options={"populate_existing": True}`, `create_or_revise_policy`/`delete_policy`는 `pg_advisory_xact_lock` + `session.begin()` 바깥 `IntegrityError`(`sqlstate == "23505"`) → `OptimisticLockConflictError`, `insert_chat_audit_log`는 `pg_insert(ChatAuditLog).on_conflict_do_nothing(index_elements=["thread_id", "turn_id", "role"])`, JSONB는 Python `dict`/`list` 직접 바인딩을 적용한다.
    *   200KiB Outbox 상한은 `session.begin()` 직전 2줄 본문 UTF-8 바이트 길이 가드(`len(body.encode("utf-8")) > MAX_EVENT_PAYLOAD_BYTES` → `EventPayloadTooLargeError`)로 대용량 요청의 커넥션 점유를 차단하고, `_insert_domain_outbox`의 `serialize_event_checked(event)`를 단일 최종 검증으로 유지한다.
    *   프로덕션 `assert` 2건([L157](../../app/ops/domain/repository.py#L157), [L370](../../app/ops/domain/repository.py#L370))을 `if row is None: raise RuntimeError("Expected RETURNING row from INSERT")`로 교체하고, `list_posts`를 정적 조건 분기로 정리한다.

##### 25. `app/ops/dependencies.py` (Create) & [app/ops/errors.py](../../app/ops/errors.py) (Modify)
*   **Type / Scope**: FastAPI DI Providers & Error Mapping
*   **Proposed Changes**:
    *   `app/ops/dependencies.py`: 매 요청 `request.app.state` 동적 조회 기반 프로바이더 4종(`get_ops_session` [트랜잭션 미자동시작 `AsyncSession` yield], `get_ops_session_factory`, `get_optional_ops_session_factory`, `require_not_draining`)과 `Annotated[..., Depends(...)]` 별칭을 정의한다.
    *   `app/ops/errors.py`: `app/shared/errors.py`의 `register_common_error_handlers(app)`를 재사용하고, `DB_POOL_TIMEOUT_ERRORS = (psycopg_pool.PoolTimeout, sqlalchemy.exc.TimeoutError)` 전역 핸들러(`503 db_pool_exhausted`, `Retry-After: 5`, `api_db_pool_exhausted_total.inc()`), `RepositoryNotFoundError`(404, `code="not_found"`), `OptimisticLockConflictError`(409, `code="version_conflict"`) 핸들러를 등록한다.

##### 26. [app/ops/main.py](../../app/ops/main.py) (Modify) & [app/ops/observability.py](../../app/ops/observability.py) (Modify — Shutdown Prep)
*   **Type / Scope**: `api` FastAPI Application Lifecycle & Bounded Observability Shutdown
*   **Proposed Changes**:
    *   `app/ops/observability.py`: `Langfuse(..., timeout=5)` 초기화 타임아웃과 `ObservabilityManager.shutdown()`(`self._client.shutdown()` 호출로 OTel `atexit` 2차 플러시 비활성화)을 추가한다(Wave 4 `#34`에서 `@observe()` 축소 진행).
    *   `app/ops/main.py`: `version="4.1.0"`, `configure_logging()`에 `log_format`/`app_env` 전달, `ops_pool` → `ops_engine` + `ops_session_factory`(`create_async_pg_engine(pool_size=4, max_overflow=2)`) 교체, `open_db_pool=True` 시 Startup `SELECT 1` 프로브, `/ready`에서 `check_engine_health(ops_engine, timeout_sec=3.0)` 호출을 적용한다.
    *   단일 `TraceIdMiddleware(app, on_request_complete=...)`로 REST/SSE 분리 Histogram 2종과 `/metrics` 자기 집계 제외를 연결한다(SSE 경로의 빠른 JSON 거절 401/403/409/422/503은 요청 카운터만 기록하고 양쪽 지연 히스토그램에서 제외).
    *   `lifespan` 종료 시 `_close_resources()`(5초 가드) **직전**에 `obs.shutdown()`을 `daemon=True` 스레드 + `asyncio.Event`(`timeout=3.0`)로 실행하고(`83s < 90s`), `_close_resources()` 내부에서 `asyncio.gather(langgraph_pool.close(), ops_engine.dispose(), return_exceptions=True)`로 병렬 정리한다.

##### 27. [app/ops/api/v1/posts.py](../../app/ops/api/v1/posts.py), [app/ops/api/v1/policies.py](../../app/ops/api/v1/policies.py), [app/ops/api/v1/rag.py](../../app/ops/api/v1/rag.py), [app/ops/api/v1/memory.py](../../app/ops/api/v1/memory.py), [app/ops/api/v1/metrics.py](../../app/ops/api/v1/metrics.py) (Modify)
*   **Type / Scope**: `api` REST / BFF / Metrics Routers
*   **Proposed Changes**: 3개 라우터에 중복 정의된 `_require_ops_pool()`과 반복 `try/except` 404/409 변환을 제거하고 `app/ops/dependencies.py`의 `Depends` 주입(`posts`/`policies`: `get_ops_session`, `rag`: `get_ops_session_factory` 단기 스코프 후 외부 `retrieval_client` 호출)으로 일원화한다.

##### 28. `app/ops/chat/__init__.py` (Create), `app/ops/chat/guards.py` (Create), `app/ops/chat/sse.py` (Create) & [app/ops/api/v1/chat.py](../../app/ops/api/v1/chat.py) (Modify)
*   **Type / Scope**: Chat SSE Orchestrator, Guards & Thin Router (Wave 3에 배치해 단일 편집 + Gate 3 통과 달성)
*   **Symbol-to-Module Mapping (Unidirectional DAG: `guards.py` ← `sse.py` ← `api/v1/chat.py`)**:
    *   `app/ops/chat/guards.py`: `_has_checkpointer`, `_get_thread_snapshot`, `_snapshot_exists`, `_extract_pending_interrupt`, `_extract_interrupt_payload`, `_assert_not_draining`, `_assert_thread_ownership_if_known`, `_resolve_chat_trace_id`, `_normalize_turn_uuid`, `_extract_last_human_messages`, `_extract_final_ai_text`.
    *   `app/ops/chat/sse.py`: `_STREAM_INTERRUPTION_ERRORS`, `is_stream_interruption_error`, `format_sse`, `LockReleasingStreamingResponse`, `_cancel_task`, `create_sse_stream_response`.
    *   `app/ops/api/v1/chat.py` (~210줄): `stream_chat` (`get_optional_ops_session_factory`, `require_not_draining`), `resume_chat` (`get_optional_ops_session_factory`, `require_not_draining`), `get_chat_history` (**`get_ops_session_factory`** — IDOR 조회 후 세션 닫고 `_get_thread_snapshot` 호출 뒤 이력 조회용 단기 세션 재오픈), 호환 re-export(`_is_stream_interruption_error`, `format_sse`, `_LockReleasingStreamingResponse`, `_create_sse_stream_response`).
*   **Proposed Changes**:
    *   `sse.py`에서 승격된 4개 설정은 `getattr(request.app.state, "<field>", settings.<field>)` 우선순위로 읽어 기존 동적 `app.state` 패치 테스트 3종을 보존한다.
    *   `lock_lost_event`/`sse_cancel_event` waiter Task를 루프 바깥에서 1회 생성하고, `get_task`는 15초 keepalive 타임아웃 시 취소하지 않고 유지(완료 시에만 소비·재생성, `finally`에서 전 태스크 취소·대기)하며 타임아웃 시 `": keepalive\n\n"` 송출, 최초 `token` 방출 시 `api_sse_ttft_seconds.labels(path=...).observe(...)` 1회 기록(토큰 전 실패 시 미기록), 26줄 중복 종료 분기 통합, `chat_stream` 트레이스 메타 `version: "v4.1"` 갱신을 적용한다.
    *   스트림 내부 `DB_POOL_TIMEOUT_ERRORS` 발생 시 `api_db_pool_exhausted_total.inc()` 후 SSE `error` 이벤트 송출로 종결하고, `SourceItemPayload` 검증 실패 항목은 `logger.warning` 후 스킵, 최외곽 `event_generator` catch는 `asyncio.CancelledError` 재발생 및 미처리 `Exception` 시 `ErrorEventPayload(code="stream_error", retryable=False, partial=has_emitted_tokens)` 송출로 처리한다.

##### 29. [app/relay/worker.py](../../app/relay/worker.py) (Modify) & [app/relay/main.py](../../app/relay/main.py) (Modify)
*   **Type / Scope**: `outbox-relay` Daemon (SQLAlchemy 2.0 Async)
*   **Proposed Changes**:
    *   `app/relay/main.py`: `create_async_pg_engine(cfg.ops_db_dsn, pool_size=1, max_overflow=1)` + Startup `SELECT 1` + 종료 `dispose()`, `configure_logging(..., log_format=cfg.log_format, app_env=cfg.app_env)` 전달.
    *   `app/relay/worker.py`: `OutboxRelay`가 `session_factory`를 주입받아 `_claim_batch()`를 `.cte()` + `with_for_update(skip_locked=True)` + `update(DomainOutbox).returning(...)` + 위치 인자 **`func.make_interval(0, 0, 0, 0, 0, 0, self._lease_timeout_sec)`**로 전환하고, `_release_unstarted_jobs()`를 `tuple_(DomainOutbox.id, DomainOutbox.lock_token).in_(pairs)` 단일 배치 UPDATE로 통합하며, `_mark_published()`의 `payload_json=None` TOAST 정리를 유지한다.

##### 30. [app/knowledge/worker/indexer.py](../../app/knowledge/worker/indexer.py) (Modify) & [app/knowledge/worker/main.py](../../app/knowledge/worker/main.py) (Modify)
*   **Type / Scope**: `rag-worker` Daemon (SQLAlchemy 2.0 Async + `pgvector.sqlalchemy`)
*   **Proposed Changes**:
    *   `app/knowledge/worker/main.py`: `create_async_pg_engine(cfg.knowledge_db_dsn, pool_size=2, max_overflow=2)` + Startup `SELECT 1` + 종료 `dispose()`, `configure_logging(..., log_format=cfg.log_format, app_env=cfg.app_env)` 전달.
    *   `app/knowledge/worker/indexer.py`: `KnowledgeIndexer`가 `session_factory`를 주입받아 `_is_stale_pre_embed()`, `_handle_upsert()`, `_handle_delete()`, `_record_failure_best_effort()`를 SQLAlchemy 2.0 Async로 전환한다. `_handle_upsert()`는 `if chunk_rows:` 가드 후 **32행 고정 분할 배치** `pg_insert(RagChunk).values(batch).on_conflict_do_update(...)`(`tsv_content` 명시 제외, `Vector(1024)`, `metadata_` `dict` 바인딩, 잔여 `len(batch) < 32` 배치에 `.execution_options(compiled_cache=None)`)를 실행한다. 예외 분리는 `handle_event()` L120을 `(SQLAlchemyError, PsycopgError)`로 유지하고 `_record_failure_best_effort()` L539만 `(SQLAlchemyError, PsycopgError, OSError, TimeoutError)`로 확장한다.

##### 31. `mcp_server/database.py` (Create), `mcp_server/views.py` (Create), [mcp_server/tools/rdb_tools.py](../../mcp_server/tools/rdb_tools.py) (Modify), [mcp_server/tools/external_tools.py](../../mcp_server/tools/external_tools.py) (Modify), [mcp_server/server.py](../../mcp_server/server.py) (Modify)
*   **Type / Scope**: Standalone `mcp-server` (SQLAlchemy 2.0 Async Core + Shared `httpx.AsyncClient` + `/ready`)
*   **Proposed Changes**:
    *   `mcp_server/database.py`: 독립 `to_sqlalchemy_psycopg_dsn()`, `create_mcp_engine(dsn, pool_size=2, max_overflow=2)`(`prepare_threshold=None`, `connect_timeout=5`, `pool_timeout=5.0`, `pool_recycle=1800`, `pool_pre_ping=True`, `pool_use_lifo=True`, `query_cache_size=200`), `check_mcp_engine_health(engine, timeout_sec=3.0)`(`asyncio.wait_for` 적용).
    *   `mcp_server/views.py`: 읽기 전용 VIEW 3종(`v_active_board_posts`, `v_active_policies`, `v_employee_ops_profile`)을 Core `Table`(`MetaData(schema="ops")`)로 선언한다.
    *   `mcp_server/tools/rdb_tools.py`: `AsyncEngine`을 받아 `select(...)` + 위치 인자 **`func.make_interval(0, 0, 0, days)`**로 전환해 f-string SQL 조합을 제거한다.
    *   `mcp_server/tools/external_tools.py`: 주입된 공유 `httpx.AsyncClient`를 재사용한다(Nager.Date 24h 인메모리 캐시는 도입하지 않음).
    *   `mcp_server/server.py`: `mcp_lifespan`에서 `mcp_engine`(Startup `SELECT 1`, 종료 `dispose()`)과 공유 `httpx.AsyncClient(follow_redirects=False, limits=httpx.Limits(max_connections=20, max_keepalive_connections=10))` 수명주기를 관리한다. `StaticTokenVerifier` 인증을 우회하는 `GET /ready`(`200 {"status": "ready"}` / `503 {"status": "not_ready", "reason": ...}` + `Retry-After: 5`), `@_traced_tool` 공통 계측 데코레이터(예외 로그 포함), `app/shared/logging.py`와 동일한 민감 키 마스킹·`uvicorn*` 전파를 적용하고, `mcp.run(..., show_banner=False, uvicorn_config={"log_config": None})`을 명시한다(`McpServerSettings`는 JSON 전용 유지).

##### 32. [scripts/eval_benchmark.py](../../scripts/eval_benchmark.py) (Modify) & [scripts/seed_data.py](../../scripts/seed_data.py) (Modify)
*   **Type / Scope**: Benchmark & Seed Scripts
*   **Proposed Changes**: `eval_benchmark.py`에서 `ops_pool` 임포트·생성·오픈·감사 로그 쓰기·종료([L39](../../scripts/eval_benchmark.py#L39), [L1003](../../scripts/eval_benchmark.py#L1003), [L1011](../../scripts/eval_benchmark.py#L1011), [L1045](../../scripts/eval_benchmark.py#L1045), [L1057](../../scripts/eval_benchmark.py#L1057), [L1183](../../scripts/eval_benchmark.py#L1183))를 `create_async_pg_engine`/`create_session_factory` 단기 세션 및 `dispose()`로 전환한다(`lg_pool`은 `AsyncPostgresStore`/`AsyncPostgresSaver`용 `psycopg_pool`로 유지하며 `query_checkpoint_blob_bytes`는 기존 독립 커넥션 유지). `seed_data.py:47`의 stale `app.core` docstring을 정리한다.

##### 33. [tests/integration/test_crud_outbox_hybrid_rag.py](../../tests/integration/test_crud_outbox_hybrid_rag.py), [tests/integration/test_memory_and_compression.py](../../tests/integration/test_memory_and_compression.py), [tests/integration/test_mcp_and_hitl.py](../../tests/integration/test_mcp_and_hitl.py), [tests/unit/test_sse_and_locks.py](../../tests/unit/test_sse_and_locks.py), `tests/unit/test_logging_and_metrics.py` (Modify)
*   **Type / Scope**: Wave 3 Integration & Unit Tests
*   **Proposed Changes**:
    *   `test_crud_outbox_hybrid_rag.py`: `ops_pool` 직접 참조(`L1435–1441`, `L1472–1494` — `tiny_pool`을 `create_async_pg_engine(..., pool_size=1, max_overflow=0, pool_timeout=0.2)` + `ops_session_factory` 스왑으로 교체)와 `OutboxRelay`(9건)/`KnowledgeIndexer`(9건) **총 18개** 생성자 호출을 `session_factory` 기반으로 갱신한다.
    *   `test_memory_and_compression.py`: `insert_chat_audit_log` 직접 호출(`L827–835`, `L1096–1103`)을 `ops_session_factory` 단기 세션으로 갱신하고, `L1148`의 `monkeypatch.setattr(chat_api, "insert_chat_audit_log", ...)` 대상을 `app.ops.chat.sse`로 갱신하며, `sqlalchemy.exc.TimeoutError` 케이스를 추가한다.
    *   `test_mcp_and_hitl.py`: `GET /ready` `200`/`503`(인증 우회 포함), `mcp-server` 엔진 `pg_prepared_statements == 0`, **Alembic 제외 대상 `mcp_server/views.py` VIEW 3종 컬럼과 PostgreSQL `information_schema.columns` 일치 검증** 테스트를 추가한다.
    *   `test_sse_and_locks.py`: `create_ops_pool` 모킹(`L1237–1260`)을 `create_async_pg_engine` 모킹으로 교체하고, `locks.py` `register_script`/`NoScriptError` 복구, SSE `: keepalive\n\n` 송출(`sse_keepalive_interval_sec=0.05`), 비정상 `SourceItemPayload` 스킵 복원력, `obs.shutdown()` 3초 데몬 스레드 타임아웃 격리 테스트를 추가한다.
    *   `test_logging_and_metrics.py`: Wave 3 완료 항목인 `api` `TraceIdMiddleware` REST/SSE 2중 분리 Histogram·`/metrics` 자기 집계 제외, `api_sse_ttft_seconds` 최초 토큰 1회 기록(토큰 전 실패 시 0회), `mcp-server` 로그 필수 키·마스킹 일치 검증을 추가한다.

---

#### Wave 4 — SDK 결합 축소 · `nodes.py` 패키지 분할 · 4서비스 격리 가드 · 문서/ADR · 10컨테이너 최종 게이트

##### 34. [app/ops/llm.py](../../app/ops/llm.py) (Modify) & [app/ops/observability.py](../../app/ops/observability.py) (Modify)
*   **Type / Scope**: LLM Gateway Adapter & Langfuse v5 Observability Boundary
*   **Proposed Changes**:
    *   `app/ops/llm.py`: `_astream`의 `stream_usage` keyword-only 하드코딩을 `**kwargs` 패스스루로 완화하고 `ModelRouter._get_http_client()`에 `httpx.Limits(max_connections=100, max_keepalive_connections=40)`를 명시한다. `_litellm_header_slot_var`를 모듈 내부 전용(`slot.managed`가 `True`일 때만 기록)으로 축소하고 교차 모듈 `litellm_model_header_var`, `consume_litellm_model_header()`, `clear_litellm_model_header()`를 삭제한다.
    *   `app/ops/observability.py`: `observe_operation()` 169줄 `@observe()` 상태머신을 공개 `obs.client.start_as_current_observation(as_type=..., name=...)` 기반 ~45줄 fail-open 래퍼로 축소하고 `_in_rag_observation_var`/`rag_observation_scope`/`is_in_rag_observation_scope`를 제거한다. `LiteLLMAwareCallbackHandler.on_llm_end()`가 `response_metadata["litellm_model_name"]`을 읽어 Pydantic **`response.model_copy(deep=True)`** 복사본의 `llm_output` 및 마지막 generation `response_metadata["model_name"]`을 보정하도록 정리하고 `on_*_start`의 `clear_litellm_model_header()`를 제거한다.

##### 35. [app/ops/agent/prompts.py](../../app/ops/agent/prompts.py) (Modify), [app/ops/agent/tools.py](../../app/ops/agent/tools.py) (Modify), [app/ops/agent/graph.py](../../app/ops/agent/graph.py) (Modify)
*   **Type / Scope**: Agent Prompts, Tools & Graph Builder
*   **Proposed Changes**: `nodes.py:1061` 인라인 HITL 거절 폴백 프롬프트를 `prompts.py`의 `HITL_REJECTED_FALLBACK_SYSTEM_PROMPT` 상수로 이관하고, `tools.py:128`의 RAG 도구 호출을 `retrieval_client.search(..., observe_span=False)`로 교체하며, `graph.py:41`의 stale `Phase 3~4` docstring을 정리한다.

##### 36. [app/ops/agent/nodes.py](../../app/ops/agent/nodes.py) (Delete) & `app/ops/agent/nodes/__init__.py`, `app/ops/agent/nodes/streaming.py`, `app/ops/agent/nodes/compression.py`, `app/ops/agent/nodes/tool_execution.py`, `app/ops/agent/nodes/reasoning.py` (Create)
*   **Type / Scope**: Agent Node Package Decomposition (Unidirectional DAG)
*   **Symbol-to-Module Mapping (`streaming.py` ← `compression.py` / `tool_execution.py` / `reasoning.py` ← `__init__.py`)**:
    *   `app/ops/agent/nodes/streaming.py`: `extract_streamable_text`, `should_stream_chunk`, `_get_context`, `_get_last_ai_turn_message`, `_extract_clean_ai_text`, `_dedupe_sources`, `_has_rag_unavailable_signal`.
    *   `app/ops/agent/nodes/compression.py`: `PRUNE_TRIGGER_MESSAGES`, `PRUNE_KEEP_MESSAGES`, `MIN_PRUNE_MESSAGES`, `select_messages_to_prune`, 압축 노드 빌더(`trim_messages` 호출부).
    *   `app/ops/agent/nodes/tool_execution.py`: `make_approval_id`, `_split_tool_calls`, `_sanitize_write_display_args`, Read/RAG 85줄 중복 실행 헬퍼 통합, HITL 승인·거절 도구 실행 노드(프로덕션 `assert tool_msg is not None` [L994](../../app/ops/agent/nodes.py#L994) → `if tool_msg is None: raise RuntimeError("Expected ToolMessage from tool execution")`).
    *   `app/ops/agent/nodes/reasoning.py`: 추론·라우팅·응답 생성 노드(`HITL_REJECTED_FALLBACK_SYSTEM_PROMPT` 사용).
    *   `app/ops/agent/nodes/__init__.py`: `build_agent_nodes()` 조립(stale `Phase 3~4` docstring [L265](../../app/ops/agent/nodes.py#L265) 제거) + 기존 공개 심볼 전체 facade re-export.

##### 37. [tests/unit/test_graph_guardrails.py](../../tests/unit/test_graph_guardrails.py) & [tests/unit/test_import_isolation_and_sdk_guards.py](../../tests/unit/test_import_isolation_and_sdk_guards.py) (Modify)
*   **Type / Scope**: Guardrail, 4-Service Import Isolation & SDK Contract Unit Tests
*   **Proposed Changes**:
    *   `test_graph_guardrails.py`: `_FakeRetrievalClient.search()`([L220](../../tests/unit/test_graph_guardrails.py#L220))에 `observe_span: bool = True` 파라미터를 추가(단위 3건 + `test_memory_and_compression.py` 통합 3건 호환)하고, `L1251`의 `patch.object(nodes_mod, "trim_messages", ...)` 대상을 `app.ops.agent.nodes.compression`으로 갱신한다.
    *   `test_import_isolation_and_sdk_guards.py`:
        *   `api` 서브프로세스 프로브([L77](../../tests/unit/test_import_isolation_and_sdk_guards.py#L77))에서 `import migrations.runner`를 제거하고, 4개 서비스 전체 격리 프로브를 완성한다: `api`(6종 + `alembic` + `pgvector` 미로드), `outbox-relay`(`pgvector` + `kiwipiepy` + `alembic` + `fastapi` + **`langgraph`** 미로드), `retrieval-service`(`sqlalchemy` + `alembic` 미로드), **`mcp-server`**(`mcp_server/.venv/bin/python` 서브프로세스로 `app.shared` + `pgvector` + `langgraph` + `alembic` 미로드 검증).
        *   private `langfuse._client.observe.get_client` 몽키패치를 공개 `obs._client.start_as_current_observation` 주입으로 대체하고, `TestLiteLLMAwareCallbackHandlerGuards`와 `TestChatOpenAISdkGuardsAndHttpxHooks`(L28, L170–246, L444–463)를 교차 `ContextVar` 삭제 및 `response.model_copy(deep=True)` 불변 복사본 계약에 맞게 갱신한다.
        *   4개 핵심 SDK 메서드(`ChatOpenAI._astream`, `ChatOpenAI._agenerate`, `Langfuse.start_as_current_observation`, `CallbackHandler.on_llm_end`)에 `inspect.signature` 계약 가드를 추가한다.

##### 38. `README.md` (Create), [docs/architecture.md](../architecture.md) (Modify), [2026-12-21_DRIFT_REPORT.md](../../2026-12-21_DRIFT_REPORT.md) (Delete)
*   **Type / Scope**: Portfolio Entry Documentation & Architecture Specification
*   **Proposed Changes**:
    *   저장소 루트에 `README.md`(시스템 토폴로지 요약, 핵심 아키텍처 결정 요약, 3줄 빠른 실행, 설계 문서·ADR 링크)를 신설한다.
    *   `docs/architecture.md`에 **4계층 5필드 ADR**(4계층: ① 데이터 접근·마이그레이션, ② 로깅·관측, ③ 기술적 예외 2경계, ④ 기각된 외부 라이브러리 대안 5종 Alternative G–K; 5필드: `Decision`, `Context & Evidence`, `Rejected Alternatives`, `Consequences & Limits`, `Exit / Revisit Trigger`)을 추가한다. `structlog` 어댑터 채택 및 stdlib 콜사이트 유지 근거, `app/shared/sqlalchemy.py`·`app/ops/domain/models.py` 공유 경계, 단일 `Dockerfile` 런타임 import 격리, 2-Tier Gemini 모델 라우팅 유지, "`api` Langfuse Span + 전 서비스 `X-Trace-Id` 로그 상관관계" 관측 범위를 v4.1로 동기화한다([docs/designs/v4_architecture.md](v4_architecture.md) 무수정 보존).
    *   루트의 일회성 스냅샷 산출물 `2026-12-21_DRIFT_REPORT.md`를 삭제한다.

---

### Verification Plan

#### Verification Prerequisites (Gates 1–4 공통)

*   **통합 테스트 백킹 컨테이너**: Gate 1–3의 통합 테스트(`POSTGRES_HOST_PORT=5433`, `LITELLM_HOST_PORT=4001`) 실행 전 로컬 Compose의 인프라 컨테이너(`docker compose up -d postgres redis rabbitmq infinity litellm`)가 기동되어 있어야 한다.
*   **`MIGRATION_DB_DSN`**: 로컬 테스트 PG superuser/migration 계정 DSN(예: `postgresql://postgres:postgres@127.0.0.1:5433/ops_flow`, `.env` 기준)을 지정하며, `uv run alembic check`는 `python -m migrations.runner` 적용 완료 DB에서 실행한다.
*   **다중 레플리카 및 실제 LLM 마커**: `-m multi_replica` 실행 전 `docker compose --profile multi-replica up -d api-2`로 2번째 `api` 레플리카를 기동하며, `-m live_llm` 실행 시 유효한 `GEMINI_API_KEY`가 `.env`에 설정되어 있어야 한다.

#### Gate 1 (Wave 1 종료 — 의존성 · `structlog` · 공통 미들웨어 · `locks` · `retrieval-service` 검증)

*   **Lockfile, Sync & Lint**:
    *   `uv lock --check && uv lock --directory mcp_server --check`
    *   `uv run ruff check app mcp_server migrations scripts tests`
*   **Unit & Regression**:
    *   `uv run pytest tests/unit/test_logging_and_metrics.py tests/unit/test_sse_and_locks.py tests/unit/test_rrf_and_abstention.py -v`
    *   `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m "not live_llm and not multi_replica and not infra_chaos"` (기존 193개 기본 회귀 0건)
*   **Pass Criteria**: `DrainingUvicornServer` `config.log_config is None`, `structlog` `event`/`message` 보존 + 민감 키/DSN 마스킹 + `lock_token`/`*_tokens` 비마스킹, `uvicorn.access` JSON 전파, `TraceIdMiddleware` 32-hex 정규화 및 `on_request_complete` 콜백, `locks.py` `min(interval_sec, 2.0, remaining_before_fence)` 하트비트 테스트 통과, `rabbitmq.py` `0.5s` 지연 `nack`, `retrieval-service` `asyncio.timeout(14.5)` + 전 모드 `SET LOCAL statement_timeout='3s'` 통과.

#### Gate 2 (Wave 2 종료 — Alembic · 3-Role 권한 · `app/` 3엔진 PgBouncer · `KnowledgeBase` 일치 검증)

*   **Migration & Schema Diff**:
    *   빈 테스트 DB 대상 `python -m migrations.runner` 2회 연속 실행(1회차 `0001_v4_0_baseline` 적용 → 2회차 `applied == []` 멱등성)
    *   레거시 v4.0 DB(`ops.schema_migrations('001_init.sql')` 존재, `ops.alembic_version` 미존재)에서 `apply_migrations()` 무중단 전환(`DuplicateTable` 0건)
    *   `MIGRATION_DB_DSN=... uv run alembic check` **exit 0 (빈 diff)** 및 LangGraph 8종·`knowledge`·VIEW 3종 삭제 오탐 0건 실측
*   **Integration**:
    *   `POSTGRES_HOST_PORT=5433 uv run pytest tests/integration/test_alembic_and_orm.py tests/integration/test_db_roles_and_views.py -v`
*   **Pass Criteria**: 3-Role 모두 `ops.alembic_version` 접근 시 `SQLSTATE 42501`(레거시 업그레이드 DB에서는 보존된 `ops.schema_migrations`도 `SQLSTATE 42501`), `app/` 3개 SQLAlchemy 엔진(`api`, `outbox-relay`, `rag-worker`) 6회 파라미터 쿼리 후 `pg_prepared_statements == 0`, `KnowledgeBase` 2테이블 `information_schema.columns` 일치 통과.

#### Gate 3 (Wave 3 종료 — 4서비스 SQLAlchemy 2.0 Async · `Depends` DI · `chat.py` 분할 · `mcp-server` 검증)

*   **Integration & Unit**:
    *   `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest tests/integration/test_crud_outbox_hybrid_rag.py tests/integration/test_memory_and_compression.py tests/integration/test_mcp_and_hitl.py tests/unit/test_sse_and_locks.py tests/unit/test_logging_and_metrics.py -v`
*   **Pass Criteria**: 200KiB `413` 0-row 사전 차단, `outbox-relay` 위치 인자 `make_interval` + `payload_json=NULL` TOAST 정리, `rag-worker` 32행 분할 배치 UPSERT(`tsv_content` 자동 생성), `mcp-server` VIEW 3종 조회·`views.py` `information_schema` 일치·`mcp-server` 엔진 `pg_prepared_statements == 0`·`/ready 200/503`(인증 우회), REST `503 db_pool_exhausted` 및 SSE 내부 `error` + 메트릭 증가, SSE `: keepalive\n\n`·`SourceItemPayload` 스킵·`obs.shutdown()` 3초 데몬 스레드 격리, `api` REST/SSE/TTFT 3종 Histogram 상호 미오염·`/metrics` 자기 집계 제외·`mcp-server` 로그 스키마 일치 통과.

#### Gate 4 (Wave 4 종료 — Release Gate · 4서비스 격리 · 전 마커 199+ · 10컨테이너 자원 실측)

*   **Static & Contract Checks**:
    *   `uv lock --check && uv lock --directory mcp_server --check`
    *   `uv run ruff check app mcp_server migrations scripts tests`
    *   `MIGRATION_DB_DSN=... uv run alembic check` (exit 0)
    *   `uv run pytest tests/unit/test_import_isolation_and_sdk_guards.py tests/unit/test_graph_guardrails.py -v` (4개 서비스 격리 프로브 [`api`, `outbox-relay` (`langgraph` 포함), `retrieval-service`, `mcp-server` (`mcp_server/.venv/bin/python`)] 및 4개 `inspect.signature` SDK 계약 가드 통과)
*   **Full Regression (All Markers — 199+ Tests)**:
    *   기본 통합/단위: `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m "not live_llm and not multi_replica and not infra_chaos"`
    *   다중 레플리카(`docker compose --profile multi-replica up -d api-2`): `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m multi_replica -v`
    *   인프라 장애 Fail-Closed: `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m infra_chaos -v`
    *   실제 LLM 스모크(`GEMINI_API_KEY` 필요): `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m live_llm -v`
*   **10-Container Compose, Resource & JSON Log Gate**:
    *   기존 `pg_data` 볼륨 보존 상태 및 클린 볼륨 양쪽에서 `docker compose build && docker compose up -d` 기동(`migration` exit 0, `mcp-server /ready 200`)
    *   총량 게이트: `uv run python scripts/gate_infinity_resources.py --mode full` — 10컨테이너 총 RAM `< 6.5 GiB` 및 `infinity < 4.0 GiB` PASS
    *   컨테이너별 상한 및 대용량 색인 피크 실측(별도 `docker stats --no-stream` + 200KiB 근접 문서 색인 시나리오): `rag-worker < 768m`, `retrieval-service < 768m`, `api < 512m`, `outbox-relay < 256m`, `mcp-server < 256m` PASS
    *   `docker logs`에서 `api`, `retrieval-service`, `outbox-relay`, `rag-worker`, `mcp-server` 전 라인 유효 JSON 포맷 및 민감 키 비노출 확인

---

*Drafted with EGM*

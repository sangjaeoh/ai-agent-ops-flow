# `ai-agent-ops-flow` (v0.1.0)

[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![CI Workflow](https://img.shields.io/badge/CI-ruff%20%7C%20mypy%20%7C%20pytest-2088FF?logo=githubactions&logoColor=white)](.github/workflows/ci.yml)
[![Code Style: Ruff](https://img.shields.io/badge/linter-ruff-D7FF64?logo=ruff&logoColor=black)](pyproject.toml)
[![Type Checker: Mypy](https://img.shields.io/badge/typecheck-mypy-2A6DB2)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**10컨테이너 이벤트 기반 도메인 분리 · Stateless HPA `api` · SQLAlchemy 2.0 Async + Alembic · LiteLLM Proxy · 자체 호스팅 `Infinity` INT8 ONNX**로 구현한 사내 워크스페이스 Ops 허브 AI 에이전트 레퍼런스 아키텍처입니다. (패키지 릴리스 버전 `v0.1.0` · 아키텍처 세대 `v4.1`)

---

## 시스템 토폴로지 요약 (10 Resident Containers + 1 Oneshot Migration)

```mermaid
flowchart LR
    Client["Client / Swagger / Test Console"] -->|"HTTP / SSE + X-User-Id / X-Trace-Id"| API["api:8000\nFastAPI + LangGraph + BFF + /metrics\n(SQLAlchemy 4+2 + LangGraph Pool 8)"]

    API -->|"ops CRUD / Outbox / Saver / Store"| PG[("postgres:5432\nPG 17: ops / knowledge / extensions")]
    API -->|"Lua CAS Lock + Heartbeat (DB0)"| Redis[("redis:6379\n64MiB noeviction")]
    API -->|"ChatOpenAI ops-fast / ops-main"| LiteLLM["litellm:4000\nConfig-Only + Redis DB1"]
    API -->|"POST /v1/search + /v1/sync-status"| Retrieval["retrieval-service:8002\n3-Ch RRF + Rerank (psycopg_pool 6)"]
    API -->|"Streamable HTTP /mcp"| MCP["mcp-server:8001\nFastMCP 독립 이미지 (SQLAlchemy Core 2+2)"]
    API -.->|"start_as_current_observation + CallbackHandler"| Langfuse["Langfuse v5 OTel\n(Fail-Open No-Op)"]

    PG -->|"ops.domain_outbox (SKIP LOCKED)"| Relay["outbox-relay\nSQLAlchemy 1+1"]
    Relay -->|"Publisher Confirm (upsert / delete)"| RMQ[("rabbitmq:5672\n5 Quorum Queues + Retry + DLQ")]
    RMQ -->|"rag.index.upsert + rag.index.delete"| Worker["rag-worker\nKiwi + 32-Row Batch UPSERT (SQLAlchemy 2+2)"]
    Worker -->|"POST /v1/embeddings"| LiteLLM
    Worker -->|"Atomic Swap"| PG
    Retrieval -->|"POST /v1/embeddings + /v1/rerank"| LiteLLM
    Retrieval -->|"3-Channel Hybrid SQL"| PG
    MCP -->|"SELECT active VIEWs only"| PG
    LiteLLM -->|"Gemini 3.5 / 3.1 Flash Lite"| ExtLLM["External LLM"]
    LiteLLM -->|"num_retries=0"| Infinity["infinity:7997\nbge-m3 + bge-reranker-v2-m3 INT8 ONNX"]
```

| 도메인 / 역할 | 컨테이너 | 데이터 접근 계층 | DB Role / 경계 |
| :--- | :--- | :--- | :--- |
| **Ops API & Agent** | `api` (`:8000`), `outbox-relay` | SQLAlchemy 2.0 Async (`ops` 4+2 / 1+1) + LangGraph `psycopg_pool` (8) | `ops_api_rw` (`ops`) |
| **Knowledge & Hybrid RAG** | `rag-worker`, `retrieval-service` (`:8002`) | `rag-worker` SQLAlchemy 2.0 Async (2+2) / `retrieval-service` `psycopg_pool` (6, 예외) | `knowledge_rw` (`knowledge, extensions`) |
| **MCP Tool Server** | `mcp-server` (`:8001`, 독립 Docker 이미지) | SQLAlchemy 2.0 Async Core VIEW 3종 (2+2) | `mcp_readonly` (`ops` VIEW 3종 전용) |
| **AI Gateway & Local ML** | `litellm` (`:4000`), `infinity` (`:7997`) | Config-Only + Redis DB1 / INT8 ONNX `:ro` 마운트 | Gemini 2-Tier + 자체 호스팅 bge-m3 |
| **Core Infrastructure** | `postgres`, `redis`, `rabbitmq` + `migration` (oneshot) | Alembic (`OpsBase`) + LangGraph setup + 3-Role `GRANT/REVOKE` | `migrations/runner.py` 단일 진입점 |

---

## 핵심 아키텍처 결정 요약 (v4.1 Standard Stack)

1. **4+2 하이브리드 DB 계층 & PgBouncer 무분기 호환**: 업무·워커·뷰 조회 4개 서비스(`api`, `outbox-relay`, `rag-worker`, `mcp-server`)를 **SQLAlchemy 2.0 Async (`postgresql+psycopg://`)**로 표준화하고, 3채널 Hybrid RAG RRF CTE(`retrieval-service`)와 LangGraph SDK 풀 2곳만 공식 `psycopg_pool` 예외로 유지합니다. 전 서비스 `prepare_threshold=None`으로 PgBouncer Transaction Pooling과 코드 분기 없이 호환됩니다.
2. **Alembic + LangGraph + 3-Role 공존 부트스트랩**: `python -m migrations.runner` 단일 진입점이 `pg_advisory_lock` 하에 레거시 v4.0 자동 스탬프 → Alembic `upgrade("head")` (`SET LOCAL lock_timeout='5s'`) → LangGraph `setup()` → 3-Role `GRANT` 및 `ops.alembic_version` `REVOKE ALL`(`SQLSTATE 42501`)을 원자적으로 조율합니다.
3. **전 서비스 100% JSON 구조화 로깅 · Prometheus RED/TTFT · Langfuse v5**: `structlog.stdlib.ProcessorFormatter` 어댑터와 `mcp_server/log_config.py`(`McpJsonFormatter`)가 전 5개 앱 서비스의 부팅 첫 줄부터 민감 키·DSN 마스킹된 JSON 로그를 출력합니다. `api`는 REST·SSE·TTFT 3종 Histogram(`GET /metrics`)과 `observed_span()` 기반 Langfuse v5 Span + 전 서비스 `X-Trace-Id` 로그 상관관계를 제공합니다.
4. **Stateless HPA `api` & 장애 격리**: 5개 서비스(`api`, `outbox-relay`, `retrieval-service`, `rag-worker`, `mcp-server`) 런타임 import 격리(`tests/unit/test_import_isolation.py`), `OpsRuntime` 단일 DI 컨테이너, `RedisThreadLock`(EVALSHA + 10s 하트비트 + 자가 펜싱 + `release_lock_bounded`), 90초 Graceful Shutdown(`83s < 90s`, Langfuse 3s 데몬 스레드 격리), `Infinity` 장애 시 `RAG_SERVICE_UNAVAILABLE` Fail-Closed 및 `/ready 200` 유지.
5. **로컬 `< 6.5 GiB` 예산 & 정량 검증**: 2-Tier Gemini 라우팅(`gemini/gemini-3.5-flash-lite`, `gemini/gemini-3.1-flash-lite`), 32행 분할 배치 UPSERT(`rag-worker < 768m`), `retrieval-service` `asyncio.timeout(14.5)` + `statement_timeout='3s'`, 5-버킷 검색·라우팅·10턴 압축 벤치마크.

---

## Code Reading Tour

핵심 운영 불변식과 계층 분리를 코드로 빠르게 확인하려면 아래 순서로 읽어보는 것을 권장합니다.

| 순서 | 영역 | 핵심 진입 파일 | 확인할 설계 포인트 |
| :---: | :--- | :--- | :--- |
| **1** | **공유 계약 & 격리** | [`app/shared/enums.py`](app/shared/enums.py) · [`app/shared/retrieval_contracts.py`](app/shared/retrieval_contracts.py) · [`app/shared/ml_client.py`](app/shared/ml_client.py) | 서비스 간 `StrEnum`·정본 DTO 단일화, `_LiteLLMHttpTransport` 합성, 임베딩/리랭크 Fail-Closed 검증 |
| **2** | **런타임 DI & 드레인** | [`app/ops/runtime.py`](app/ops/runtime.py) · [`app/ops/dependencies.py`](app/ops/dependencies.py) · [`app/ops/server.py`](app/ops/server.py) | 영속 `OpsRuntime` (`app.state.runtime`), 조기 `SIGTERM` 보존, `83s < 90s` Graceful Shutdown |
| **3** | **채팅 서비스 & SSE** | [`app/ops/chat/service.py`](app/ops/chat/service.py) · [`app/ops/chat/sse_protocol.py`](app/ops/chat/sse_protocol.py) · [`app/ops/chat/sse.py`](app/ops/chat/sse.py) | `ChatService` 단명 DB 세션·IDOR 선검증, `LockReleasingStreamingResponse` 단일 락 해제, `GuardedSseStreamRunner` 15s keepalive |
| **4** | **LangGraph 에이전트** | [`app/ops/agent/graph.py`](app/ops/agent/graph.py) · [`app/ops/agent/nodes/reasoning.py`](app/ops/agent/nodes/reasoning.py) · [`app/ops/agent/nodes/tool_execution.py`](app/ops/agent/nodes/tool_execution.py) · [`app/ops/agent/nodes/compression.py`](app/ops/agent/nodes/compression.py) | `ReasoningNodes`/`ToolExecutionNodes`/`CompressionNodes`, Bounded ReAct(`max_iterations=3`), 1건 pop HITL(`interrupt()`), `HumanMessage` 경계 압축 |
| **5** | **분산 락 & 관측성** | [`app/ops/locks.py`](app/ops/locks.py) · [`app/ops/observability.py`](app/ops/observability.py) · [`app/ops/retrieval_client.py`](app/ops/retrieval_client.py) | `RedisThreadLock` EVALSHA Lua CAS·하트비트 자가 펜싱, `ObservationScope` + `observed_span()` 단일 fail-open 코어 |
| **6** | **Outbox & Hybrid RAG** | [`app/relay/worker.py`](app/relay/worker.py) · [`app/knowledge/worker/indexer.py`](app/knowledge/worker/indexer.py) · [`app/knowledge/api/retriever.py`](app/knowledge/api/retriever.py) | `SKIP LOCKED` 2단계 클레임, `(source_version, op_rank)` 단조 Atomic Swap, 3채널 RRF + Rerank + Abstention |
| **7** | **독립 MCP & 마이그레이션** | [`mcp_server/server.py`](mcp_server/server.py) · [`mcp_server/log_config.py`](mcp_server/log_config.py) · [`migrations/runner.py`](migrations/runner.py) | `app/shared/` 비의존 MCP 서버·VIEW 3종 Core 쿼리, Alembic + LangGraph + 3-Role 권한 원자 부트스트랩 |

---

## 패키지 구조 요약

```text
ai-agent-ops-flow/
├── Makefile / LICENSE / .github/workflows/ci.yml
├── app/
│   ├── shared/        # version, heartbeat, enums, retrieval_contracts, outbox_model, sqlalchemy, database(psycopg_pool 예외),
│   │                  # logging, errors, middleware(TraceId + SecurityHeaders), events, ml_client(EmbeddingsProtocol), broker/
│   ├── ops/           # runtime(OpsRuntime), dependencies, server, main, locks, llm, observability, metrics, retrieval_client, mcp_client,
│   │                  # domain/{models,schemas,repository,repositories/}, chat/{guards,service,sse_protocol,sse}, agent/{state,prompts,tools,memory,graph,nodes/}, api/v1/
│   ├── relay/         # outbox-relay (SQLAlchemy 2.0 Async 2-Phase Claim + Confirm, shared/outbox_model 사용)
│   ├── knowledge/     # models, chunker, tokenizer, worker/(rag-worker), api/(retrieval-service)
│   └── static/        # 번들러 없는 정적 콘솔 (index.html, css/, js/{views,components}/ — innerHTML 0건)
├── docker/            # postgres/, rabbitmq/, litellm/{litellm_config.yaml, litellm_config.test.yaml}
├── mcp_server/        # 완전 독립 Docker 이미지 (log_config, database, views, tool_registry, server, tools/)
├── migrations/        # Alembic env/versions + runner.py 단일 부트스트랩 진입점
├── scripts/           # _common, prepare_infinity_onnx, gate_infinity_resources, smoke_litellm, seed_data, eval_benchmark, eval/
└── tests/             # helpers.py, unit/(15개 모듈, 235건), integration/(helpers.py + 9개 모듈, 44건), frontend/(4개 *.test.mjs, 20건)
```

---

## 빠른 실행 (Quickstart) & 개발 명령 (`Makefile`)

```bash
cp .env.example .env   # GEMINI_API_KEY 등 설정 (포트 충돌 시 POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 지정)
make setup             # 루트(.venv) 및 독립 mcp_server(.venv) 가상환경 동기화
make prepare-onnx      # .cache/infinity_onnx/{bge-m3,bge-reranker-v2-m3} INT8 ONNX 모델 준비
make up                # ONNX 캐시 사전 확인 후 docker compose up -d --build
make seed              # uv run python scripts/seed_data.py --wait
```

개발 검증 명령:

```bash
make check             # lint + format-check + typecheck + test-unit + test-frontend
make lint              # uv run ruff check . (C901<=15 & 보안 린트 포함)
make format-check      # uv run ruff format --check .
make lock-check        # uv lock --check && uv lock --directory mcp_server --check
make typecheck         # uv run mypy app mcp_server migrations scripts
make test-unit         # uv run pytest tests/unit (235 passed, 0 warnings)
make test-frontend     # node --test tests/frontend/*.test.mjs (20 passed)
POSTGRES_HOST_PORT=5433 make test-int  # 기본 통합 테스트 (38/44 passed; live_llm/multi_replica/infra_chaos 제외)
```

*   API 테스트 콘솔 / Swagger UI: `http://localhost:8000` / `http://localhost:8000/docs`
*   헬스 · 메트릭: `http://localhost:8000/ready`, `http://localhost:8000/metrics`, `http://localhost:8001/ready`, `http://localhost:8002/ready`
*   로컬 포트 오버라이드 예시: `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 docker compose up -d`

---

## 설계 문서 및 ADR 안내

*   **[docs/architecture.md](docs/architecture.md)** — v4.1 아키텍처 명세 정본 (패키지 경계, 4+2 DB 매트릭스, 90s 종료 예산, 보안 위협 모델)
*   **[4계층 5필드 ADR](docs/architecture.md#32-v41-아키텍처-의사결정-기록-4계층-5필드-adr)** — 데이터 접근·Alembic, `structlog`·관측, 기술적 예외 2경계, 기각된 외부 라이브러리 5종(Alternative G–K) 의사결정 기록
*   **[docs/designs/v4_1_standard_stack.md](docs/designs/v4_1_standard_stack.md)** — v4.1 표준 스택 정렬·Alembic·`structlog`·SDK 결합 축소 설계 및 구현 계획 정본
*   **[docs/designs/v4_architecture.md](docs/designs/v4_architecture.md)** — v3.0 → v4.0 델타 설계 정본 (보존본)
*   **[docs/implementation-plan.md](docs/implementation-plan.md)** — DDL, API/브로커/도구 계약 및 Phase 5 정량 벤치마크 실측 기록

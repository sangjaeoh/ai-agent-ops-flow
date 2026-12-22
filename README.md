# `ai-agent-ops-flow` (v0.1.0)

[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![CI Workflow](https://img.shields.io/badge/CI-ruff%20%7C%20mypy%20%7C%20pytest-2088FF?logo=githubactions&logoColor=white)](.github/workflows/ci.yml)
[![Code Style: Ruff](https://img.shields.io/badge/linter-ruff-D7FF64?logo=ruff&logoColor=black)](pyproject.toml)
[![Type Checker: Mypy](https://img.shields.io/badge/typecheck-mypy-2A6DB2)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**10컨테이너 이벤트 기반 도메인 분리 · 5노드 Bounded ReAct 에이전트 · SQLAlchemy 2.0 Async + Alembic · LiteLLM Proxy(`ops-chat`) · 자체 호스팅 `Infinity` INT8 ONNX**로 구현한 사내 워크스페이스 Ops 허브 AI 에이전트 레퍼런스 아키텍처입니다. (패키지 릴리스 버전 `v0.1.0` · 아키텍처 세대 `v4.1`)

> 팀 규칙·패키지 격리·새 슬라이스 체크리스트 정본: **[CONTRIBUTING.md](CONTRIBUTING.md)** (AI 에이전트 규칙: [`AGENTS.md`](AGENTS.md))

---

## 시스템 토폴로지 요약 (10 Resident Containers + 1 Oneshot Migration)

```mermaid
flowchart LR
    Client["Client / Web Console / Swagger"] -->|"HTTP / SSE + X-User-Id / X-Trace-Id"| API["api:8000\nFastAPI + 5-Node LangGraph + BFF + /metrics\n(SQLAlchemy 4+2 + LangGraph Pool 8)"]

    API -->|"ops CRUD / Outbox / Checkpointer / Audit"| PG[("postgres:5432\nPG 17: ops / knowledge / extensions")]
    API -->|"Lua CAS Lock (TTL 120s, DB0)"| Redis[("redis:6379\n64MiB noeviction")]
    API -->|"ChatOpenAI ops-chat"| LiteLLM["litellm:4000\nConfig-Only + Redis DB1"]
    API -->|"POST /v1/search + GET /v1/sync-status"| Retrieval["retrieval-service:8002\n3-Ch RRF + Rerank (psycopg_pool 6)"]
    API -->|"Streamable HTTP /mcp"| MCP["mcp-server:8001\nFastMCP 독립 이미지 (SQLAlchemy Core 2+2)"]
    API -.->|"sse.py obs.trace_span + CallbackHandler"| Langfuse["Langfuse v5 OTel\n(Fail-Open No-Op)"]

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
| **AI Gateway & Local ML** | `litellm` (`:4000`), `infinity` (`:7997`) | Config-Only + Redis DB1 / INT8 ONNX `:ro` 마운트 | `ops-chat` + 자체 호스팅 `bge-m3` |
| **Core Infrastructure** | `postgres`, `redis`, `rabbitmq` + `migration` (oneshot) | Alembic (`OpsBase`) + `AsyncPostgresSaver.setup()` + 3-Role `GRANT/REVOKE` | `migrations/runner.py` 단일 진입점 |

---

## 핵심 아키텍처 결정 요약 (v4.1 Standard Stack)

1. **4+2 하이브리드 DB 계층 & PgBouncer 무분기 호환**: 업무·워커·뷰 조회 4개 서비스(`api`, `outbox-relay`, `rag-worker`, `mcp-server`)를 **SQLAlchemy 2.0 Async (`postgresql+psycopg://`)**로 표준화하고, 3채널 Hybrid RAG RRF CTE(`retrieval-service`)와 LangGraph Checkpointer 풀 2곳만 공식 `psycopg_pool` 예외로 유지합니다. 전 서비스 `prepare_threshold=None`으로 PgBouncer Transaction Pooling과 코드 분기 없이 호환됩니다.
2. **Alembic + LangGraph + 3-Role 공존 부트스트랩**: `python -m migrations.runner` 단일 진입점이 `pg_advisory_lock` 하에 레거시 v4.0 자동 스탬프 → Alembic `upgrade("head")` (`SET LOCAL lock_timeout='5s'`) → `AsyncPostgresSaver.setup()` → 3-Role `GRANT` 및 `ops.alembic_version` `REVOKE ALL`(`SQLSTATE 42501`)을 원자적으로 조율합니다.
3. **5노드 Bounded ReAct + 경계 안전 슬라이딩 윈도우 + 단일 `ops-chat`**: `prepare_turn` → `agent_reasoner` ↔ `execute_read_tools` / `execute_write_tool(HITL)` → `finalize_turn` 5노드 단일 ReAct + Native Tool Calling 구조로 통합했습니다. 세션 원문은 `AsyncPostgresSaver`와 `ops.chat_audit_logs`에 보존하되, 모델 호출 시 `trim_conversation_window(messages, max_turns=8)`로 `HumanMessage` 경계·`AIMessage(tool_calls)`+`ToolMessage` 쌍·진행 중 HITL 턴을 무손실 유지합니다.
4. **전 서비스 100% JSON 구조화 로깅 · Prometheus 8종 지표 · 비침투 Langfuse v5 어댑터**: `structlog.stdlib.ProcessorFormatter` 어댑터와 `mcp_server/core/logging.py`(`McpJsonFormatter`)가 전 5개 앱 서비스 부팅 첫 줄부터 민감 키·DSN 마스킹된 JSON 로그를 출력합니다. `api`는 REST·SSE·TTFT 3종 Histogram(`GET /metrics`, 총 8종 지표)을 제공하고, `app/ops/api/infra/observability.py`(~166줄)는 `app/ops/api/chat/sse.py` 진입점 1곳에서만 `obs.trace_span(...)`으로 호출되는 비침투 Langfuse v5 어댑터로 동작합니다(비즈니스 코드 내 `observed_span` `0건`).
5. **명확한 격리 경계 & 예측 가능한 종료(`73s < 90s`)**: 5개 서비스(`api`, `outbox-relay`, `retrieval-service`, `rag-worker`, `mcp-server`) 런타임 import 격리(`tests/unit/test_import_isolation.py`), `RedisThreadLock` Lua CAS(`LOCK_TTL_MS=120000`, `release_lock_bounded`), `DrainingUvicornServer`(`/ready` 503 전환 + `73s < 90s` Graceful Shutdown), `Infinity` 장애 시 `RAG_SERVICE_UNAVAILABLE` Fail-Closed 및 `/ready 200` 유지를 강제합니다.

---

## 의도적 단순화 & Non-Goals / Trade-offs (ADR)

단순한 기능 나열보다 아키텍처 핵심 경계(`retrieval-service` 분리, 3-Role DB 최소권한, Outbox + RabbitMQ HoL 우회, Bounded ReAct + HITL)를 선명하게 드러내기 위해 다음 3가지 복잡도를 의도적으로 제거했습니다.

1. **Intent Router & 2-Tier 모델 제거 → 단일 Native Tool Calling (`ops-chat`)**:
   - *근거*: `intent_router`/`simple_answer`와 `ops-fast`/`ops-main` 이원화는 동일 모델 체인(`gemini-3.5-flash-lite`) 상에서 추가 라우팅 LLM 홉만 유발하고 오분류·이중 설정 복잡도를 키웠습니다. 단일 `ops-chat`(`reasoning_effort: low`, `drop_params: true`) + `ModelRouter.get_chat_model()`로 단순화해 불필요한 홉과 설정 분기를 제거했습니다.
2. **장기 프로필 메모리 & LLM 누적 요약 제거 → `HumanMessage` 경계 슬라이딩 윈도우**:
   - *근거*: 백그라운드 프로필 추출(`AsyncPostgresStore`)과 LLM 요약(`summarize_and_prune`)은 사내 규정 수치·금액 왜곡 위험과 추가 요약 LLM 지연·비용을 동반했습니다. 체크포인터(`AsyncPostgresSaver`)와 감사 로그(`ops.chat_audit_logs`)에 대화 원문은 그대로 보존하면서 추론/폴백 시점에만 `trim_conversation_window(..., max_turns=8)`로 최근 8턴을 결정적으로 슬라이싱해 도구 호출 쌍과 HITL 활성 턴을 무손실로 유지합니다.
3. **비침투 관측성 어댑터 & 여유 TTL Lua CAS 락 (`api-2`·하트비트 제거)**:
   - *근거*: 비즈니스 노드·클라이언트 전반에 퍼져 있던 수동 `observed_span`을 제거하고 `sse.py` 진입점 1곳의 `obs.trace_span()`으로 한정해 Langfuse 결합도를 0건으로 낮췄습니다. 또한 분산 락 하트비트/자가 펜싱과 `api-2` 복제 구성을 제거하는 대신, 최대 SSE 드레인 수명(60s)보다 2배 긴 `LOCK_TTL_MS=120000`(120s) Lua CAS(`SET NX PX` + owner 검증 `DEL`)와 완료·연결 끊김 시 즉시 해제를 채택했습니다. 반면 `retrieval-service` 분리(`kiwipiepy`·ML 격리)와 3-Role DB 최소권한 경계는 그대로 유지했습니다.

---

## Code Reading Tour

핵심 운영 불변식과 계층 분리를 코드로 빠르게 확인하려면 아래 순서로 읽어보는 것을 권장합니다.

| 순서 | 영역 | 핵심 진입 파일 | 확인할 설계 포인트 |
| :---: | :--- | :--- | :--- |
| **1** | **공유 계약 & 격리** | [`app/shared/contracts/enums.py`](app/shared/contracts/enums.py) · [`app/shared/contracts/retrieval.py`](app/shared/contracts/retrieval.py) · [`app/knowledge/common/ml_client.py`](app/knowledge/common/ml_client.py) | 서비스 간 `StrEnum`·정본 DTO 단일화, `_LiteLLMHttpTransport` 합성, 임베딩/리랭크 Fail-Closed 검증 |
| **2** | **런타임 DI & 드레인** | [`app/ops/api/core/runtime.py`](app/ops/api/core/runtime.py) · [`app/ops/api/core/dependencies.py`](app/ops/api/core/dependencies.py) · [`app/ops/api/server.py`](app/ops/api/server.py) | 영속 `OpsRuntime` (`app.state.runtime`), 조기 `SIGTERM` 보존, `73s < 90s` Graceful Shutdown |
| **3** | **채팅 서비스 & SSE** | [`app/ops/api/chat/service.py`](app/ops/api/chat/service.py) · [`app/ops/api/chat/sse_protocol.py`](app/ops/api/chat/sse_protocol.py) · [`app/ops/api/chat/sse.py`](app/ops/api/chat/sse.py) | `ChatService` 단명 DB 세션·IDOR 선검증, `LockReleasingStreamingResponse` 단일 락 해제, `obs.trace_span()` 단일 진입점·15s keepalive |
| **4** | **5노드 LangGraph 에이전트** | [`app/ops/api/chat/agent/graph.py`](app/ops/api/chat/agent/graph.py) · [`app/ops/api/chat/agent/nodes/reasoning.py`](app/ops/api/chat/agent/nodes/reasoning.py) · [`app/ops/api/chat/agent/nodes/tool_execution.py`](app/ops/api/chat/agent/nodes/tool_execution.py) | 5노드 ReAct, `trim_conversation_window` 경계 안전 8턴 슬라이딩, Bounded ReAct(`max_iterations=3`), 1건 pop HITL(`interrupt()`) |
| **5** | **분산 락 & 관측성** | [`app/ops/api/infra/locks.py`](app/ops/api/infra/locks.py) · [`app/ops/api/infra/observability.py`](app/ops/api/infra/observability.py) · [`app/ops/api/infra/retrieval_client.py`](app/ops/api/infra/retrieval_client.py) | `RedisThreadLock` EVALSHA Lua CAS(`120s` TTL), 비침투 Langfuse v5 어댑터(`LiteLLMAwareCallbackHandler`), 순수 RAG HTTP 클라이언트 |
| **6** | **Outbox & Hybrid RAG** | [`app/ops/worker/service.py`](app/ops/worker/service.py) · [`app/ops/worker/repository.py`](app/ops/worker/repository.py) · [`app/knowledge/worker/service.py`](app/knowledge/worker/service.py) · [`app/knowledge/worker/repository.py`](app/knowledge/worker/repository.py) · [`app/knowledge/api/search/service.py`](app/knowledge/api/search/service.py) · [`app/knowledge/api/search/repository.py`](app/knowledge/api/search/repository.py) | `SKIP LOCKED` 2단계 클레임·영속성 분리, `(source_version, op_rank)` 단조 Atomic Swap, 3채널 RRF SQL + Rerank + Abstention |
| **7** | **독립 MCP & 마이그레이션** | [`mcp_server/server.py`](mcp_server/server.py) · [`mcp_server/core/logging.py`](mcp_server/core/logging.py) · [`migrations/runner.py`](migrations/runner.py) | `app/shared/` 비의존 MCP 서버·VIEW 3종 Core 쿼리, Alembic + `AsyncPostgresSaver` + 3-Role 권한 원자 부트스트랩 |

---

## 패키지 구조 요약

```text
ai-agent-ops-flow/
├── Makefile / LICENSE / .github/workflows/ci.yml
├── app/
│   ├── shared/        # 다중 도메인(ops + knowledge) 공용 계층 전용: contracts/{content,enums,events,retrieval}, runtime/{config,heartbeat,logging,version},
│   │                  # http/{errors,middleware}, db/{pool,sqlalchemy}, broker/{protocol,rabbitmq}
│   ├── ops/           # Bounded Context (`ops` 스키마) 3분할 — common/{config,models},
│   │                  # api/(Vertical Slice 3계층 router->service->repository): main, server, core/{auth,dependencies,errors,metrics,outbox,runtime},
│   │                  #   infra/{llm,locks,mcp_client,observability,retrieval_client}, system/{router,schemas},
│   │                  #   posts/{models,schemas,repository,service,router}, policies/{models,schemas,repository,service,router}, employees/models,
│   │                  #   rag/{router,schemas,repository,service}, chat/{models,schemas,repository,dependencies,guards,service,sse_protocol,sse,router,agent/},
│   │                  # worker/(outbox-relay): main, service(OutboxRelay), repository
│   ├── knowledge/     # Bounded Context (`knowledge` 스키마) 3분할 — common/{config,ml_client,tokenizer},
│   │                  # api/(retrieval-service, Vertical Slice 3계층 router->service->repository): main, core/{auth,dependencies,errors,runtime},
│   │                  #   system/{router,schemas}, search/{router,service,repository}, sync/{router,service,repository},
│   │                  # worker/(rag-worker): main, service(KnowledgeIndexer), repository, models, chunker
│   └── static/        # 번들러 없는 정적 콘솔 (채팅/게시글/규정/동기화 4개 뷰, index.html, css/, js/ — innerHTML 0건)
├── docker/            # postgres/, rabbitmq/, litellm/litellm_config.yaml
├── mcp_server/        # 완전 독립 Docker 이미지 (server.py[/health·/ready], core/{config,database,logging,runtime,views}, tools/{external,rdb,registry})
├── migrations/        # Alembic env/versions + runner.py 단일 부트스트랩 진입점
├── scripts/           # 11파일 1,767줄: _common, prepare_infinity_onnx, seed_data, eval_benchmark, eval/{__init__,config,metrics,retrieval,report,runner}
└── tests/             # helpers.py, unit/(14개 모듈, 149 passed, 0 warnings), integration/(helpers.py + 8개 모듈, 30 default + 2 special), frontend/(3개 *.test.mjs, 15 passed)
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
make test-unit         # uv run pytest tests/unit (149 passed, 0 warnings)
make test-frontend     # node --test tests/frontend/*.test.mjs (15 passed)
POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 make test-int  # 기본 통합 테스트 (30 passed; live_llm/infra_chaos 제외)
```

*   API 테스트 콘솔 / Swagger UI: `http://localhost:8000` / `http://localhost:8000/docs`
*   헬스 · 메트릭: `http://localhost:8000/ready`, `http://localhost:8000/metrics`, `http://localhost:8001/ready`, `http://localhost:8002/ready`
*   Hybrid RAG 정량 검색 평가 CLI: `uv run python scripts/eval_benchmark.py` (`Hit@5`, `MRR`, `Negative Abstention`, `Hybrid vs Vector vs BM25`)

---

## 설계 문서 및 ADR 안내

*   **[CONTRIBUTING.md](CONTRIBUTING.md)** — 5분 온보딩, 5서비스 Import 격리, 새 기능 슬라이스 체크리스트, 3계층 SRP·로깅·PR 머지 게이트 정본 ([`AGENTS.md`](AGENTS.md) 동기화)
*   **[docs/architecture.md](docs/architecture.md)** — v4.1 아키텍처 명세 정본 (패키지 경계, 4+2 DB 매트릭스, 90s 종료 예산, 보안 위협 모델)
*   **[아키텍처 의사결정 기록 (ADR-1~5)](docs/architecture.md#32-v41-아키텍처-의사결정-기록-4계층-5필드-adr)** — 데이터 접근·Alembic, `structlog`·관측, 기술적 예외 2경계, 기각된 외부 라이브러리 5종, **의도적 단순화 / Non-Goals (ADR-5)** 기록
*   **[docs/designs/v4_1_standard_stack.md](docs/designs/v4_1_standard_stack.md)** — v4.1 표준 스택 정렬·Alembic·`structlog`·SDK 결합 축소 설계 기록
*   **[docs/designs/v4_architecture.md](docs/designs/v4_architecture.md)** — v3.0 → v4.0 델타 설계 기록 (보존본)
*   **[docs/implementation-plan.md](docs/implementation-plan.md)** — 파일 경계, DDL, API/브로커/도구 계약, 검증 게이트 실측 기록

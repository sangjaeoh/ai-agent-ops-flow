# `ai-agent-ops-flow` v4.1 Detailed Implementation Plan & Verification Summary

| 항목 | 값 |
| :--- | :--- |
| **Package Release** | `v0.1.0` (`pyproject.toml`, `mcp_server/pyproject.toml`, `app/shared/runtime/version.py`) |
| **Architecture Generation** | `v4.1` (3단계 뺄셈 단순화 정렬 완료) |
| **Status** | `Implemented` |
| **Last Updated** | `2026-12-22` |
| **Architecture Spec** | [architecture.md](architecture.md) |
| **Design Records** | [v4_1_standard_stack.md](designs/v4_1_standard_stack.md) (v4.1) · [v4_architecture.md](designs/v4_architecture.md) (v4.0 보존) |

본 문서는 [architecture.md](architecture.md), [v4_1_standard_stack.md](designs/v4_1_standard_stack.md) 및 [v4_architecture.md](designs/v4_architecture.md)를 실제 코드베이스 기준으로 동기화한 **파일·패키지 경계, 의존성·환경변수, DB 스키마/Role/PgBouncer 계약, 브로커·ML·LangGraph·API·관측성 계약, 로드맵·Test Plan 및 검증 실측 결과** 정본입니다.

---

## 1. Target Scope & Package Boundary

4개 앱 서비스(`api`, `outbox-relay`, `rag-worker`, `retrieval-service`)는 루트 [Dockerfile](../Dockerfile)을 공유하고 패키지 경계 및 import 격리를 유지합니다. `mcp-server`는 `app/shared/`·`pgvector`·`langgraph`에 전혀 의존하지 않는 완전 독립 이미지(`mcp_server/Dockerfile`)로 빌드됩니다.

```text
ai-agent-ops-flow/
├── README.md                                     # 포트폴리오 진입 문서(토폴로지, 핵심 결정, 의도적 단순화 ADR, Code Reading Tour, 빠른 실행)
├── Makefile                                      # 표준 검증/운영 단축 명령(setup, prepare-onnx, up, down, seed, lint, format-check, lock-check, typecheck, test-unit, test-frontend, test-int, check)
├── LICENSE                                       # MIT License
├── .github/workflows/ci.yml                      # CI 파이프라인(uv sync 루트/mcp_server, lock-check, ruff check/format-check, mypy app mcp_server migrations scripts, pytest tests/unit, node --test)
├── alembic.ini                                   # Alembic 설정(script_location = migrations)
├── Dockerfile                                    # 4개 app/ 서비스 공통 이미지 (python:3.12.10-slim-bookworm, 비루트 appuser 10001, uv, COPY alembic.ini, PID 1 Direct Exec)
├── docker-compose.yml                            # 10개 상주 서비스 + 원샷 migration (ops-chat 단일 별칭, LOCK_TTL_MS=120000, api-2 제거)
├── pyproject.toml / uv.lock                      # 루트 의존성 v0.1.0(uv.lock 139 packages, SemVer 상한 핀, ruff C901<=15/보안 린트, pytest filterwarnings, mypy scripts/tests override)
├── .env.example / .gitignore / .dockerignore     # 환경변수 정본 및 ./.cache/infinity_onnx 제외 규칙
├── docs/
│   ├── architecture.md                           # v4.1 고수준 아키텍처, T5-06 포트폴리오 공개/Ingress 경계 및 4계층 5필드 ADR(ADR-1~5) 정본
│   ├── implementation-plan.md                    # 구현 계획·계약·실측 결과 정본 (본 문서)
│   └── designs/
│       ├── v4_1_standard_stack.md                # v4.1 표준 스택 정렬 설계 기록
│       └── v4_architecture.md                    # v3.0 -> v4.0 승인 설계 기록 정본 (보존본)
├── docker/
│   ├── postgres/
│   │   ├── Dockerfile                            # 멀티스테이지: pgvector/pgvector:0.8.0-pg17 + pg_bigm v1.2-20240606
│   │   ├── postgresql.conf                       # shared_preload_libraries = 'pg_bigm', max_connections = 100
│   │   └── 01-init-roles.sh                      # ops/knowledge/extensions 3스키마, 3 Role 카탈로그 기본값, public 회수
│   ├── litellm/
│   │   └── litellm_config.yaml                   # Config-Only + Redis DB1, 단일 ops-chat/ops-chat-fallback(drop_params: true), ML num_retries=0
│   └── rabbitmq/rabbitmq.conf                    # vm_memory_high_watermark.absolute = 256MiB
├── migrations/
│   ├── env.py                                    # 동기 NullPool Alembic 환경(OpsBase 5모델 슬라이스 명시 등록, SET LOCAL lock_timeout='5s', include_name/object 2중 필터)
│   ├── script.py.mako                            # Alembic 리비전 템플릿
│   ├── versions/0001_v4_0_baseline.py            # ops.*(5테이블+VIEW 3종) & knowledge.*(2테이블+Partial Index 3종) 베이스라인 (무수정 보존)
│   └── runner.py                                 # 단일 부트스트랩 진입점(지연 alembic import + 레거시 stamp + AsyncPostgresSaver setup + Role REVOKE/GRANT)
├── app/
│   ├── shared/                                   # 다중 도메인(ops + knowledge) 공용 전용 (모든 __init__.py 0바이트 유지 -> 교차 로드 차단)
│   │   ├── contracts/                            # 순수 서비스 간 계약 (stdlib + pydantic 전용)
│   │   │   ├── content.py                        # normalize_content, compute_content_hash, format_board_post_content
│   │   │   ├── enums.py                          # 서비스 간 공유 StrEnum 7종(SourceType, OpType, OutboxStatus, SyncStatus 등)
│   │   │   ├── events.py                         # KnowledgeSyncEvent, 200KiB UTF-8 단일 검증기(serialize_event_checked)
│   │   │   └── retrieval.py                      # retrieval-service <-> api 정본 Pydantic DTO 6종(SearchRequest/Response 등)
│   │   ├── runtime/                              # 전 서비스 공용 경량 런타임 기반 (fastapi/sqlalchemy/pgvector 비의존)
│   │   │   ├── config.py                         # BaseServiceSettings, KST, Fail-Closed DSN/URL/시크릿 검증
│   │   │   ├── heartbeat.py                      # 워커·릴레이 파일 기반 헬스체크 하트비트 유틸리티
│   │   │   ├── logging.py                        # structlog ProcessorFormatter(민감 키·DSN/비밀번호전용 Redis 마스킹, Uvicorn JSON 통합, X-Trace-Id 훅)
│   │   │   └── version.py                        # 패키지 릴리스 버전 정본(APP_VERSION = "0.1.0", APP_VERSION_SHORT = "v0.1")
│   │   ├── http/                                 # HTTP/ASGI 서비스 전용 (api, retrieval-service 전용; ops.worker/knowledge.worker 미임포트)
│   │   │   ├── errors.py                         # 공통 ApiError, 상태코드 매핑, 구조화 422 포매터, 전역 500 JSON 안전망
│   │   │   └── middleware.py                     # 순수 ASGI TraceIdMiddleware(W3C 32-hex 정규화 + on_request_complete 훅) & SecurityHeadersMiddleware
│   │   ├── db/                                   # DB 접근 기반 (db/__init__.py 빈 파일 엄수: sqlalchemy <-> psycopg_pool 격리)
│   │   │   ├── pool.py                           # 순수 psycopg_pool 예외(langgraph_pool, knowledge_pool, 테스트 전용 ops_pool)
│   │   │   └── sqlalchemy.py                     # 공유 SQLAlchemy 2.0 AsyncEngine 팩토리(prepare_threshold=None, query_cache_size=200)
│   │   └── broker/{protocol,rabbitmq}.py         # EventPublisher/EventConsumer Protocol + aio-pika 지연 import 5-큐 어댑터(0.5s nack 백오프)
│   ├── ops/                                      # Bounded Context (`ops` 스키마): common / api / worker 3분할 (api <-> worker 상호 import 금지)
│   │   ├── common/                               # ops/api & ops/worker 공용 (fastapi/langgraph/aio_pika 비의존)
│   │   │   ├── config.py                         # BaseOpsSettings, OpsSettings(종료 예산 73s<=85s), RelaySettings
│   │   │   └── models.py                         # 순수 SQLAlchemy OpsBase & DomainOutbox(ops/worker의 ops/api 비의존 보장)
│   │   ├── api/                                  # FastAPI api 서비스 (Vertical Slice + core + infra, 슬라이스 간 교차 import 0건, 3계층 router->service->repository)
│   │   │   ├── main.py                           # 순수 Composition Root(라우터 조합, SecurityHeaders/TraceId 미들웨어, STATIC_DIR parents[2], /static, /)
│   │   │   ├── server.py                         # PID 1 DrainingUvicornServer(선행 configure_logging, 지연 create_app, log_config=None, lame_duck=5, graceful=60)
│   │   │   ├── core/                             # 앱 공통 플랫폼·DI·보안·예외·메트릭·아웃박스
│   │   │   │   ├── auth.py                       # X-User-Id(길이<=64·제어문자 차단), X-Admin-Key(공백 정규화), APP_ENV=production fail-closed 검증
│   │   │   │   ├── dependencies.py               # FastAPI Depends OpsRuntimeDep, 3-Tier 세션 수명주기, require_not_draining
│   │   │   │   ├── errors.py                     # RepositoryNotFoundError, OptimisticLockConflictError, DB_POOL_TIMEOUT_ERRORS(503), 전역 핸들러
│   │   │   │   ├── metrics.py                    # prometheus-client MetricsRegistry(8종 지표: Gauge 1 + Counter 4 + REST/SSE/TTFT Histogram 3)
│   │   │   │   ├── outbox.py                     # DomainOutbox 트랜잭션 적재(200KiB 사전 검사) 헬퍼
│   │   │   │   └── runtime.py                    # 영속 OpsRuntime 컨테이너(app.state.runtime 단일 바인딩, 조기 SIGTERM, 73s<90s 종료)
│   │   │   ├── infra/                            # 외부 시스템 / AI 인프라 어댑터
│   │   │   │   ├── llm.py                        # LiteLLMChatOpenAI(max_retries=0, **kwargs, httpx.Limits) & ModelRouter(chat_model, get_chat_model)
│   │   │   │   ├── locks.py                      # ThreadLock Protocol, RedisThreadLock(EVALSHA Lua CAS, TTL 120s), release_lock_bounded
│   │   │   │   ├── mcp_client.py                 # MultiServerMCPClient(Streamable HTTP, transport 오류 인터셉터)
│   │   │   │   ├── observability.py              # ~166줄 비침투 Langfuse v5 어댑터(ObservabilityManager.trace_span, LiteLLMAwareCallbackHandler, model_copy)
│   │   │   │   └── retrieval_client.py           # retrieval-service:8002 순수 HTTP 클라이언트(Bearer, X-Trace-Id)
│   │   │   ├── system/{router,schemas}.py        # GET /health, GET /ready, GET /metrics 및 HealthResponse/ReadyResponse
│   │   │   ├── posts/{models,schemas,repository,service,router}.py    # 사내 게시판 CRUD 슬라이스(BoardPost, router->service->repository, /api/v1/posts)
│   │   │   ├── policies/{models,schemas,repository,service,router}.py # 사내 규정 CRUD 슬라이스(PolicyDoc, router->service->repository, /api/v1/policies)
│   │   │   ├── employees/models.py               # 임직원 ORM 모델(Employee(OpsBase), Alembic 메타데이터 소유)
│   │   │   ├── rag/{router,schemas,repository,service}.py # RAG 동기화 상태 BFF 슬라이스(Outbox 집계 repository + fail-open 조합 service, /api/v1/rag/sync-status)
│   │   │   └── chat/                             # AI 에이전트 채팅 슬라이스(/api/v1/chat/*)
│   │   │       ├── {models,schemas,repository,dependencies,router}.py # ChatAuditLog, 채팅/SSE 스키마, 순수 감사 로그 저장소(ORM 반환), ChatServiceDep, 라우터
│   │   │       ├── {guards,service,sse_protocol,sse}.py             # IDOR/draining 가드 + ChatService(트랜잭션·DTO 변환) + LockReleasingStreamingResponse + trace_span 진입점
│   │   │       └── agent/                        # 5노드 Bounded ReAct LangGraph 엔진
│   │   │           ├── {state,prompts,tools,graph}.py               # 5노드 AgentNode(StrEnum), PROMPT_VERSIONS, build_ops_graph
│   │   │           └── nodes/{streaming,tool_execution,reasoning}.py # trim_conversation_window(8턴), tool_calls 억제, 병렬 Read, HITL 1건 pop
│   │   └── worker/{main,service,repository}.py   # outbox-relay 데몬(main 진입점, service OutboxRelay 폴링·백오프·하트비트·발행, repository 순수 SKIP LOCKED/Confirm/Retry·DLQ 쿼리)
│   ├── knowledge/                                # Bounded Context (`knowledge` 스키마): common / api / worker 3분할 (api <-> worker 상호 import 금지)
│   │   ├── common/                               # worker & api 공용 (sqlalchemy 비의존)
│   │   │   ├── config.py                         # BaseKnowledgeSettings, KnowledgeWorkerSettings, RetrievalSettings(타임아웃/임계값 외부화)
│   │   │   ├── ml_client.py                      # EmbeddingsProtocol/RerankerProtocol(langchain_core 비의존), _LiteLLMHttpTransport 합성, LiteLLMEmbeddings/Reranker
│   │   │   └── tokenizer.py                      # Kiwi(model_type="cong", num_workers=1), to_tsquery, escape_like_pattern, 제N조의N 정렬
│   │   ├── api/                                  # retrieval-service:8002 (ops/api와 1:1 대칭 Vertical Slice 3계층, 순수 psycopg_pool 예외)
│   │   │   ├── main.py                           # 순수 Composition Root + Uvicorn 진입점(python -m app.knowledge.api.main, log_config=None)
│   │   │   ├── core/{auth,dependencies,errors,runtime}.py # Bearer 인증, RetrievalRuntimeDep/KnowledgePoolDep, ML/PoolTimeout 핸들러, RetrievalRuntime
│   │   │   ├── system/{router,schemas}.py        # GET /health, GET /ready 및 RetrievalHealthResponse/RetrievalReadyResponse
│   │   │   ├── search/{router,service,repository}.py # POST /v1/search(router -> service 검색 알고리즘/정책/PostgresHybridRetriever -> repository 3채널 RRF SQL)
│   │   │   └── sync/{router,service,repository}.py   # GET /v1/sync-status(router -> service 집계/오류코드 정규화 -> repository 상태/이력 SQL)
│   │   └── worker/{main,service,repository,models,chunker}.py # rag-worker 전용(main 진입점, service KnowledgeIndexer 오케스트레이션, repository 32행 배치 UPSERT/LWW/advisory lock SQL, KnowledgeBase 2테이블, chunker)
│   └── static/                                   # 번들러 없는 정적 콘솔 (innerHTML 0건, 시스템 폰트 + 인라인 SVG 파비콘)
│       ├── index.html                            # 순수 마크업 + SVG 스프라이트 + <dialog> 상세/확인 모달 (채팅/게시글/규정/동기화 4개 뷰)
│       ├── css/{tokens,layout,chat,crud,sync}.css # 모노크롬 토큰, WCAG AA 대비(#52525b), 100dvh 모바일 컴포저 상시 노출
│       └── js/                                   # 네이티브 ES Module (<script type="module">)
│           ├── {main,config,state,api,dom,markdown,sse}.js # 순수 DOM Markdown 렌더러, AbortController, 200KiB JSON 봉투 추정
│           ├── views/{chat,posts,policies,sync}.js # 채팅(1줄 진행 상태·접이식 출처·HITL), 게시글/규정 CRUD, 가벼운 RAG 동기화 뷰(/ready + Outbox + Worker)
│           └── components/{confirm-dialog,detail-dialog}.js # 삭제 확인 & 상세 Markdown 뷰어
├── mcp_server/                                   # 완전 독립 Docker 이미지 (app/shared/ 비의존)
│   ├── Dockerfile / pyproject.toml / uv.lock     # python:3.12.10-slim-bookworm, appuser(10001), mcp_server v0.1.0(uv.lock 71 packages)
│   ├── server.py                                 # FastMCP 진입점(create_mcp_server, main, /health·/ready 시스템 라우트 등록, show_banner=False, log_config=None)
│   ├── core/                                     # 독립 MCP 공통 기반
│   │   ├── config.py                             # McpServerSettings, validate_mcp_settings
│   │   ├── database.py                           # 독립 SQLAlchemy 2.0 AsyncEngine(2+2, prepare_threshold=None)
│   │   ├── logging.py                            # 독립 JSON 구조화 로깅(McpJsonFormatter, 민감 키·비밀번호전용 Redis DSN 마스킹)
│   │   ├── runtime.py                            # McpRuntime, build_mcp_lifespan, 32-hex X-Trace-Id 검증
│   │   └── views.py                              # 읽기 전용 VIEW 3종 Core Table(MetaData(schema="ops"))
│   ├── data/kr_holidays_2025_2027.json           # Nager.Date 장애 폴백 공휴일 데이터
│   └── tools/{external,rdb,registry}.py          # VIEW 3종 Core select + 공휴일 + allowlist Webhook + 순수 FastMCP 도구 등록
├── data/
│   ├── seed/{employees,posts,policies}.json, policy_{expense,leave,security}.md
│   └── eval_golden_set.json                      # 5-버킷 20문항(버킷당 4문항) 평가 골든셋
├── scripts/                                      # 11파일 1,767줄 (일회성 스크립트·라우팅/압축/충실도 평가 제거)
│   ├── _common.py                                # 공통 .env 로드 및 Docker 서비스 호스트 -> localhost URL/DSN 변환 헬퍼
│   ├── prepare_infinity_onnx.py                  # 일회성 호스트 INT8 ONNX 준비 CLI(--extra ml-prep)
│   ├── seed_data.py                              # ops.* + ops.domain_outbox 멱등 적재 + --wait BFF 동기화 폴링
│   ├── eval_benchmark.py                         # Hybrid RAG 정량 검색 벤치마크 CLI 진입점(scripts/eval/* 재노출)
│   └── eval/{__init__,config,metrics,retrieval,report,runner}.py # Hybrid RAG 3모드(Hit@5, MRR, Negative Abstention) 전용 평가 모듈
└── tests/
    ├── conftest.py                               # .env 미설정 키 로드, RABBITMQ_HOST_PORT/MGMT_HOST_PORT 지원, 4종 DB DSN, 10테이블 TRUNCATE
    ├── helpers.py                                # 공용 테스트 더블(parse_sse_events, MockAsyncRedisForLua, ScriptedChatModel, FakeRetrievalClient)
    ├── frontend/                                 # Node 내장 node --test 단위 테스트 (3개 모듈, 15건)
    │   ├── config.test.mjs                       # estimateEventEnvelopeBytes 200KiB JSON 봉투 크기 검증
    │   ├── markdown.test.mjs                     # 순수 DOM Markdown 파서·XSS(javascript:/data: 차단, zero innerHTML) 검증
    │   └── sse.test.mjs                          # SSE 프레임·줄 분할 버퍼링·단순화 status/done 페이로드 검증
    ├── unit/                                     # Python 단위 테스트 (14개 모듈, 149건, 0 warnings)
    │   ├── test_import_isolation.py              # 5서비스 런타임 격리 + ops/api·knowledge/api 슬라이스 교차 import 0건 + 전 서비스 계층 SRP 경계 AST + 0바이트 __init__ + Alembic 등록 검증 + tests.conftest
    │   ├── test_config_fail_closed.py            # 운영 fail-closed(DSN/시크릿/무인증 Redis/서비스 URL/Compose .env 정합) + 정적 자산 XSS/8종 메트릭 스캔
    │   ├── test_litellm_sdk_guards.py            # LiteLLMAwareCallbackHandler, ChatOpenAI SDK signature 가드, ops-chat yaml 예산, httpx 훅
    │   ├── test_observability.py                 # 비침투 ObservabilityManager(키 미설정 no-op, trace_span 속성 전파/모델명 귀속, fail-open 예외 격리, shutdown)
    │   ├── test_logging_and_metrics.py           # structlog JSON·비밀번호전용 Redis DSN 마스킹·McpJsonFormatter/DB 엔진 parity·8종 지표
    │   ├── test_tokenizer_chunker.py             # Kiwi cong, 제N조의N, to_tsquery, bigm 이스케이프, 200KiB 검증
    │   ├── test_rrf_and_abstention.py            # 3채널 RRF, Sigmoid 컷오프, LiteLLMReranker/_extract_indexed_items Fail-Closed
    │   ├── test_agent_guardrails.py              # 5노드 Bounded ReAct(max_iterations=3), trim_conversation_window 경계 불변식, RAG_SERVICE_UNAVAILABLE, ToolExecutionContext 격리
    │   ├── test_hitl_write_approval.py           # asyncio.gather 병렬 Read + 1건 pop HITL + SHA-256 approval_id + 거절 시 0회 실행
    │   ├── test_distributed_locks.py             # InMemory/RedisThreadLock Lua CAS(120s TTL), 409/503, release_lock_bounded
    │   ├── test_sse_streaming.py                 # SSE 필터링/tool_calls 중간발화 억제/keepalive, ASGI 2.4 disconnect, ChatService 취소 시 락 해제
    │   ├── test_graceful_shutdown.py             # DrainingUvicornServer, run_bounded_obs_shutdown, OpsRuntime 조기 SIGTERM/부분 기동 롤백
    │   ├── test_auth_and_events.py               # X-User-Id 길이/제어문자·X-Admin-Key 공백 정규화·프로덕션 fail-closed 인증·200KiB 경계
    │   └── test_eval_benchmark.py                # 골든셋 시드 정합성, seed_key 정규화, Hit@5/MRR/Negative Abstention/MultiDocAll@5, RAG 게이트 검증
    └── integration/                              # 통합 테스트 (8개 모듈 + helpers.py, 총 32건: 기본 30 + infra_chaos 1 + live_llm 1)
        ├── helpers.py                            # 통합 테스트 공용 설정/폴링/큐 소비 헬퍼
        ├── test_alembic_and_orm.py               # 빈 DB 멱등, 레거시 v4.0 stamp, alembic check, lock_timeout 5s, pg_prepared_statements==0
        ├── test_db_roles_and_views.py            # ops/knowledge/mcp_readonly 42501(ops.alembic_version 포함), prepare_threshold=None
        ├── test_ops_crud_and_outbox.py           # CRUD->Outbox->Worker->Retrieval E2E, 413/401/403/503, BFF 부분 실패, seed wait
        ├── test_relay_and_rag_worker.py          # delete HoL 우회, 단조 버전/tombstone, OutboxRelay 리스/복구, Quorum DLX, per-chunk hash
        ├── test_hybrid_retrieval_api.py          # 시드 18건, 3종 Partial Index EXPLAIN ANALYZE, 3채널 Hybrid Search 시나리오 2
        ├── test_mcp_and_hitl.py                  # FastMCP 401/무인증 /ready/VIEW/공휴일/Webhook allowlist/HITL/IDOR
        ├── test_distributed_locks_and_shutdown.py # RedisThreadLock Lua CAS 409/해제, DrainingUvicornServer /ready 503 드레인
        └── test_litellm_and_fail_closed.py       # @pytest.mark.live_llm(ops-chat) & @pytest.mark.infra_chaos Infinity Fail-Closed
```

---

## 2. 확정 이미지, 의존성, 컨테이너 자원 예산 및 환경변수 계약

### 2.1 고정 이미지 및 의존성 매니페스트

- **고정 인프라 이미지**:
  - `postgres`: 멀티스테이지 빌드(`pgvector/pgvector:0.8.0-pg17` + `pg_bigm v1.2-20240606`, `mem_limit: 512m`)
  - `redis`: `redis:7.4-alpine` (`--appendonly no --save "" --maxmemory 64mb --maxmemory-policy noeviction`, `mem_limit: 128m`)
  - `rabbitmq`: `rabbitmq:3.13-management-alpine` (`vm_memory_high_watermark.absolute = 256MiB`, `mem_limit: 512m`)
  - `litellm`: `ghcr.io/berriai/litellm:v1.113.5` (`--num_workers 1`, `mem_limit: 1g`, `/health/liveliness`·`/health/readiness`)
  - `infinity`: `michaelf34/infinity:0.0.80` (`--engine optimum --device cpu`, `./.cache/infinity_onnx:/models:ro`, `HF_HUB_OFFLINE=1`, `mem_limit: 4g`)
- **Python 의존성 (패키지 릴리스 버전 `v0.1.0` in `pyproject.toml` / `mcp_server/pyproject.toml` · 아키텍처 세대 `v4.1`, 전 항목 SemVer 상한 핀)**:
  - **루트 기본 의존성 (`uv.lock` 139 packages)**: `fastapi>=0.115,<1`, `uvicorn[standard]>=0.34,<1`, `pydantic-settings>=2.7,<3`, `psycopg[binary,pool]>=3.3.4,<4`, `pgvector>=0.5.1,<0.6`, `langgraph>=1.3.3,<2`, `langgraph-checkpoint-postgres>=3.2.1,<4`, `langchain-openai>=1.8.10,<2`, `langchain-mcp-adapters>=0.3.2,<0.4`, `langfuse>=5.3.0,<6`, `redis[hiredis]>=8.0,<9`, `prometheus-client>=0.21,<1`, `kiwipiepy>=0.26.0,<0.27`, `httpx>=0.29.0,<0.30`, `aio-pika>=10.0,<11`, `sqlalchemy[asyncio]>=2.0.36,<3`, `alembic>=1.14,<2`, `structlog>=25.1,<26` (로컬 ML 3종 및 `langchain-google-genai` 미사용).
  - **선택 그룹 `ml-prep`**: `optimum[onnxruntime]>=1.24`, `onnx>=1.17`, `huggingface-hub>=0.28`, `transformers>=4.49`, `torch>=2.0` (`scripts/prepare_infinity_onnx.py` 전용).
  - **개발 그룹 `dev`**: `pytest>=8.3`, `pytest-asyncio>=0.25`, `ruff>=0.11`, `mypy>=1.15,<2`.
  - **`mcp_server/pyproject.toml` (`mcp_server/uv.lock` 71 packages)**: `fastmcp>=4.2.9,<5`, `psycopg[binary]>=3.3.4,<4`, `httpx>=0.29.0,<0.30`, `pydantic-settings>=2.7,<3`, `sqlalchemy[asyncio]>=2.0.36,<3` (`app/shared/`·`pgvector`·`langgraph`·`alembic` 비의존).
- **로컬 메모리 가드 및 종료 유예**: `api` `512m` (`stop_grace_period: 90s`), `outbox-relay` `256m` (`stop_grace_period: 15s`), `rag-worker` `768m` (`stop_grace_period: 40s`, Kiwi `cong` 실측 `~575MiB`, `depends_on: infinity: service_healthy`), `retrieval-service` `768m` (`stop_grace_period: 20s`, Kiwi `cong`, `depends_on: infinity: service_healthy`), `mcp-server` `256m` (`stop_grace_period: 15s`, `timeout_graceful_shutdown=10`), 전 Python 컨테이너 `MALLOC_ARENA_MAX=2`.

### 2.2 주요 환경변수 계약 (`.env.example` & `docker-compose.yml`)

| 영역 | 주요 키 | 기본값 (Compose / `.env.example`) | 비고 |
| :--- | :--- | :--- | :--- |
| **공통 / 포트** | `APP_ENV`, `LOG_LEVEL`, `LOG_FORMAT`, `POSTGRES_HOST_PORT`, `REDIS_HOST_PORT`, `LITELLM_HOST_PORT`, `API_HOST_PORT`, `RETRIEVAL_HOST_PORT` | `local`, `INFO`, `json`, `5432`, `6379`, `4000`, `8000`, `8002` | `APP_ENV=production` 시 `LOG_FORMAT=json` 강제; 포트 충돌 시 `5433`, `4001` |
| **PostgreSQL 4종 DSN** | `MIGRATION_DB_DSN`, `OPS_DB_DSN`, `KNOWLEDGE_DB_DSN`, `MCP_READONLY_DB_DSN` (+ `*_TEST_DB_DSN`) | `postgres` / `ops_api_rw` / `knowledge_rw` / `mcp_readonly` | `migrations/runner.py`만 `MIGRATION_DB_DSN` 직접 연결 |
| **Redis / RabbitMQ** | `REDIS_LOCK_URL`, `REDIS_TEST_URL`, `RABBITMQ_URL`, `RABBITMQ_TEST_URL` | `db 0` / `db 2`, `ops_flow` / `ops_flow_test` | LiteLLM 라우터는 Redis `db 1` 사용; `APP_ENV=production` 시 무인증 평문 `redis://` 차단 |
| **LiteLLM & Gemini** | `GEMINI_API_KEY`, `LITELLM_CONFIG_FILE`, `LITELLM_LLM_BASE_URL`, `LITELLM_ML_BASE_URL`, `LITELLM_MASTER_KEY`, `LLM_CHAT_ALIAS`, `EMBED_ALIAS`, `RERANK_ALIAS` | `litellm_config.yaml`, `http://litellm:4000/v1`, `http://litellm:4000`, `ops-chat`/`ops-embed`/`ops-rerank` | `OPENAI_API_KEY` 미사용(단일 채팅 체인 `ops-chat`: `gemini-3.5-flash-lite` → `ops-chat-fallback`: `gemini-3.1-flash-lite`, `drop_params: true`) |
| **Knowledge / RAG** | `EMBED_MAX_CONCURRENCY`, `EMBED_BATCH_SIZE`, `MAX_CHUNK_CHARS`, `CHUNK_OVERLAP`, `VECTOR_SCORE_THRESHOLD`, `RRF_K`, `CHANNEL_LIMIT`, `RERANK_TOP_K`, `RERANK_SCORE_THRESHOLD`, `RETRIEVAL_SERVICE_URL`, `INTERNAL_API_TOKEN`, `ALLOW_EVAL_SEARCH_MODE` | `1`, `16`, `500`, `80`, `0.35`, `60`, `20`, `12`, `0.35`, `http://retrieval-service:8002`, `dev-internal-token`, **Compose `false` / `.env.example` `true`** | `docker-compose.yml`은 Fail-Closed 안전을 위해 `${ALLOW_EVAL_SEARCH_MODE:-false}` 기본값 사용; `.env.example`은 로컬 평가 스크립트 편의상 `true`; `APP_ENV=production` 시 `true` 차단 |
| **Ops / MCP / Langfuse** | `MAX_ITERATIONS`, `CHAT_HISTORY_WINDOW_TURNS`, `LOCK_TTL_MS`, `SSE_KEEPALIVE_INTERVAL_SEC`, `LAME_DUCK_TIMEOUT_SEC`, `SSE_DRAIN_TIMEOUT_SEC`, `MCP_ENABLED`, `MCP_SERVER_URL`, `MCP_API_TOKEN`, `WEBHOOK_CHANNELS_JSON`, `LOCAL_HOLIDAYS_PATH`, `ADMIN_API_KEY`, `DEFAULT_USER_ID`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | `3`, `8`, `120000`, `15.0`, `5`, `55`, 코드 `false` / Compose `true`, `http://mcp-server:8001/mcp`, `dev-mcp-secret`, `""`, `EMP-001`, `""` | `MCP_ENABLED`는 오프라인 단위 테스트 격리를 위해 코드 기본 `false`·Compose/`.env.example` 기본 `true`; 종료 예산 `5 + 55 + 13 = 73s <= 85s`; Langfuse 키 공백 시 No-Op fail-open |

---

## 3. DB 스키마, Role 격리, PgBouncer 및 브로커 계약

### 3.1 `docker/postgres/01-init-roles.sh` & Alembic (`migrations/versions/0001_v4_0_baseline.py`)

- 양 DB(`ops_flow`, `ops_flow_test`)에 `ops`, `knowledge`, `extensions` 3개 스키마를 생성하고 `vector`/`pg_bigm` 확장을 `extensions`에 설치하며 `public` 권한을 회수합니다.
- 모든 풀/엔진은 스타트업 `options`를 제거하고 `prepare_threshold=None`으로 고정하며, 세션 설정은 Role 카탈로그 `ALTER ROLE`에 고정합니다(`ops_api_rw`: `search_path=ops`, `15s/30s`; `knowledge_rw`: `search_path=knowledge, extensions`, `15s/30s`; `mcp_readonly`: `search_path=ops`, `10s/30s`).
- `migrations/runner.py`가 유일한 부트스트랩 진입점으로, `pg_advisory_lock` 하에 레거시 v4.0 DB 자동 `stamp` → 동기 `NullPool` Alembic `upgrade("head")` (`@event("begin")` `SET LOCAL lock_timeout='5s'`) → `AsyncPostgresSaver.setup()` → 3-Role `GRANT` 및 `ops.alembic_version`(존재 시 `ops.schema_migrations`) `REVOKE ALL`(`SQLSTATE 42501`)을 조율합니다(`0001_v4_0_baseline.py` 무수정 보존, `migrations/env.py`는 `OpsBase` 5개 슬라이스 모델 명시 등록).
- **`ops.*` 테이블 (5종) 및 활성 VIEW (3종)**:
  - `ops.employees`, `ops.board_posts`(`seed_key UNIQUE`, `version`, `is_deleted`), `ops.policy_docs`(`uq_policy_docs_active`), `ops.domain_outbox`(`event_id UNIQUE`, `source_key`, `source_record_id`, `source_version`, `op_type`, `routing_key`, `trace_id`, `payload_json`, `content_hash`, `status IN ('PENDING','PUBLISHING','PUBLISHED','DEAD_LETTER')`, `lock_token`, `locked_at`, `next_retry_at`, `published_at`), `ops.chat_audit_logs`(`UNIQUE (thread_id, turn_id, role)` — `route`는 nullable `None` 기록).
  - `ops.v_active_board_posts`, `ops.v_active_policies`, `ops.v_employee_ops_profile` (`mcp_readonly` `SELECT` 전용).
  - LangGraph Checkpointer 테이블(`ops.checkpoints`, `ops.checkpoint_blobs`, `ops.checkpoint_writes`)은 `migrations/runner.py`가 `AsyncPostgresSaver.setup()`으로 생성 후 `ops_api_rw` 권한을 재부여합니다(`AsyncPostgresStore.setup()`은 제거).
- **`knowledge.*` 테이블 (2종)**:
  - `knowledge.source_sync_state`: `PRIMARY KEY (source_type, source_key)`, `last_source_version >= 0`(최초 실패 시 센티넬 `0`, `SYNCED` 커밋 시에만 전진), `last_op_rank IN (0, 1)`, `last_content_hash`, `last_event_id`, `last_status IN ('SYNCED','FAILED','DEAD_LETTER')`, `last_error_code`, `retry_count`, `updated_at`.
  - `knowledge.rag_chunks`: `source_key`, `source_record_id`, `source_version`, `chunk_index`, `tsv_content GENERATED ALWAYS`, `embedding extensions.vector(1024)`, Partial Index 3종(`WHERE is_active = TRUE`: HNSW `vector_cosine_ops`, GIN `tsv_content`, GIN `LOWER(content) extensions.gin_bigm_ops`).

### 3.2 RabbitMQ 5-큐 토폴로지 및 `outbox-relay` / `rag-worker` 계약

| 리소스 | 타입 · 핵심 인자 | 바인딩 / DLX |
| :--- | :--- | :--- |
| `ops.knowledge.events` | `topic`, durable | 발행 대상 익스체인지 |
| `rag.index.dlq` | `quorum`, durable **(최우선 선언)** | 최종 격리 DLQ |
| `rag.index.upsert` | `quorum`, `x-delivery-limit: 5`, DLX `""` → `rag.index.dlq`, `x-dead-letter-strategy: "at-least-once"`, `x-overflow: "reject-publish"` | `ops.knowledge.upsert` (`prefetch=1`) |
| `rag.index.upsert.retry` | `quorum`, `x-message-ttl: 30000`, DLX `""` → `rag.index.upsert`, `at-least-once` + `reject-publish` | 재시도 `1..4` 대기 |
| `rag.index.delete` | `quorum`, `x-delivery-limit: 5`, DLX `""` → `rag.index.dlq`, `at-least-once` + `reject-publish` | `ops.knowledge.delete` (`prefetch=8`, HoL 우회) |
| `rag.index.delete.retry` | `quorum`, `x-message-ttl: 10000`, DLX `""` → `rag.index.delete`, `at-least-once` + `reject-publish` | 삭제 재시도 `1..4` 대기 |

- `outbox-relay`: 짧은 트랜잭션 `FOR UPDATE SKIP LOCKED` 클레임(60s 만료 회수, `retry_count + 1 >= max_retries` → `DEAD_LETTER`) → Publisher Confirm → `status='PUBLISHED', published_at=NOW(), payload_json=NULL`.
- `rag-worker`: `upsert`/`delete` 독립 `RabbitMQEventConsumer` 커넥션·채널 2개 순차 기동(Quorum 큐 선언 경합 방지 및 TCP 백프레셔 격리), CPU 청킹·Kiwi `cong` 토크나이징은 전용 `ThreadPoolExecutor(max_workers=1)` 오프로드, `EMBED_MAX_CONCURRENCY=1`·`EMBED_BATCH_SIZE=16` 마이크로 배치, `pg_advisory_xact_lock` + `source_sync_state FOR UPDATE` 하에서 `(source_version, op_rank)` 단조 비교 후 Atomic Swap(`rag_chunks.content_hash` = 청크별 해시, `source_sync_state.last_content_hash` = 문서 해시) 또는 tombstone 비활성화(`last_content_hash = NULL`).

---

## 4. API · SSE · 도구 · 비침투 관측성 계약

### 4.1 REST, 내부 서비스, 메트릭 및 오류 계약

| 서비스 / 엔드포인트 | 인증 / 상태 코드 | 핵심 계약 |
| :--- | :--- | :--- |
| `api` `GET/POST/PUT/DELETE /api/v1/posts`, `GET/POST/DELETE /api/v1/policies` | 쓰기 `X-Admin-Key` / `200`, `201`, `204`, `401`, `404`, `409`, `413` | `ops` 트랜잭션 내 원본 + `ops.domain_outbox` 원자 적재; UTF-8 `> 200KiB` 시 `413 (payload_too_large)` |
| `api` `GET /api/v1/rag/sync-status` | 공개 / `200` | `ops.domain_outbox` 집계 + `retrieval-service` `GET /v1/sync-status` 병합(`knowledge_status: "ok"\|"unavailable"`) |
| `api` `POST /api/v1/chat/stream` · `/resume` | `X-User-Id` / `200 (SSE)`, `403`, `404`, `409`, `503` | IDOR 소유권 선검증 → `RedisThreadLock` Lua CAS(`120s` TTL, `409 thread_locked`, 장애 시 `503 lock_backend_unavailable`), 드레인 시 `503 server_draining`; SSE `status`(`{thread_id, node}`), `done`(`{thread_id, trace_id, stop_reason, iterations, latency_ms}`) |
| `api` `GET /api/v1/chat/history/{thread_id}` | `X-User-Id` 소유권 / `200`, `403`, `404` | `ops.chat_audit_logs` 전체 원문 반환(`route: str \| None = None` 하위 호환 유지) |
| `api` `GET /health` · `GET /ready` · `GET /metrics` | 공개(`/metrics` 실서비스 Ingress 차단) / `200`, `503` | `/health` 순수 liveness; `/ready` `ops` DB + `not draining`(Redis·Infinity 제외); `/metrics` `prometheus-client` 8종 지표(Gauge 1 + Counter 4 + REST/SSE/TTFT Histogram 3) |
| `retrieval-service` `POST /v1/search` · `GET /v1/sync-status` | `INTERNAL_API_TOKEN` Bearer / `200`, `401`, `403`, `503` | `ALLOW_EVAL_SEARCH_MODE=false` 시 `vector`/`lexical` `403`, ML 장애 시 `503 (ml_service_unavailable)`, `asyncio.timeout(14.5)` + `statement_timeout='3s'` |
| `mcp-server` `/mcp` · `GET /health` · `GET /ready` | `MCP_API_TOKEN` Bearer(`/health`, `/ready` 제외) / `200`, `401`, `503` | `stateless_http=True`, SQLAlchemy Core VIEW 도구 3종 + 공휴일(`Nager.Date` 3s + 로컬 JSON 폴백) + allowlist Webhook(`follow_redirects=False`, `X-Idempotency-Key`) |
| 전역 HTTP 오류 / SSE `event: error` | 표준화 스키마 | HTTP: `{"code": str, "detail": str}` / SSE: `{"code", "message", "retryable": bool, "partial": bool}` |

### 4.2 비침투 Langfuse v5 어댑터 & 실제 모델명 귀속 계약

- **단일 `trace_id` 트리**: `TraceIdMiddleware`와 `ChatService` (`app/ops/api/chat/service.py`)가 W3C 32-hex `trace_id`를 생성·전파해 `X-Trace-Id` 응답 헤더(비-32-hex 요청 헤더도 채팅 경로에서 W3C 32-hex로 일관 정규화), `done.trace_id`, `ops.chat_audit_logs.trace_id`, `ObservabilityManager.trace_span(trace_id=...)` 루트 Span을 1:1 연결합니다.
- **비침투 진입점 1곳 어댑터 (`app/ops/api/infra/observability.py`, ~166줄)**:
  - 비즈니스 노드(`reasoning.py`, `tool_execution.py`)와 외부 클라이언트(`retrieval_client.py`, `mcp_client.py`) 내 수동 `observed_span`은 `0건`입니다.
  - 오직 `app/ops/api/chat/sse.py`의 `_produce_graph_stream()` 진입점 1곳에서만 `with self._obs.trace_span(...) as cb:`로 루트 Span(`chat_stream`/`chat_resume`)을 열고 `propagate_attributes(user_id, session_id, metadata, trace_name)`를 적용한 뒤, `LiteLLMAwareCallbackHandler`를 LangGraph 실행 `callbacks`에 전달합니다.
  - **Fail-Open 불변식**: Langfuse 키 미설정 시 클라이언트를 생성하지 않으며(`enabled=False`), `ExitStack` 진입·핸들러 생성·종료 모두 개별 `try/except` fail-open 처리하고 `TracerProvider(shutdown_on_exit=False)` + 종료 시 `3s` `daemon=True` 스레드 격리(`run_bounded_obs_shutdown`)로 블랙홀 장애 시에도 정상 종료합니다.
- **실제 모델명 귀속**: `LiteLLMChatOpenAI`가 `_agenerate`/`_astream` 호출별 `response_metadata["litellm_model_name"]`에 `x-litellm-model-name` 헤더를 각인하고, `LiteLLMAwareCallbackHandler.on_llm_end()`가 `response.model_copy(deep=True)` 복사본의 `llm_output["model_name"]` 및 마지막 generation `response_metadata["model_name"]`에 정규화 모델명을 주입합니다(교차 `ContextVar` 미사용).

---

## 5. 시드 데이터, 5-버킷 골든셋 및 Hybrid RAG 정량 벤치마크 계약

- **시드 불변식 (`data/seed/`, `scripts/seed_data.py --wait`)**: 직원 10명(`EMP-001` 포함), 규정 3종(`POL-LEAVE`, `POL-EXPENSE`, `POL-SECURITY`), 게시글 15건(`seed_key` 멱등, `seed_dec_dinner` 포함) 총 18건 적재 후 BFF `GET /api/v1/rag/sync-status` 폴링으로 `outbox_pending == 0`, `outbox_publishing == 0`, `knowledge_status == "ok"`, `worker_counts.synced >= 18` 완료 확인.
- **5-버킷 20문항 골든셋 (`data/eval_golden_set.json`)**: `exact_clause_code`(4), `korean_2gram_typo`(4), `pure_semantic`(4), `multi_doc_cross`(4, 시나리오 ② 포함), `negative_unanswerable`(4, `expected_doc_keys: []`).
- **Hybrid RAG 정량 검색 벤치마크 CLI (`scripts/eval_benchmark.py`, `scripts/eval/*`)**:
  - `retrieval-service` `POST /v1/search`를 `vector`, `lexical`, `hybrid_rerank` 3모드로 호출해 `normalize_doc_key()`로 `post:{id}` ↔ `metadata["seed_key"]`를 일관 정규화하고, `Hit@5`, `MRR`, `Negative Abstention (>= 80%)`, `MultiDocAll@5` 및 `hybrid_rerank >= vector` 게이트를 검증합니다.
  - CLI 옵션: `--golden-set`, `--top-k`, `--retrieval-url`, `--output-json`, `--json`.

---

## 6. 구현 로드맵 및 Test Plan

| Phase | 구현 범위 | 상태 |
| :--- | :--- | :---: |
| **Phase 1~3** | PG 17 3스키마·3 Role 격리, `Infinity` INT8 ONNX 분리, RabbitMQ 5-큐(`rag.index.delete` HoL 우회), `mcp-server/` 독립 이미지, `AsyncPostgresSaver`, Bounded ReAct + HITL, 90s 드레인 | 완료 |
| **v4.1 표준 스택 정렬** | 4+2 SQLAlchemy 2.0 Async 전환(`api`, `outbox-relay`, `rag-worker`, `mcp-server`), Alembic + 레거시 `stamp` + `ops.alembic_version` `42501`, `structlog` 100% JSON 로깅, Prometheus Histogram 3종, SSE 15s keepalive, `EVALSHA`, `retrieval-service` `14.5s`/`3s` 타임아웃 정합 | 완료 |
| **3단계 뺄셈 단순화** | ① `intent_router`/`simple_answer`/`ops-fast`/`ops-main` 제거 → 5노드 단일 ReAct + `ops-chat`, ② 장기 프로필 메모리(`AsyncPostgresStore`, `/api/v1/memory`, `memory-drawer.js`) & LLM 요약 제거 → `trim_conversation_window(8턴)` 경계 안전 슬라이딩, ③ 비침투 `obs.trace_span()` 단일 진입점 어댑터 + `RedisThreadLock` Lua CAS(`120s` TTL, 하트비트/`api-2` 제거) + 프론트엔드 핵심 4뷰 정리 + `scripts/`·`tests/`·문서 다이어트 | 완료 |

### 테스트 마커 및 격리 실행 절차 (`tests/conftest.py`)

- 함수 간 격리: `MIGRATION_TEST_DB_DSN` 10개 테이블 `TRUNCATE ... RESTART IDENTITY CASCADE` + `REDIS_TEST_URL (db 2)` `FLUSHDB` + `RABBITMQ_TEST_URL (ops_flow_test)` 5개 큐 `purge()`.
- 실행 명령:
  - 정적 분석·포맷·단위·프론트엔드: `make check` (`uv run ruff check .` + `uv run ruff format --check .` + `uv run mypy app mcp_server migrations scripts` + `uv run pytest tests/unit` + `node --test tests/frontend/*.test.mjs`)
  - 락파일 정합성: `make lock-check` (`uv lock --check && uv lock --directory mcp_server --check`)
  - 기본 통합 회귀 (`make test-int`): `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest tests/integration -m "not live_llm and not infra_chaos"`
  - 인프라 장애 Fail-Closed: `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m infra_chaos -v`
  - 실제 LiteLLM + Gemini 스모크 (`ops-chat`): `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m live_llm -v`

---

## 7. 정량 검증 및 종합 실측 결과

### 7.1 현행 검증 게이트 실측 (3단계 뺄셈 리팩토링 완료 기준)

| 검증 게이트 | 실행 명령 | 실측 결과 | 판정 |
| :--- | :--- | :--- | :---: |
| **Ruff Lint** | `uv run ruff check .` | 오류 **0건** (`C901 <= 15` & 보안 린트 포함) | **PASS** |
| **Ruff Format** | `uv run ruff format --check .` | 오류 **0건** | **PASS** |
| **Mypy Type Check** | `uv run mypy app mcp_server migrations scripts` | 오류 **0건** | **PASS** |
| **Python Unit Tests** | `uv run pytest tests/unit` | **`149 passed`** (`0 warnings`, 14개 모듈, 5개 서비스 import 격리 + 양 도메인 슬라이스 격리 AST + 전수 계층 SRP 경계 AST + 0바이트 `__init__.py`·구 경로 부재 + Alembic 등록 검증 포함) | **PASS** |
| **Frontend Static Tests** | `node --test tests/frontend/*.test.mjs` | **`15 passed`** (3개 모듈, `innerHTML` 0건 검증 포함) | **PASS** |
| **Integration Tests** | `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest tests/integration -m "not live_llm and not infra_chaos"` | **`30 passed`** (`infra_chaos 1` + `live_llm 1` 포함 총 32건) | **PASS** |
| **정적 무결성 가드** | `app/static/` XSS 스캔, `0001_v4_0_baseline.py` / `.env` diff | `innerHTML`/`outerHTML`/`insertAdjacentHTML`/`document.write` **0건**, 보호 파일 무수정 | **PASS** |

### 7.2 Hybrid RAG 3모드 기준선 & 컨테이너 자원 실측 (v4.1 기준 기록)

> *(실측 환경: Apple Silicon macOS `Darwin/arm64`, 10컨테이너 Docker Compose 스택, `POSTGRES_HOST_PORT=5433`, `LITELLM_HOST_PORT=4001`, 2026-12-22)*

#### 1) `scripts/eval_benchmark.py` Hybrid RAG 검색 3모드 비교 (`data/eval_golden_set.json`, 20문항 × 5버킷) — **PASS**

| 모드 | Hit@5 (양성 16) | MRR (양성 16) | Negative Abstention (부정 4) | MultiDocAll@5 (교차 4) | 평균 지연 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `vector` | `1.0000` | `0.9688` (`exact_clause_code` `0.875`) | `0.0%` (0/4) | `1.0000` | `66.4` |
| `lexical` | `1.0000` | `0.9688` (`pure_semantic` `0.875`) | `0.0%` (0/4) | `1.0000` | `10.6` |
| **`hybrid_rerank`** | **`1.0000`** | **`1.0000`** | **`100.0%` (4/4)** | **`1.0000`** | `1410.7` |

#### 2) 10컨테이너 자원 예산 · 시드 동기화 · JSON 로그 기준선 (v4.1 Gate 4 실측)

- 10컨테이너 RAM 합계 **`4.8458 GiB`** (`< 6.5 GiB`): `infinity` 피크 `2.345 GiB` (`< 4.0 GiB`), 워밍 기동 `7.653s` (`< 60s`), `RERANK_TOP_K=12` p95 `1.4209s` (`< 2.0s`), `rag-worker` `598.7 MiB / 768m` (427청크 피크 `618.50 MiB`), `retrieval-service` `598.0 MiB / 768m`, `api` `159.8 MiB / 512m`, `mcp-server` `108.4 MiB / 256m`, `outbox-relay` `60.96 MiB / 256m`.
- `scripts/seed_data.py --wait --api-url http://localhost:8000 --timeout 60`: **PASS** (`18/18 SYNCED`, `outbox_pending=0`, `dead_letter=0`).
- 5개 앱 서비스(+`migration`) stdout JSON 로그: 전 라인 100% 유효 JSON (`api 70/70`, `retrieval-service 69/69`, `outbox-relay 10/10`, `rag-worker 39/39`, `mcp-server 91/91`, `migration 31/31`), 시크릿·`.env` 노출 **0건**.

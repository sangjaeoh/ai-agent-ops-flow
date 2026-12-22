# `ai-agent-ops-flow` v4.1 Detailed Implementation Plan & Phase 1~5 Roadmap

| 항목 | 값 |
| :--- | :--- |
| **Package Release** | `v0.1.0` (`pyproject.toml`, `mcp_server/pyproject.toml`, `app/shared/version.py`) |
| **Architecture Generation** | `v4.1` |
| **Status** | `Implemented` |
| **Last Updated** | `2026-12-22` |
| **Architecture Spec** | [architecture.md](architecture.md) |
| **Design Records** | [v4_1_standard_stack.md](designs/v4_1_standard_stack.md) (v4.1) · [v4_architecture.md](designs/v4_architecture.md) (v4.0 보존) |

본 문서는 [architecture.md](architecture.md), [v4_1_standard_stack.md](designs/v4_1_standard_stack.md) 및 [v4_architecture.md](designs/v4_architecture.md)를 실제 코드베이스 기준으로 동기화한 **파일·패키지 경계, 의존성·환경변수, DB 스키마/Role/PgBouncer 계약, 브로커·ML·LangGraph·API·관측성 계약, Phase 1~5 + v4.1 로드맵, Test Plan 및 정량 검증 실측 결과** 정본입니다.

---

## 1. Target Scope & Package Boundary

4개 앱 서비스(`api`, `outbox-relay`, `rag-worker`, `retrieval-service`)는 루트 [Dockerfile](../Dockerfile)을 공유하고 패키지 경계 및 import 격리를 유지합니다. `mcp-server`는 `app/shared/`·`pgvector`·`langgraph`에 전혀 의존하지 않는 완전 독립 이미지(`mcp_server/Dockerfile`)로 빌드됩니다.

```text
ai-agent-ops-flow/
├── README.md                                     # 포트폴리오 진입 문서(토폴로지, 핵심 결정, Code Reading Tour, 빠른 실행, ADR 링크)
├── Makefile                                      # 표준 검증/운영 단축 명령(setup, prepare-onnx, up, down, seed, lint, format-check, lock-check, typecheck, test-unit, test-frontend, test-int, check)
├── LICENSE                                       # MIT License
├── .github/workflows/ci.yml                      # CI 파이프라인(uv sync 루트/mcp_server, lock-check, ruff check/format-check, mypy app mcp_server migrations scripts, pytest tests/unit, node --test)
├── alembic.ini                                   # Alembic 설정(script_location = migrations)
├── Dockerfile                                    # 4개 app/ 서비스 공통 이미지 (python:3.12.10-slim-bookworm, 비루트 appuser 10001, uv, COPY alembic.ini, PID 1 Direct Exec)
├── docker-compose.yml                            # 10개 상주 서비스 + 원샷 migration + multi-replica api-2 프로필
├── pyproject.toml / uv.lock                      # 루트 의존성 v0.1.0(uv.lock 139 packages, SemVer 상한 핀, ruff C901<=15/보안 린트, pytest filterwarnings, mypy scripts/tests override)
├── .env.example / .gitignore / .dockerignore     # 환경변수 정본 및 ./.cache/infinity_onnx 제외 규칙
├── docs/
│   ├── architecture.md                           # v4.1 고수준 아키텍처, T5-06 포트폴리오 공개/Ingress 경계 및 4계층 5필드 ADR 정본
│   ├── implementation-plan.md                    # v4.1 구현 계획·계약·실측 결과 정본 (본 문서)
│   └── designs/
│       ├── v4_1_standard_stack.md                # v4.1 표준 스택 정렬 설계·구현 정본
│       └── v4_architecture.md                    # v3.0 -> v4.0 승인 설계 기록 정본 (보존본)
├── docker/
│   ├── postgres/
│   │   ├── Dockerfile                            # 멀티스테이지: pgvector/pgvector:0.8.0-pg17 + pg_bigm v1.2-20240606
│   │   ├── postgresql.conf                       # shared_preload_libraries = 'pg_bigm', max_connections = 100
│   │   └── 01-init-roles.sh                      # ops/knowledge/extensions 3스키마, 3 Role 카탈로그 기본값, public 회수
│   ├── litellm/
│   │   ├── litellm_config.yaml                   # 운영 기본 Config-Only + Redis DB1, Gemini 단독 체인, ML num_retries=0
│   │   └── litellm_config.test.yaml              # 개발/테스트용(ops-fast-fallback-test 포함; Compose 기본 LITELLM_CONFIG_FILE)
│   └── rabbitmq/rabbitmq.conf                    # vm_memory_high_watermark.absolute = 256MiB
├── migrations/
│   ├── env.py                                    # 동기 NullPool Alembic 환경(SET LOCAL lock_timeout='5s', include_name/object 2중 필터)
│   ├── script.py.mako                            # Alembic 리비전 템플릿
│   ├── versions/0001_v4_0_baseline.py            # ops.*(5테이블+VIEW 3종) & knowledge.*(2테이블+Partial Index 3종) 베이스라인
│   └── runner.py                                 # 단일 부트스트랩 진입점(지연 alembic import + 레거시 stamp + Saver/Store setup + Role REVOKE/GRANT)
├── app/
│   ├── shared/                                   # 4개 app/ 서비스 공통 (sqlalchemy/금지 모듈 6종 top-level import 금지)
│   │   ├── version.py                            # 패키지 릴리스 버전 정본(APP_VERSION = "0.1.0", APP_VERSION_SHORT = "v0.1")
│   │   ├── heartbeat.py                          # 워커·릴레이 파일 기반 헬스체크 하트비트 유틸리티
│   │   ├── config.py                             # BaseServiceSettings (app_env, log_level, log_format, service_name)
│   │   ├── enums.py                              # 서비스 간 공유 StrEnum 7종(SourceType, OpType, OutboxStatus, SyncStatus 등)
│   │   ├── retrieval_contracts.py                # retrieval-service <-> api 정본 Pydantic DTO 6종(SearchRequest/Response 등)
│   │   ├── outbox_model.py                       # 순수 SQLAlchemy OpsBase & DomainOutbox(outbox-relay의 app.ops 비의존 보장)
│   │   ├── logging.py                            # structlog ProcessorFormatter(민감 키·DSN/비밀번호전용 Redis 마스킹, Uvicorn JSON 통합, X-Trace-Id 훅)
│   │   ├── errors.py                             # 공통 ApiError, 상태코드 매핑, 구조화 422 포매터, 전역 500 JSON 안전망
│   │   ├── middleware.py                         # 순수 ASGI TraceIdMiddleware(W3C 32-hex 정규화 + on_request_complete 훅) & SecurityHeadersMiddleware
│   │   ├── database.py                           # 순수 psycopg_pool 예외(langgraph_pool, knowledge_pool, 테스트 전용 ops_pool)
│   │   ├── sqlalchemy.py                         # 공유 SQLAlchemy 2.0 AsyncEngine 팩토리(prepare_threshold=None, query_cache_size=200)
│   │   ├── content.py                            # normalize_content, compute_content_hash, format_board_post_content
│   │   ├── events.py                             # KnowledgeSyncEvent, 200KiB UTF-8 단일 검증기(serialize_event_checked)
│   │   ├── ml_client.py                          # EmbeddingsProtocol/RerankerProtocol(langchain_core 비의존), _LiteLLMHttpTransport 합성, LiteLLMEmbeddings/Reranker
│   │   └── broker/{protocol,rabbitmq}.py         # EventPublisher/EventConsumer Protocol + aio-pika 지연 import 5-큐 어댑터(0.5s nack 백오프)
│   ├── ops/                                      # api 주 패키지 (6종+alembic+pgvector 미로드)
│   │   ├── config.py                             # OpsSettings(클라이언트 타임아웃, compression 임계값, lock/sse/shutdown 예산 포함)
│   │   ├── runtime.py                            # 영속 OpsRuntime 컨테이너(app.state.runtime 단일 바인딩, 조기 SIGTERM, 83s 종료)
│   │   ├── dependencies.py                       # FastAPI Depends OpsRuntimeDep, ChatServiceDep, 3-Tier 세션 수명주기
│   │   ├── errors.py                             # DB_POOL_TIMEOUT_ERRORS 이중 매핑(503 db_pool_exhausted), 404/409 전역 핸들러
│   │   ├── server.py                             # PID 1 DrainingUvicornServer(선행 configure_logging, 지연 create_app, log_config=None, lame_duck=5, graceful=60)
│   │   ├── main.py                               # 사이드이펙트 없는 FastAPI 앱 팩토리, SecurityHeaders/TraceId 미들웨어, /static 정적 마운트
│   │   ├── auth.py                               # X-User-Id(길이<=64·제어문자 차단), X-Admin-Key(공백 정규화), APP_ENV=production fail-closed 검증
│   │   ├── locks.py                              # ThreadLock Protocol, RedisThreadLock(EVALSHA + 자가 펜싱), release_lock_bounded
│   │   ├── llm.py                                # LiteLLMChatOpenAI(max_retries=0, **kwargs, httpx.Limits) & ModelRouter
│   │   ├── observability.py                      # ObservabilityManager(shutdown_on_exit=False), ObservationScope + observed_span, model_copy
│   │   ├── metrics.py                            # prometheus-client MetricsRegistry(기존 6종 + REST/SSE/TTFT Histogram 3종)
│   │   ├── retrieval_client.py                   # retrieval-service:8002 HTTP 클라이언트(Bearer, X-Trace-Id, 단일 hybrid_rag_search Span)
│   │   ├── mcp_client.py                         # MultiServerMCPClient(Streamable HTTP, 오류 인터셉터, observed_span)
│   │   ├── domain/
│   │   │   ├── {models,schemas,repository}.py    # OpsBase 5테이블(outbox_model 재노출) + Pydantic 스키마 + 호환 파사드 repository.py
│   │   │   └── repositories/{__init__,outbox,posts,policies,audit}.py # 도메인별 AsyncSession 저장소 분할(목록 상한 DEFAULT_LIST_LIMIT=500 문서화)
│   │   ├── chat/{__init__,guards,service,sse_protocol,sse}.py # IDOR/draining 가드 + ChatService + compute_recursion_limit + LockReleasingStreamingResponse + SSE 러너
│   │   ├── agent/
│   │   │   ├── {state,prompts,tools,memory,graph}.py          # AgentNode(StrEnum), PROMPT_VERSIONS, </untrusted_*> 이스케이프, simple 조건부 압축 포함 StateGraph
│   │   │   └── nodes/{__init__,streaming,compression,tool_execution,reasoning}.py # tool_calls 중간발화 억제, asyncio.gather 병렬 Read, HITL Write 1건 pop
│   │   └── api/v1/{chat,posts,policies,rag,memory,metrics}.py # 얇은 HTTP 라우터 계층(memory: 본인 /api/v1/memory + /{user_id} 비파괴 확장)
│   ├── relay/{config,worker,main}.py             # outbox-relay 데몬(shared/outbox_model DomainOutbox 사용, SQLAlchemy 1+1, SKIP LOCKED CTE, payload_json=NULL)
│   ├── knowledge/
│   │   ├── config.py                             # KnowledgeWorkerSettings, RetrievalSettings(타임아웃/임계값 외부화)
│   │   ├── models.py                             # KnowledgeBase 2테이블(Vector(1024), Computed tsv_content, metadata_ JSONB)
│   │   ├── chunker.py                            # 마크다운 헤딩/조항(`제N조의N` 포함) 우선 청커(500자/80자)
│   │   ├── tokenizer.py                          # Kiwi(model_type="cong", num_workers=1), to_tsquery, escape_like_pattern, 제N조의N 정렬
│   │   ├── worker/{indexer,main}.py              # rag-worker(SQLAlchemy 2+2, 32행 배치 UPSERT, upsert/delete 독립 채널)
│   │   └── api/{retriever,sync_status,main}.py   # retrieval-service:8002(RetrievalRuntime, EmbeddingsProtocol, psycopg_pool 예외, 14.5s/3s 타임아웃)
│   └── static/                                   # 번들러 없는 정적 콘솔 (innerHTML 0건, 시스템 폰트 + 인라인 SVG 파비콘)
│       ├── index.html                            # 순수 마크업 + SVG 스프라이트 + <dialog> 상세/확인 모달 + 메모리 드로어
│       ├── css/{tokens,layout,chat,crud,sync}.css # 모노크롬 토큰, WCAG AA 대비(#52525b), 100dvh 모바일 컴포저 상시 노출
│       └── js/                                   # 네이티브 ES Module (<script type="module">)
│           ├── {main,config,state,api,dom,markdown,sse,metrics}.js # 순수 DOM Markdown 렌더러, AbortController, >30s +Inf 표기, 200KiB JSON 봉투 추정
│           ├── views/{chat,posts,policies,sync}.js # sync 탭 한정 5초 폴링, 사용자 전환 시 스레드 초기화, 조회 실패 재시도 UI
│           └── components/{memory-drawer,confirm-dialog,detail-dialog}.js # 본인 /api/v1/memory 조회·삭제, 인라인 X-User-Id, 상세 Markdown 뷰어
├── mcp_server/                                   # 완전 독립 Docker 이미지 (app/shared/ 비의존)
│   ├── Dockerfile / pyproject.toml / uv.lock     # python:3.12.10-slim-bookworm, appuser(10001), mcp_server v0.1.0(uv.lock 71 packages)
│   ├── database.py                               # 독립 SQLAlchemy 2.0 AsyncEngine(2+2, prepare_threshold=None)
│   ├── log_config.py                             # 독립 JSON 구조화 로깅(McpJsonFormatter, 민감 키·비밀번호전용 Redis DSN 마스킹)
│   ├── views.py                                  # 읽기 전용 VIEW 3종 Core Table(MetaData(schema="ops"))
│   ├── tool_registry.py                          # FastMCP 도구·/health·/ready 라우트 등록 헬퍼
│   ├── server.py                                 # FastMCP(McpRuntime, 32-hex X-Trace-Id 검증, timeout_graceful_shutdown=10, show_banner=False, log_config=None)
│   ├── data/kr_holidays_2025_2027.json           # Nager.Date 장애 폴백 공휴일 데이터
│   └── tools/{rdb_tools,external_tools}.py       # VIEW 3종 Core select(DEFAULT_LIST_LIMIT=500 문서화) + 공휴일 + allowlist Webhook(follow_redirects=False)
├── data/
│   ├── seed/{employees,posts,policies}.json, policy_{expense,leave,security}.md
│   └── eval_golden_set.json                      # 5-버킷 20문항(버킷당 4문항) 평가 골든셋
├── scripts/
│   ├── _common.py                                # 공통 .env 로드 및 Docker 서비스 호스트 -> localhost URL/DSN 변환 헬퍼
│   ├── prepare_infinity_onnx.py                  # 일회성 호스트 INT8 ONNX 준비 CLI(--extra ml-prep)
│   ├── gate_infinity_resources.py                # 자원·지연·Sigmoid·Top-2 게이트(--mode phase2a | full)
│   ├── smoke_litellm.py                          # LiteLLM + Gemini + x-litellm-model-name + Langfuse 스모크(5/5)
│   ├── seed_data.py                              # ops.* + ops.domain_outbox 멱등 적재 + --wait BFF 동기화 폴링
│   ├── eval_benchmark.py                         # 3대+충실도 정량 벤치마크 얇은 CLI 진입점(scripts/eval/* 재노출)
│   └── eval/{__init__,config,metrics,retrieval,routing,compression,faithfulness,report,runner}.py # 평가 모듈 분할 + citation-grounding 충실도 스모크
└── tests/
    ├── conftest.py                               # .env 미설정 키 로드, RABBITMQ_HOST_PORT/MGMT_HOST_PORT 지원, 4종 DB DSN, 11테이블 TRUNCATE
    ├── helpers.py                                # 공용 테스트 더블(parse_sse_events, MockAsyncRedisForLua, ScriptedChatModel, FakeRetrievalClient)
    ├── frontend/                                 # Node 내장 node --test 단위 테스트 (4개 모듈, 20건)
    │   ├── config.test.mjs                       # estimateEventEnvelopeBytes 200KiB JSON 봉투 크기 검증
    │   ├── markdown.test.mjs                     # 순수 DOM Markdown 파서·XSS(javascript:/data: 차단, zero innerHTML) 검증
    │   ├── metrics.test.mjs                      # Prometheus 파싱 및 +Inf >30s 버킷 포매팅 검증
    │   └── sse.test.mjs                          # SSE 프레임·줄 분할 버퍼링 파서 검증
    ├── unit/                                     # Python 단위 테스트 (15개 모듈, 235건, 0 warnings)
    │   ├── test_import_isolation.py              # 5서비스(api, outbox-relay, retrieval-service, rag-worker, mcp-server) 런타임 격리 + tests.conftest
    │   ├── test_config_fail_closed.py            # 운영 fail-closed(DSN/시크릿/무인증 Redis/서비스 URL/Compose .env 정합) + 정적 자산 XSS/메트릭 스캔
    │   ├── test_litellm_sdk_guards.py            # LiteLLMAwareCallbackHandler, ChatOpenAI SDK signature 가드, httpx 훅
    │   ├── test_langfuse_observe_spans.py        # Langfuse v5 Span 트리, ObservationScope enter-fail, 단일 RAG 에러 스팬
    │   ├── test_logging_and_metrics.py           # structlog JSON·비밀번호전용 Redis DSN 마스킹·McpJsonFormatter/DB 엔진 parity·Histogram 3종
    │   ├── test_tokenizer_chunker.py             # Kiwi cong, 제N조의N, to_tsquery, bigm 이스케이프, 200KiB 검증
    │   ├── test_rrf_and_abstention.py            # 3채널 RRF, Sigmoid 컷오프, LiteLLMReranker/_extract_indexed_items Fail-Closed
    │   ├── test_routing_and_guardrails.py        # 라우팅, max_iterations=3, RAG_SERVICE_UNAVAILABLE, ToolExecutionContext 격리, </untrusted_*> 이스케이프
    │   ├── test_hitl_write_approval.py           # asyncio.gather 병렬 Read + 1건 pop HITL + SHA-256 approval_id + 거절 시 0회 실행
    │   ├── test_compression_and_memory.py        # HumanMessage 경계 RemoveMessage 압축, simple 조건부 압축, 화이트리스트 프로필 추출, 네임스페이스 이스케이프
    │   ├── test_distributed_locks.py             # InMemory/RedisThreadLock Lua CAS, 하트비트, 409/503/lock_lost
    │   ├── test_sse_streaming.py                 # SSE 필터링/tool_calls 중간발화 억제/keepalive, ASGI 2.4 disconnect, ChatService 취소 시 락 해제
    │   ├── test_graceful_shutdown.py             # ObservabilityManager, DrainingUvicornServer, OpsRuntime 조기 SIGTERM/부분 기동 롤백
    │   ├── test_auth_and_events.py               # X-User-Id 길이/제어문자·X-Admin-Key 공백 정규화·본인 메모리/IDOR·프로덕션 fail-closed 인증·200KiB 경계
    │   └── test_eval_benchmark.py                # 골든셋 시드 정합성, seed_key 정규화, Hit@5/MRR/비용/RPM 페이서, citation-grounding 충실도
    └── integration/                              # 통합 테스트 (9개 모듈, 총 44건: 기본 38 + multi_replica 4 + infra_chaos 1 + live_llm 1)
        ├── helpers.py                            # 통합 테스트 공용 설정/폴링/큐 소비 헬퍼
        ├── test_alembic_and_orm.py               # 빈 DB 멱등, 레거시 v4.0 stamp, alembic check, lock_timeout 5s, pg_prepared_statements==0
        ├── test_db_roles_and_views.py            # ops/knowledge/mcp_readonly 42501(ops.alembic_version 포함), prepare_threshold=None
        ├── test_ops_crud_and_outbox.py           # CRUD->Outbox->Worker->Retrieval E2E, 413/401/403/503, BFF 부분 실패, seed wait
        ├── test_relay_and_rag_worker.py          # delete HoL 우회, 단조 버전/tombstone, OutboxRelay 리스/복구, Quorum DLX, per-chunk hash
        ├── test_hybrid_retrieval_api.py          # 시드 18건, 3종 Partial Index EXPLAIN ANALYZE, 3채널 Hybrid Search 시나리오 2
        ├── test_mcp_and_hitl.py                  # FastMCP 401/무인증 /ready/VIEW/공휴일/Webhook allowlist/HITL/IDOR
        ├── test_memory_and_compression.py        # Saver 재기동 복구, Store 무락 aput, HumanMessage 한정, 10턴 압축·감사 로그
        ├── test_distributed_locks_and_shutdown.py # @pytest.mark.multi_replica: 2-레플리카 409/lock_lost/SIGTERM 드레인
        └── test_litellm_and_fail_closed.py       # @pytest.mark.live_llm 폴백 & @pytest.mark.infra_chaos Infinity Fail-Closed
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
| **공통 / 포트** | `APP_ENV`, `LOG_LEVEL`, `LOG_FORMAT`, `POSTGRES_HOST_PORT`, `REDIS_HOST_PORT`, `LITELLM_HOST_PORT`, `API_HOST_PORT` | `local`, `INFO`, `json`, `5432`, `6379`, `4000`, `8000` | `APP_ENV=production` 시 `LOG_FORMAT=json` 강제; 포트 충돌 시 `5433`, `4001` |
| **PostgreSQL 4종 DSN** | `MIGRATION_DB_DSN`, `OPS_DB_DSN`, `KNOWLEDGE_DB_DSN`, `MCP_READONLY_DB_DSN` (+ `*_TEST_DB_DSN`) | `postgres` / `ops_api_rw` / `knowledge_rw` / `mcp_readonly` | `migrations/runner.py`만 `MIGRATION_DB_DSN` 직접 연결 |
| **Redis / RabbitMQ** | `REDIS_LOCK_URL`, `REDIS_TEST_URL`, `RABBITMQ_URL`, `RABBITMQ_TEST_URL` | `db 0` / `db 2`, `ops_flow` / `ops_flow_test` | LiteLLM 라우터는 Redis `db 1` 사용; `APP_ENV=production` 시 무인증 평문 `redis://` 차단 |
| **LiteLLM & Gemini** | `GEMINI_API_KEY`, `LITELLM_CONFIG_FILE`, `LITELLM_LLM_BASE_URL`, `LITELLM_ML_BASE_URL`, `LITELLM_MASTER_KEY`, `LLM_FAST_ALIAS`, `LLM_MAIN_ALIAS`, `EMBED_ALIAS`, `RERANK_ALIAS` | `litellm_config.test.yaml`(테스트 별칭 포함, 운영 `litellm_config.yaml`), `http://litellm:4000/v1`, `http://litellm:4000`, `ops-fast`/`ops-main`/`ops-embed`/`ops-rerank` | `OPENAI_API_KEY` 미사용(Gemini 단독 체인 `gemini-3.5-flash-lite` / `gemini-3.1-flash-lite`) |
| **Knowledge / RAG** | `EMBED_MAX_CONCURRENCY`, `EMBED_BATCH_SIZE`, `MAX_CHUNK_CHARS`, `CHUNK_OVERLAP`, `VECTOR_SCORE_THRESHOLD`, `RRF_K`, `CHANNEL_LIMIT`, `RERANK_TOP_K`, `RERANK_SCORE_THRESHOLD`, `RETRIEVAL_SERVICE_URL`, `INTERNAL_API_TOKEN`, `ALLOW_EVAL_SEARCH_MODE` | `1`, `16`, `500`, `80`, `0.35`, `60`, `20`, `12`, `0.35`, `http://retrieval-service:8002`, `dev-internal-token`, **Compose `false` / `.env.example` `true`** | `docker-compose.yml`은 Fail-Closed 안전을 위해 `${ALLOW_EVAL_SEARCH_MODE:-false}` 기본값 사용; `.env.example`은 로컬 평가 스크립트 편의상 `true`; `APP_ENV=production` 시 `true` 차단 |
| **Ops / MCP / Langfuse** | `MAX_ITERATIONS`, `COMPRESSION_ENABLED`, `SIMPLE_PRUNE_THRESHOLD`, `LOCK_HEARTBEAT_INTERVAL_SEC`, `LOCK_SAFETY_MARGIN_SEC`, `SSE_KEEPALIVE_INTERVAL_SEC`, `LAME_DUCK_TIMEOUT_SEC`, `SSE_DRAIN_TIMEOUT_SEC`, `BG_DRAIN_TIMEOUT_SEC`, `MCP_ENABLED`, `MCP_SERVER_URL`, `MCP_API_TOKEN`, `WEBHOOK_CHANNELS_JSON`, `LOCAL_HOLIDAYS_PATH`, `ADMIN_API_KEY`, `DEFAULT_USER_ID`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | `3`, `true`, `12`, `10.0`, `5.0`, `15.0`, `5`, `55`, `10`, 코드 `false` / Compose `true`, `http://mcp-server:8001/mcp`, `dev-mcp-secret`, `""`, `EMP-001`, `""` | `MCP_ENABLED`는 오프라인 단위 테스트 격리를 위해 코드 기본 `false`·Compose/`.env.example` 기본 `true`; `LOCAL_HOLIDAYS_PATH`로 로컬 공휴일 JSON 오버라이드 가능; Langfuse 키 공백 시 No-Op fail-open |

---

## 3. DB 스키마, Role 격리, PgBouncer 및 브로커 계약

### 3.1 `docker/postgres/01-init-roles.sh` & Alembic (`migrations/versions/0001_v4_0_baseline.py`)

- 양 DB(`ops_flow`, `ops_flow_test`)에 `ops`, `knowledge`, `extensions` 3개 스키마를 생성하고 `vector`/`pg_bigm` 확장을 `extensions`에 설치하며 `public` 권한을 회수합니다.
- 모든 풀/엔진은 스타트업 `options`를 제거하고 `prepare_threshold=None`으로 고정하며, 세션 설정은 Role 카탈로그 `ALTER ROLE`에 고정합니다(`ops_api_rw`: `search_path=ops`, `15s/30s`; `knowledge_rw`: `search_path=knowledge, extensions`, `15s/30s`; `mcp_readonly`: `search_path=ops`, `10s/30s`).
- `migrations/runner.py`가 유일한 부트스트랩 진입점으로, `pg_advisory_lock` 하에 레거시 v4.0 DB 자동 `stamp` → 동기 `NullPool` Alembic `upgrade("head")` (`@event("begin")` `SET LOCAL lock_timeout='5s'`) → LangGraph `setup()` → 3-Role `GRANT` 및 `ops.alembic_version`(존재 시 `ops.schema_migrations`) `REVOKE ALL`(`SQLSTATE 42501`)을 조율합니다.
- **`ops.*` 테이블 (5종) 및 활성 VIEW (3종)**:
  - `ops.employees`, `ops.board_posts`(`seed_key UNIQUE`, `version`, `is_deleted`), `ops.policy_docs`(`uq_policy_docs_active`), `ops.domain_outbox`(`event_id UNIQUE`, `source_key`, `source_record_id`, `source_version`, `op_type`, `routing_key`, `trace_id`, `payload_json`, `content_hash`, `status IN ('PENDING','PUBLISHING','PUBLISHED','DEAD_LETTER')`, `lock_token`, `locked_at`, `next_retry_at`, `published_at`), `ops.chat_audit_logs`(`UNIQUE (thread_id, turn_id, role)`).
  - `ops.v_active_board_posts`, `ops.v_active_policies`, `ops.v_employee_ops_profile` (`mcp_readonly` `SELECT` 전용).
  - LangGraph 테이블(`ops.checkpoints`, `ops.checkpoint_blobs`, `ops.checkpoint_writes`, `ops.store`)은 `migrations/runner.py`가 `AsyncPostgresSaver.setup()`·`AsyncPostgresStore.setup()`으로 생성 후 `ops_api_rw` 권한을 재부여합니다.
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

## 4. API · SSE · 도구 · Langfuse v5 `@observe()` 계약

### 4.1 REST, 내부 서비스, 메트릭 및 오류 계약

| 서비스 / 엔드포인트 | 인증 / 상태 코드 | 핵심 계약 |
| :--- | :--- | :--- |
| `api` `GET/POST/PUT/DELETE /api/v1/posts`, `GET/POST/DELETE /api/v1/policies` | 쓰기 `X-Admin-Key` / `200`, `201`, `204`, `401`, `404`, `409`, `413` | `ops` 트랜잭션 내 원본 + `ops.domain_outbox` 원자 적재; UTF-8 `> 200KiB` 시 `413 (payload_too_large)` |
| `api` `GET /api/v1/rag/sync-status` | 공개 / `200` | `ops.domain_outbox` 집계 + `retrieval-service` `GET /v1/sync-status` 병합(`knowledge_status: "ok"\|"unavailable"`) |
| `api` `POST /api/v1/chat/stream` · `/resume` | `X-User-Id` / `200 (SSE)`, `403`, `404`, `409`, `503` | IDOR 소유권 선검증 → `RedisThreadLock` Lua CAS(`409 thread_locked`, 장애 시 `503 lock_backend_unavailable`), 드레인 시 `503 server_draining` |
| `api` `GET /api/v1/chat/history/{thread_id}` | `X-User-Id` 소유권 / `200`, `403`, `404` | `ops.chat_audit_logs` 전체 원문 반환 |
| `api` `GET` / `DELETE /api/v1/memory` 및 `/{user_id}` | `X-User-Id` 본인 / `200`, `204`, `400`, `403` | `AsyncPostgresStore` `("profile", encoded_user_id)` 본인 조회/삭제(`/{user_id}` 하위 호환 유지, `X-User-Id` 길이 `<= 64`·제어문자 검증) |
| `api` `GET /health` · `GET /ready` · `GET /metrics` | 공개(`/metrics` 실서비스 Ingress 차단) / `200`, `503` | `/health` 순수 liveness; `/ready` `ops` DB + `not draining`(Redis·Infinity 제외); `/metrics` `prometheus-client` 9종 지표(기존 6종 + REST/SSE/TTFT Histogram 3종) |
| `retrieval-service` `POST /v1/search` · `GET /v1/sync-status` | `INTERNAL_API_TOKEN` Bearer / `200`, `401`, `403`, `503` | `ALLOW_EVAL_SEARCH_MODE=false` 시 `vector`/`lexical` `403`, ML 장애 시 `503 (ml_service_unavailable)`, `asyncio.timeout(14.5)` + `statement_timeout='3s'` |
| `mcp-server` `/mcp` · `GET /health` · `GET /ready` | `MCP_API_TOKEN` Bearer(`/health`, `/ready` 제외) / `200`, `401`, `503` | `stateless_http=True`, SQLAlchemy Core VIEW 도구 3종 + 공휴일(`Nager.Date` 3s + 로컬 JSON 폴백) + allowlist Webhook(`follow_redirects=False`, `X-Idempotency-Key`) |
| 전역 HTTP 오류 / SSE `event: error` | 표준화 스키마 | HTTP: `{"code": str, "detail": str}` / SSE: `{"code", "message", "retryable": bool, "partial": bool}` |

### 4.2 Langfuse v5 `@observe()` 계측 및 실제 모델명 귀속 계약

- **단일 `trace_id` 트리**: `TraceIdMiddleware`와 `ChatService` (`app/ops/chat/service.py`)가 W3C 32-hex `trace_id`를 생성·전파해 `X-Trace-Id` 응답 헤더(비-32-hex 요청 헤더도 채팅 경로에서 W3C 32-hex로 일관 정규화), `done.trace_id`, `ops.chat_audit_logs.trace_id`, `ObservabilityManager.trace_span(trace_id=...)` 루트 Span을 1:1 연결합니다.
- **커스텀 Span (`observed_span` / `observe_operation` — 공개 `client.start_as_current_observation()` 단일 fail-open 코어)**:
  - `intent_router` (`as_type="span"`): `route`, `routing_enabled`, `latency_ms` (`routing_enabled=False` 시 `bypassed=True`, 예외 시 `level="ERROR"`·`error_type` 기록).
  - `hybrid_rag_search` (`as_type="retriever"` — `RetrievalClient.search()` 단일 경계로 에이전트 도구 호출과 직접 호출 모두 일원화, 중복 중첩 제거): `mode`, `top_k`, `signal`, `abstained`, `source_count`, `latency_ms`; `RAG_SERVICE_UNAVAILABLE`·예기치 않은 예외 및 사전 디스패치 오류(인자 검증 실패·도구 부재) 시 `level="ERROR"`·`status_message` 기록.
  - `mcp_read_tool` / `mcp_write_tool` / `mcp_client_call` (`as_type="tool"`): `tool_name`, `is_error`, `latency_ms`, Write 도구 HITL 재개 후 `approval_id`·`hitl_decision`(`"approved"`/`"rejected"`), Transport 오류 시 `error_code`·`level="ERROR"`.
  - **Fail-Open 불변식**: Langfuse 키 미설정 시 `get_client()`를 호출하지 않으며, `TracerProvider(shutdown_on_exit=False)` + 종료 시 `3s` `daemon=True` 스레드 격리로 Langfuse 블랙홀 장애 시에도 OTel `atexit` 이중 플러시 행 없이 종료합니다.
- **실제 모델명 귀속**: `LiteLLMChatOpenAI`가 `_agenerate`/`_astream` 호출별 `response_metadata["litellm_model_name"]`에 `x-litellm-model-name` 헤더를 각인하고, `LiteLLMAwareCallbackHandler.on_llm_end()`가 `response.model_copy(deep=True)` 복사본의 `llm_output["model_name"]` 및 마지막 generation `response_metadata["model_name"]`에 정규화 모델명을 주입합니다(교차 `ContextVar` 미사용).

---

## 5. 시드 데이터, 5-버킷 골든셋 및 3대 정량 벤치마크 계약

- **시드 불변식 (`data/seed/`, `scripts/seed_data.py --wait`)**: 직원 10명(`EMP-001` 포함), 규정 3종(`POL-LEAVE`, `POL-EXPENSE`, `POL-SECURITY`), 게시글 15건(`seed_key` 멱등, `seed_dec_dinner` 포함) 총 18건 적재 후 BFF `GET /api/v1/rag/sync-status` 폴링으로 `outbox_pending == 0`, `outbox_publishing == 0`, `knowledge_status == "ok"`, `worker_counts.synced >= 18` 완료 확인.
- **5-버킷 20문항 골든셋 (`data/eval_golden_set.json`)**: `exact_clause_code`(4), `korean_2gram_typo`(4), `pure_semantic`(4), `multi_doc_cross`(4, 시나리오 ② 포함), `negative_unanswerable`(4, `expected_doc_keys: []`).
- **3대 정량 벤치마크 CLI (`scripts/eval_benchmark.py`, `scripts/eval/*`)**:
  1. **검색 3모드 (`vector` vs `lexical` vs `hybrid_rerank`)**: `retrieval-service` `POST /v1/search` 호출, `normalize_doc_key()`로 `post:{id}` ↔ `metadata["seed_key"]` 일관 정규화, `Hit@5`·`MRR`·`Negative Abstention`·`MultiDocAll@5` 산출.
  2. **2-Tier 라우팅 ON vs OFF**: `AgentContext(routing_enabled=True|False)` DI 실행 + `TokenUsageCollectorCallback`으로 전 LLM 호출(`intent_router` 포함)의 `AIMessage.usage_metadata` 입력/출력 토큰·상수/환경 단가표 추정 비용·평균 Latency 비교(Langfuse 트레이스 동시 전송; `compute_recursion_limit()` 재사용).
  3. **10턴 State 압축 ON vs OFF**: `AgentContext(compression_enabled=True|False)` DI로 실제 `AsyncPostgresSaver` + `ops.chat_audit_logs`에 10턴 업무 질의를 실행하고 `ops.checkpoint_blobs`의 `stored_bytes`/`raw_bytes`, 10턴 누적 입력 토큰, 최종 `len(messages) <= 6`·`turn_messages == []`·`ops.chat_audit_logs` 20행 보존 비교 (`scripts/eval/faithfulness.py` citation-grounding 충실도 스모크 포함).

---

## 6. Phase 1 ~ Phase 5 완료 로드맵 및 Test Plan

| Phase | 구현 범위 | 상태 |
| :--- | :--- | :---: |
| **Phase 1** | PG 17 3스키마·3 Role 격리, `migrations/runner.py`, LiteLLM Proxy Gemini 단독 체인, `RedisThreadLock`, PID 1 드레인, `app/ops/` MVP, `smoke_litellm.py` | 완료 |
| **Phase 2-A** | `scripts/prepare_infinity_onnx.py`, 자체 호스팅 `Infinity` INT8 ONNX, `app/shared/ml_client.py`, `gate_infinity_resources.py --mode phase2a` 통과 후 레거시 로컬 ML 의존성 제거 | 완료 |
| **Phase 2-B** | RabbitMQ 5-큐(`rag.index.delete` 포함), `app/relay/`, `app/knowledge/{worker,api}/`, CRUD·BFF `sync-status`, `seed_data.py --wait`, v3 레거시 일괄 정리 | 완료 |
| **Phase 3** | 독립 `mcp-server/` 이미지, `AsyncPostgresSaver`, Bounded ReAct + 1건 pop HITL + SHA-256 `approval_id`, `RAG_SERVICE_UNAVAILABLE` Fail-Closed, 2-레플리카 동시성·90s 드레인 | 완료 |
| **Phase 4** | `AsyncPostgresStore` 무락 `aput(..., index=False)` 장기 기억(`HumanMessage` 한정, `.` 이스케이프), `summarize_and_prune`(`HumanMessage` 경계), 동기 `ops.chat_audit_logs`, `/history`·`/memory` API | 완료 |
| **Phase 5** | Langfuse v5 커스텀 계측(`intent_router`, `hybrid_rag_search`, `mcp_read_tool`/`mcp_write_tool`/`mcp_client_call`), `data/eval_golden_set.json`, `scripts/eval_benchmark.py`, `--mode full` 게이트, 문서 v4.0 동기화 및 전 마커 종합 검증 | 완료 |
| **v4.1** | 4+2 SQLAlchemy 2.0 Async 전환(`api`, `outbox-relay`, `rag-worker`, `mcp-server`), Alembic + 레거시 `stamp` + `ops.alembic_version` `42501`, `structlog` 100% JSON 로깅, Prometheus Histogram 3종, SSE 15s keepalive, `EVALSHA`, `retrieval-service` `14.5s`/`3s` 타임아웃 정합, SDK 결합 축소, `nodes/`·`chat/` 분할, 루트 `README.md`·4계층 ADR, Gate 1~4 및 v4.1 벤치마크 재실측 | 완료 |

### 테스트 마커 및 격리 실행 절차 (`tests/conftest.py`)

- 함수 간 격리: `MIGRATION_TEST_DB_DSN` 11개 테이블 `TRUNCATE ... RESTART IDENTITY CASCADE` + `REDIS_TEST_URL (db 2)` `FLUSHDB` + `RABBITMQ_TEST_URL (ops_flow_test)` 5개 큐 `purge()`.
- 실행 명령:
  - 정적 분석·포맷·락·프론트엔드: `make check` (`uv run ruff check .` + `uv run ruff format --check .` + `uv run mypy app mcp_server migrations scripts` + `uv run pytest tests/unit` + `node --test tests/frontend/*.test.mjs`), `make lock-check` (`uv lock --check && uv lock --directory mcp_server --check`)
  - 기본 회귀 (`make test-int`): `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest tests/integration -m "not live_llm and not multi_replica and not infra_chaos"`
  - 다중 레플리카(`api-2` 기동 후 실행 및 정리): `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m multi_replica -v`
  - 인프라 장애 Fail-Closed: `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m infra_chaos -v`
  - 실제 LiteLLM + Gemini 스모크: `POSTGRES_HOST_PORT=5433 LITELLM_HOST_PORT=4001 uv run pytest -m live_llm -v` 및 `LITELLM_HOST_PORT=4001 uv run python scripts/smoke_litellm.py`

---

## 7. Phase 5 정량 검증 및 종합 실측 결과

> *(실측 환경: Apple Silicon macOS `Darwin/arm64`, 10컨테이너 Docker Compose 스택, `POSTGRES_HOST_PORT=5433`, `LITELLM_HOST_PORT=4001`, 2026-12-21)*

### 7.1 `scripts/gate_infinity_resources.py --mode full` 실측 결과

| 지표 | 예산 / 기준 | 실측값 | 판정 |
| :--- | :---: | :---: | :---: |
| 10컨테이너 전체 RAM 합계 (`rag-worker` `568.7 MiB` + `retrieval-service` `593.9 MiB` 양쪽 Kiwi `cong` 동시 적재 + `infinity` 피크 포함) | `< 6.5 GiB` | **`4.5117 GiB`** | **PASS** |
| `infinity` 단독 피크 RAM | `< 4.0 GiB` | **`2.2890 GiB`** | **PASS** |
| `infinity` 캐시 워밍 기동 시간 | `< 60.0s` | **`8.132s`** | **PASS** |
| 단일 리랭킹 (`RERANK_TOP_K=12`, 10회) p50 / p95 | p95 `< 2.0s` | **`1.2088s` / `1.5350s`** | **PASS** |
| 임베딩 차원 / 단건 / 배치(16) 지연 | `1024-d`, 유한값 | `1024-d` / `0.1725s` / `1.8983s` | **PASS** |
| `[0.0, 1.0]` Sigmoid 분포 & `SCENARIO2_QUERY` Top-2 | `[0, 1]` & Top-2 일치 | `0.0 ~ 0.9856` (`post:seed_dec_dinner:v1#c0` `0.9856`, `policy:POL-EXPENSE:v1#c3` `0.8646`) | **PASS** |

- 컨테이너별 메모리 스냅샷(양쪽 Kiwi 동시 로드 상태): `infinity` `2.289 GiB`, `retrieval-service` `593.9 MiB`, `litellm` `580.6 MiB`, `rag-worker` `568.7 MiB`, `rabbitmq` `187.5 MiB`, `api` `141.0 MiB`, `mcp-server` `85.48 MiB`, `postgres` `76.52 MiB`, `outbox-relay` `33.86 MiB`, `redis` `8.46 MiB`.

### 7.2 `scripts/eval_benchmark.py` 3대 정량 벤치마크 실측 결과

#### 1) 검색 3모드 비교 (`data/eval_golden_set.json`, 20문항 × 5버킷) — **PASS**

| 모드 | Hit@5 (양성 16) | MRR (양성 16) | Negative Abstention (부정 4) | MultiDocAll@5 (교차 4) | 평균 지연 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `vector` | `1.0000` | `0.9688` (`exact_clause_code` `0.875`) | `0.0%` (0/4) | `1.0000` | `55.8` |
| `lexical` | `1.0000` | `0.9688` (`pure_semantic` `0.875`) | `0.0%` (0/4) | `1.0000` | `9.9` |
| **`hybrid_rerank`** | **`1.0000`** | **`1.0000`** | **`100.0%` (4/4)** | **`1.0000`** | `1359.2` |

#### 2) 2-Tier 라우팅 ON vs OFF (단순 질의 4건, Gemini `gemini-3.5-flash-lite`) — **PASS (`informational_same_model`)**

| 변형 | 평균 지연 (ms) | 입력 토큰 | 출력 토큰 | 총 토큰 | 추정 비용 (USD) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `routing=ON` (`intent_router` + `simple_answer`) | `6125.5` | `666` | `221` | `887` | `$0.000155` |
| `routing=OFF` (`agent_reasoner` 직행) | `5071.5` | `5,619` | `210` | `5,829` | `$0.000646` |
| **절감률 (ON 대비 OFF)** | `-20.78%` *(INFO/SKIP: 동일 모델)* | **`+88.15%`** | `-5.24%` | **`+84.78%`** | **`+76.00%`** |

- **조건부 Latency 게이트 정책**: `all_simple_routed`(4/4 `simple` 분류), 총 토큰 `ON < OFF` (`-84.78%`), 추정 비용 `ON < OFF` (`-76.00%`)은 항상 필수 게이트로 검증합니다. `ops-fast`와 `ops-main`이 동일 주 모델(`gemini-3.5-flash-lite`)을 유지하는 승인 설정에서는 `latency_gate_mode="informational_same_model"`로 실측 지연(`avg_latency_on_lt_off: false`)을 왜곡 없이 보고하며, 추후 `litellm_config.yaml`에서 `ops-main`을 별도 상위 추론 모델로 분리(또는 `--strict-latency-gate` 지정)하면 지연 게이트(`ON < OFF`)가 자동 강제됩니다.

#### 3) 10턴 State 압축 ON vs OFF (`ops.checkpoint_blobs` & 누적 입력 토큰) — **PASS**

| 변형 | `stored_bytes` | `raw_bytes` | 10턴 누적 입력 토큰 | 최종 `messages` | 최종 `turn_messages` | `ops.chat_audit_logs` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`compress=ON`** | **`141,648 B`** | **`264,506 B`** | **`56,763`** | **`4` (`<= 6`)** | **`0`** | **`20` (`user 10` + `assistant 10`)** |
| `compress=OFF` | `164,705 B` | `356,652 B` | `72,790` | `20` | `0` | `20` (`user 10` + `assistant 10`) |
| **절감률** | **`+14.00%`** | **`+25.84%`** | **`+22.02%`** | **`-80.0%`** | — | **100% 원문 보존** |

### 7.3 전 마커 자동화 테스트 및 스모크 검증 결과

- `uv run ruff check app mcp_server migrations scripts tests`: **All checks passed!**
- `uv lock --check` & `uv lock --directory mcp_server --check`: **PASS** (`130` / `70` packages)
- `scripts/seed_data.py --wait --api-url http://localhost:8000 --timeout 60`: **PASS** (`18/18 SYNCED`, `outbox_pending=0`, `dead_letter=0`)
- 기본 단위·통합 회귀 (`not live_llm and not multi_replica and not infra_chaos`): **193 passed** (중복 평가/RRF 테스트 유틸리티 단일화 및 `HybridRetriever` Protocol DI·SQL 빌더 테스트 추가 반영)
- `multi_replica` (`api` + `api-2` 기동 후 실행 및 `api-2` 정리 완료): **4 passed**
- `infra_chaos` (`infinity` 중지 Fail-Closed + 정상 복구 확인): **1 passed** (`18.74s`)
- `live_llm` (Pre-Stream 폴백 + Langfuse 실제 모델명 귀속): **1 passed** (`3.95s`)
- `scripts/smoke_litellm.py`: **5/5 PASS** (`ops-main` → `ops-main-fallback` 2턴 `thought_signature` 핸드오프 포함) + Langfuse v5 OTel 트레이스 플러시 확인
- 라이브 `POST /api/v1/chat/stream` 검증: 비-32-hex `X-Trace-Id` 요청 시에도 응답 `X-Trace-Id` == `done.trace_id` == `ops.chat_audit_logs.trace_id` 32-hex 일치 확인
- 최종 10컨테이너 상태 (`docker compose ps`): 10개 상주 서비스 전원 `healthy` (`api-2` 정리 완료, `migration` `Exited (0)`).

---

## 8. v4.1 표준 스택 정렬 최종 검증 및 재실측 벤치마크 결과

> *(실측 환경: Apple Silicon macOS `Darwin/arm64`, 10컨테이너 Docker Compose 스택, `POSTGRES_HOST_PORT=5433`, `LITELLM_HOST_PORT=4001`, 2026-12-21 ~ 2026-12-22)*

### 8.1 Gate 4 자원·지연, 회귀 테스트 및 100% JSON 로그 검증

| 항목 | 기준 / 예산 | v4.1 실측값 | 판정 |
| :--- | :---: | :---: | :---: |
| 10컨테이너 전체 RAM 합계 (`gate_infinity_resources.py --mode full`) | `< 6.5 GiB` | **`4.8458 GiB`** | **PASS** |
| `infinity` 단독 피크 / 캐시 워밍 기동 / 리랭크 p95 | `< 4.0 GiB` / `< 60s` / `< 2.0s` | **`2.345 GiB`** / **`7.653s`** / **`1.4209s`** | **PASS** |
| 서비스별 RAM (`rag-worker` / `retrieval-service` / `api` / `mcp-server` / `outbox-relay`) | `768m` / `768m` / `512m` / `256m` / `256m` | `598.7 MiB` *(185.5 KiB 427청크 피크 `618.50 MiB`)* / `598.0 MiB` / `159.8 MiB` / `108.4 MiB` / `60.96 MiB` | **PASS** |
| 정적 분석 · 포맷 · 락 · Alembic | 0 error / exit 0 | Phase 2 정렬 후: `ruff check` **0건**(`C901<=15`), `ruff format --check .` **0건**, `mypy app mcp_server migrations scripts` **111파일 0오류**, `uv.lock` (**139** / **71**), `alembic check` **exit 0** *(v4.1 초기 Gate 4: 135 / 71)* | **PASS** |
| 전 마커 `pytest` + 프론트엔드 Node 테스트 | 전건 통과 | Phase 2 정렬 후: **`pytest` 279건** (`unit 235` [0 warnings] + `default int 38` + `multi_replica 4` + `infra_chaos 1` + `live_llm 1`) + **Node `20 passed`** (`tests/frontend/*.test.mjs`) *(v4.1 초기 Gate 4: 224/224 PASS)* | **PASS** |
| `scripts/smoke_litellm.py` | 5/5 + Langfuse 플러시 | **5/5 PASS** | **PASS** |
| 5개 앱 서비스(+`migration`) stdout JSON 로그 & 시크릿 비노출 | 100% 유효 JSON, 노출 0건 | `api 70/70`, `retrieval-service 69/69`, `outbox-relay 10/10`, `rag-worker 39/39`, `mcp-server 91/91`, `migration 31/31` (**누락·노출 0건**) | **PASS** |

### 8.2 v4.1 `scripts/eval_benchmark.py` 재실측 결과 (**OVERALL PASS**)

#### 1) 검색 3모드 비교 (`data/eval_golden_set.json`, 20문항 × 5버킷) — **PASS**

| 모드 | Hit@5 (양성 16) | MRR (양성 16) | Negative Abstention (부정 4) | MultiDocAll@5 (교차 4) | 평균 지연 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `vector` | `1.0000` | `0.9688` (`exact_clause_code` `0.875`) | `0.0%` (0/4) | `1.0000` | `66.4` |
| `lexical` | `1.0000` | `0.9688` (`pure_semantic` `0.875`) | `0.0%` (0/4) | `1.0000` | `10.6` |
| **`hybrid_rerank`** | **`1.0000`** | **`1.0000`** | **`100.0%` (4/4)** | **`1.0000`** | `1410.7` |

#### 2) 2-Tier 라우팅 ON vs OFF (단순 질의 4건, Gemini `gemini-3.5-flash-lite`) — **PASS (`informational_same_model`)**

| 변형 | 평균 지연 (ms) | 입력 토큰 | 출력 토큰 | 총 토큰 | 추정 비용 (USD) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `routing=ON` (`intent_router` + `simple_answer`) | `9183.0` | `666` | `188` | `854` | `$0.000142` |
| `routing=OFF` (`agent_reasoner` 직행) | `4634.9` | `5,619` | `244` | `5,863` | `$0.000660` |
| **절감률 (ON 대비 OFF)** | `-98.13%` *(INFO/SKIP: 동일 모델)* | **`+88.15%`** | **`+22.95%`** | **`+85.43%`** | **`+78.50%`** |

#### 3) 10턴 State 압축 ON vs OFF (`ops.checkpoint_blobs` & 누적 입력 토큰) — **PASS**

| 변형 | `stored_bytes` | `raw_bytes` | 10턴 누적 입력 토큰 | 최종 `messages` | 최종 `turn_messages` | `ops.chat_audit_logs` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`compress=ON`** | **`144,070 B`** | **`276,438 B`** | **`60,045`** | **`4` (`<= 6`)** | **`0`** | **`20` (`user 10` + `assistant 10`)** |
| `compress=OFF` | `167,607 B` | `368,343 B` | `80,982` | `20` | `0` | `20` (`user 10` + `assistant 10`) |
| **절감률** | **`+14.04%`** | **`+24.95%`** | **`+25.85%`** | **`-80.0%`** | — | **100% 원문 보존** |
